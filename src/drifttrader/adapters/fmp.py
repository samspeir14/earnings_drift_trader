"""Financial Modeling Prep adapter (DataProvider + TranscriptProvider).

Not exercised by tests (no network in tests) — the contract is covered via the
mock; this module is kept thin and defensive instead.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import structlog

from drifttrader.adapters.base import (
    Bar,
    CompanyProfile,
    EarningsCalendarItem,
    EstimateData,
    PressRelease,
    TranscriptData,
)
from drifttrader.data.trading_calendar import EventTiming

log = structlog.get_logger(__name__)

BASE_URL = "https://financialmodelingprep.com/api/v3"


def _fiscal_period_from_date(d: date) -> str:
    """FMP keys estimates by calendar date; approximate the fiscal quarter label.

    Fine for calendar-aligned filers; off-cycle fiscal years are reconciled when
    actuals arrive (the event row is keyed by the provider-reported period).
    """
    return f"{d.year}Q{(d.month - 1) // 3 + 1}"


class FMPDataProvider:
    def __init__(self, api_key: str, timeout: float = 20.0) -> None:
        if not api_key:
            raise ValueError("FMP_API_KEY is not set")
        self._key = api_key
        self._client = httpx.Client(base_url=BASE_URL, timeout=timeout)

    def _get(self, path: str, **params: Any) -> Any:
        params["apikey"] = self._key
        for attempt in (1, 2, 3):
            try:
                resp = self._client.get(path, params=params)
                resp.raise_for_status()
                return resp.json()
            except (httpx.TransportError, httpx.HTTPStatusError) as exc:
                if attempt == 3 or (
                    isinstance(exc, httpx.HTTPStatusError)
                    and exc.response.status_code not in (429, 500, 502, 503)
                ):
                    raise
                log.warning("fmp_retry", path=path, attempt=attempt, error=str(exc))
        return None

    def get_company_profile(self, symbol: str) -> CompanyProfile | None:
        rows = self._get(f"/profile/{symbol}")
        if not rows:
            return None
        row = rows[0]
        ipo = row.get("ipoDate")
        return CompanyProfile(
            symbol=symbol,
            name=row.get("companyName"),
            cik=(row.get("cik") or None),
            sector=row.get("sector"),
            industry=row.get("industry"),
            market_cap=row.get("mktCap"),
            is_adr=bool(row.get("isAdr", False)),
            ipo_date=date.fromisoformat(ipo) if ipo else None,
        )

    def get_earnings_calendar(
        self, start: date, end: date, as_of: date | None = None
    ) -> list[EarningsCalendarItem]:
        # FMP has no historical calendar snapshots; as_of is accepted for
        # protocol compatibility and ignored (current knowledge returned).
        rows = self._get("/earning_calendar", **{"from": start.isoformat(), "to": end.isoformat()})
        out: list[EarningsCalendarItem] = []
        for row in rows or []:
            when = (row.get("time") or "").lower()
            if when == "bmo":
                timing, confirmed = EventTiming.BMO, True
            elif when == "amc":
                timing, confirmed = EventTiming.AMC, True
            else:
                timing, confirmed = EventTiming.UNKNOWN, False
            announce = date.fromisoformat(row["date"])
            fiscal_raw = row.get("fiscalDateEnding")
            period = (
                _fiscal_period_from_date(date.fromisoformat(fiscal_raw))
                if fiscal_raw
                else _fiscal_period_from_date(announce)
            )
            out.append(
                EarningsCalendarItem(
                    symbol=row["symbol"],
                    announce_date=announce,
                    timing=timing,
                    timing_confirmed=confirmed,
                    fiscal_period=period,
                    actual_eps=row.get("eps"),
                    actual_revenue=row.get("revenue"),
                )
            )
        return out

    def get_estimates(self, symbol: str, fiscal_period: str) -> list[EstimateData]:
        rows = self._get(f"/analyst-estimates/{symbol}", period="quarter", limit=30)
        out: list[EstimateData] = []
        now = datetime.now(UTC)
        for row in rows or []:
            d = date.fromisoformat(row["date"])
            if _fiscal_period_from_date(d) != fiscal_period:
                continue
            eps = row.get("estimatedEpsAvg")
            rev = row.get("estimatedRevenueAvg")
            n = row.get("numberAnalystsEstimatedEps")
            if eps is not None:
                eps_hi, eps_lo = row.get("estimatedEpsHigh"), row.get("estimatedEpsLow")
                spread = (
                    (eps_hi - eps_lo) / 4 if eps_hi is not None and eps_lo is not None else None
                )
                out.append(
                    EstimateData(
                        symbol=symbol,
                        fiscal_period=fiscal_period,
                        metric="EPS",
                        consensus=eps,
                        num_analysts=n,
                        std_dev=spread,
                        as_of=now,
                    )
                )
            if rev is not None:
                out.append(
                    EstimateData(
                        symbol=symbol,
                        fiscal_period=fiscal_period,
                        metric="REVENUE",
                        consensus=rev,
                        num_analysts=row.get("numberAnalystsEstimatedRevenue"),
                        std_dev=None,
                        as_of=now,
                    )
                )
        return out

    def get_press_release(self, symbol: str, fiscal_period: str) -> PressRelease | None:
        """Latest earnings press release near the event. FMP timestamps are ET
        without offset; we attach the ET zone explicitly."""
        rows = self._get(f"/press-releases/{symbol}", limit=20)
        for row in rows or []:
            title = (row.get("title") or "").lower()
            if not any(k in title for k in ("results", "earnings", "reports")):
                continue
            published = datetime.fromisoformat(row["date"]).replace(
                tzinfo=ZoneInfo("America/New_York")
            )
            return PressRelease(
                symbol=symbol,
                fiscal_period=fiscal_period,
                published_at=published,
                title=row.get("title"),
                text=row.get("text") or "",
            )
        return None

    def get_daily_bars(self, symbol: str, start: date, end: date) -> list[Bar]:
        data = self._get(
            f"/historical-price-full/{symbol}",
            **{"from": start.isoformat(), "to": end.isoformat()},
        )
        rows = (data or {}).get("historical", [])
        bars = [
            Bar(
                bar_date=date.fromisoformat(row["date"]),
                open=row["open"],
                high=row["high"],
                low=row["low"],
                close=row["adjClose"] if row.get("adjClose") else row["close"],
                volume=row["volume"],
            )
            for row in rows
        ]
        return sorted(bars, key=lambda b: b.bar_date)


class FMPTranscriptProvider:
    def __init__(self, api_key: str, timeout: float = 30.0) -> None:
        if not api_key:
            raise ValueError("FMP_API_KEY is not set")
        self._key = api_key
        self._client = httpx.Client(base_url=BASE_URL, timeout=timeout)

    def get_transcript(
        self, symbol: str, fiscal_period: str, as_of: datetime | None = None
    ) -> TranscriptData | None:
        year, quarter = fiscal_period.split("Q")
        resp = self._client.get(
            f"/earning_call_transcript/{symbol}",
            params={"year": year, "quarter": quarter, "apikey": self._key},
        )
        resp.raise_for_status()
        rows = resp.json()
        if not rows:
            return None
        row = rows[0]
        text = row.get("content") or ""
        if not text.strip():
            return None
        return TranscriptData(
            symbol=symbol,
            fiscal_period=fiscal_period,
            call_datetime=None,
            full_text=text,
        )
