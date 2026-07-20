"""WRDS/IBES data provider — implementation-ready, credential-gated.

Every network touch goes through `_connection()`, which raises
`CredentialsMissing` unless WRDS_USERNAME is configured (the `wrds` package
then handles its own .pgpass auth). All parsing/consensus logic lives in
`ibes_transforms` (pure, unit-tested offline); this module only maps SQL
results into those transforms and the adapter DTOs.

Table map (WRDS library.table):
- ibes.detu_epsus      UNADJUSTED detail estimates (per-analyst, anndats/revdats)
- ibes.statsumu_epsus  UNADJUSTED monthly summary consensus (statpers)
- ibes.actu_epsus      actuals with announcement date/time (anndats, anntims)
- ibes.det_guidance    company-issued guidance (the guide side of guidance_delta)
- wrdsapps.ibcrsphist  IBES ticker <-> CRSP PERMNO link (score 0-5; use <=2)
- crsp.dsf             daily prices (prc/cfacpr for adjusted closes, vol),
                       survivorship-free incl. delisted names
- crsp.dsedelist       delisting events and DELISTING RETURNS (dlret) — replaces
                       the fixture-lane last-close recovery assumption
- crsp.stocknames      PERMNO <-> exchange ticker/NCUSIP over time

Split discipline: unadjusted IBES values + CRSP cfacshr via
`ibes_transforms.to_report_basis` (adjusted IBES files are restated as of
download time — lookahead).
"""

from __future__ import annotations

import os
from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import structlog

from drifttrader.adapters.base import (
    Bar,
    CompanyProfile,
    EarningsCalendarItem,
    EstimateData,
    PressRelease,
)
from drifttrader.adapters.ibes_transforms import (
    NoConsensusError,
    consensus_from_summary,
    fpi_to_period,
)
from drifttrader.data.trading_calendar import EventTiming, classify_timing_from_timestamp

ET = ZoneInfo("America/New_York")

log = structlog.get_logger(__name__)


class CredentialsMissing(RuntimeError):
    """Raised on any data call before WRDS credentials are configured."""


_SQL = {
    "actuals": """
        SELECT ticker, pends, value, anndats, anntims
        FROM ibes.actu_epsus
        WHERE measure = 'EPS' AND anndats BETWEEN %(start)s AND %(end)s
    """,
    "detail": """
        SELECT ticker, estimator, analys, value, fpedats, fpi, anndats, revdats
        FROM ibes.detu_epsus
        WHERE measure = 'EPS' AND ticker = %(ticker)s
          AND anndats BETWEEN %(start)s AND %(end)s
    """,
    "summary": """
        SELECT ticker, statpers, fpedats, fpi, meanest, medest, stdev, numest
        FROM ibes.statsumu_epsus
        WHERE measure = 'EPS' AND ticker = %(ticker)s AND statpers <= %(as_of)s
        ORDER BY statpers DESC
    """,
    "guidance": """
        SELECT *
        FROM ibes.det_guidance
        WHERE ticker = %(ticker)s AND anndats BETWEEN %(start)s AND %(end)s
    """,
    "link": """
        SELECT ticker, permno, sdate, edate, score FROM wrdsapps.ibcrsphist
    """,
    "prices": """
        SELECT date, abs(prc) AS prc, cfacpr, cfacshr, vol, openprc, askhi, bidlo
        FROM crsp.dsf
        WHERE permno = %(permno)s AND date BETWEEN %(start)s AND %(end)s
        ORDER BY date
    """,
    "delist": """
        SELECT permno, dlstdt, dlret, dlstcd FROM crsp.dsedelist
        WHERE permno = %(permno)s
    """,
}


class WRDSDataProvider:
    """DataProvider over WRDS. Construction is free; any DATA call without
    credentials raises CredentialsMissing (never a silent empty result)."""

    def __init__(self, wrds_username: str | None = None) -> None:
        self._username = wrds_username or os.environ.get("WRDS_USERNAME", "")
        self._db: Any = None

    # ---------- gate ----------

    def has_credentials(self) -> bool:
        return bool(self._username)

    def _connection(self) -> Any:
        if not self.has_credentials():
            raise CredentialsMissing(
                "WRDS_USERNAME is not set. Add it to .env once the WRDS "
                "registration is approved; the wrds package will prompt for "
                "(and cache) the password via ~/.pgpass."
            )
        if self._db is None:
            import wrds  # deferred: only needed once credentials exist

            self._db = wrds.Connection(wrds_username=self._username)
            log.info("wrds_connected", user=self._username)
        return self._db

    def _query(self, name: str, **params: Any) -> list[dict]:
        frame = self._connection().raw_sql(_SQL[name], params=params, date_cols=None)
        return frame.to_dict("records")

    # ---------- DataProvider protocol ----------

    def get_company_profile(self, symbol: str) -> CompanyProfile | None:
        self._connection()
        raise NotImplementedError(
            "profile via crsp.stocknames + comp.company; wire after smoke test"
        )

    def get_earnings_calendar(
        self, start: date, end: date, as_of: date | None = None
    ) -> list[EarningsCalendarItem]:
        rows = self._query("actuals", start=start, end=end)
        out = []
        for row in rows:
            anndats = row["anndats"]
            anntims = row.get("anntims")
            if anntims is not None:
                # IBES times are US Eastern; classify defensively.
                stamp = datetime.combine(anndats, anntims).replace(tzinfo=ET)
                timing, _note = classify_timing_from_timestamp(stamp)
                confirmed = True
            else:
                timing, confirmed = EventTiming.UNKNOWN, False
            pends = row["pends"]
            out.append(
                EarningsCalendarItem(
                    symbol=row["ticker"],  # IBES ticker; map via ibcrsphist downstream
                    announce_date=anndats,
                    timing=timing,
                    timing_confirmed=confirmed,
                    fiscal_period=fpi_to_period("6", pends),
                    actual_eps=float(row["value"]) if row.get("value") is not None else None,
                )
            )
        return out

    def get_estimates(self, symbol: str, fiscal_period: str) -> list[EstimateData]:
        """Summary-file consensus history mapped to as-of snapshots. The engine's
        point-in-time store then replays them; the detail-file reconstruction in
        ibes_transforms is used directly by the factor rebuild."""
        rows = self._query("summary", ticker=symbol, as_of=date.today())
        out: list[EstimateData] = []
        for row in rows:
            if fpi_to_period(str(row.get("fpi", "6")), row["fpedats"]) != fiscal_period:
                continue
            try:
                snap = consensus_from_summary([row], row["statpers"], row["fpedats"])
            except NoConsensusError:
                continue
            out.append(
                EstimateData(
                    symbol=symbol,
                    fiscal_period=fiscal_period,
                    metric="EPS",
                    consensus=snap.mean,
                    num_analysts=snap.n_estimates,
                    std_dev=snap.std,
                    as_of=datetime.combine(snap.as_of, datetime.min.time()).replace(tzinfo=UTC),
                )
            )
        return out

    def get_daily_bars(self, symbol: str, start: date, end: date) -> list[Bar]:
        self._connection()
        raise NotImplementedError(
            "crsp.dsf via permno (link with ibcrsphist); adjusted close = "
            "abs(prc)/cfacpr; delisting day appends dlret from crsp.dsedelist. "
            "Wire after smoke test confirms schema."
        )

    def get_press_release(self, symbol: str, fiscal_period: str) -> PressRelease | None:
        # WRDS has no press-release text; the guide side comes from
        # ibes.det_guidance (see ibes_transforms.guidance_midpoint_from_ibes).
        self._connection()
        return None

    def get_transcript(
        self, symbol: str, fiscal_period: str, as_of: datetime | None = None
    ) -> None:
        self._connection()
        return None
