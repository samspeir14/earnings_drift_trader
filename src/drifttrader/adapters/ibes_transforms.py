"""Pure transforms over IBES-shaped rows (WRDS). Zero I/O — everything here is
unit-testable offline, and `wrds.py` feeds it query results once credentials
exist.

Row shapes follow the WRDS column names (lowercased, as `wrds.raw_sql`
returns them):

- DETAIL history (ibes.detu_epsus — UNADJUSTED):
    ticker, estimator, analys, value, fpedats, fpi, anndats, revdats
- SUMMARY history (ibes.statsumu_epsus — UNADJUSTED):
    ticker, statpers, fpedats, fpi, meanest, medest, stdev, numest
- ACTUALS (ibes.actu_epsus):
    ticker, pends, value, anndats, anntims
- COMPANY GUIDANCE (ibes.det_guidance; exact column names to confirm on first
    connection): ticker, anndats, measure, prd_yr, prd_mon, val_1 (low/point),
    val_2 (high, null for point estimates)
- CRSP<->IBES link (wrdsapps.ibcrsphist): ticker, permno, sdate, edate, score

Point-in-time discipline: every consensus function takes `as_of` and refuses
to see anything announced/revised after it. The decision anchor for factor
reconstruction is the trading day BEFORE the earnings announcement.

Split handling: IBES *adjusted* files are restated to the current share basis
at download time — the classic lookahead trap. Use the UNADJUSTED files and
bring values to report-date basis with CRSP cumulative share factors
(`to_report_basis`), so an estimate made pre-split compares one-to-one with
an actual announced post-split.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta

from drifttrader.data.trading_calendar import prev_trading_day

# IBES convention: estimates older than ~105 days without revision are dropped
# from consensus (they are considered stale/abandoned).
STALENESS_DAYS = 105


@dataclass(frozen=True)
class ConsensusSnapshot:
    mean: float
    median: float
    std: float | None  # None when fewer than 2 estimates
    n_estimates: int
    as_of: date
    fiscal_period_end: date


class NoConsensusError(ValueError):
    """No estimates visible at the requested as_of date."""


def _freshness_date(row: dict, as_of: date) -> date:
    """Last date on or before `as_of` when this estimate was stated or
    reviewed. REVDATS extends an estimate's freshness but never changes when
    it became VISIBLE (that is ANNDATS) — a future review date must not hide
    an already-published estimate."""
    anndats, revdats = row.get("anndats"), row.get("revdats")
    if anndats is None:
        raise ValueError("detail row without anndats")
    dates = [d for d in (anndats, revdats) if d is not None and d <= as_of]
    return max(dates)


def consensus_from_detail(
    rows: list[dict],
    as_of: date,
    fiscal_period_end: date,
    staleness_days: int = STALENESS_DAYS,
) -> ConsensusSnapshot:
    """Reconstruct point-in-time consensus from the IBES detail file.

    Visibility: an estimate exists from its ANNDATS. Freshness: measured from
    the latest of ANNDATS/REVDATS that is <= as_of; estimates unreviewed for
    `staleness_days` drop out. Per analyst (estimator+analys) the latest
    visible estimate wins. Leak-proof by construction: nothing announced after
    `as_of` is visible.
    """
    latest: dict[tuple, dict] = {}
    for row in rows:
        if row.get("fpedats") != fiscal_period_end:
            continue
        if row.get("anndats") is None or row["anndats"] > as_of:
            continue
        key = (row.get("estimator"), row.get("analys"))
        if key not in latest or row["anndats"] > latest[key]["anndats"]:
            latest[key] = row
    values = [
        float(r["value"])
        for r in latest.values()
        if (as_of - _freshness_date(r, as_of)).days <= staleness_days
    ]
    if not values:
        raise NoConsensusError(f"no live estimates for {fiscal_period_end} as of {as_of}")
    values.sort()
    n = len(values)
    mean = sum(values) / n
    median = values[n // 2] if n % 2 else (values[n // 2 - 1] + values[n // 2]) / 2
    std = (sum((v - mean) ** 2 for v in values) / (n - 1)) ** 0.5 if n > 1 else None
    return ConsensusSnapshot(
        mean=mean,
        median=median,
        std=std,
        n_estimates=n,
        as_of=as_of,
        fiscal_period_end=fiscal_period_end,
    )


def consensus_from_summary(
    rows: list[dict], as_of: date, fiscal_period_end: date
) -> ConsensusSnapshot:
    """Latest monthly summary snapshot with statpers <= as_of. Coarser than the
    detail reconstruction (snapshots are monthly) but a useful cross-check."""
    candidates = [
        r
        for r in rows
        if r.get("fpedats") == fiscal_period_end
        and r.get("statpers") is not None
        and r["statpers"] <= as_of
    ]
    if not candidates:
        raise NoConsensusError(f"no summary snapshot for {fiscal_period_end} as of {as_of}")
    row = max(candidates, key=lambda r: r["statpers"])
    return ConsensusSnapshot(
        mean=float(row["meanest"]),
        median=float(row.get("medest", row["meanest"])),
        std=float(row["stdev"]) if row.get("stdev") not in (None, 0) else None,
        n_estimates=int(row.get("numest") or 0),
        as_of=row["statpers"],
        fiscal_period_end=fiscal_period_end,
    )


def fpi_to_period(fpi: str, fpedats: date) -> str:
    """Map IBES FPI + fiscal period end to our period labels.

    FPI '1'-'5' are annual horizons -> '2026FY' style; '6'-'9' (and 'N'-'R'
    extensions) are quarterly -> '2026Q2' style keyed off the period END month.
    """
    if fpi in ("1", "2", "3", "4", "5"):
        return f"{fpedats.year}FY"
    quarter = (fpedats.month - 1) // 3 + 1
    return f"{fpedats.year}Q{quarter}"


def to_report_basis(value: float, cfacshr_estimate: float, cfacshr_report: float) -> float:
    """Bring an UNADJUSTED per-share value stated at estimate time onto the
    report date's share basis using CRSP cumulative share factors.

    Example: 4-for-1 split between estimate and report. CRSP cfacshr is 4.0 on
    the pre-split date and 1.0 after, so a $4.00 pre-split estimate becomes
    $4.00 * 1.0/4.0 = $1.00 — directly comparable to the post-split actual.
    """
    if cfacshr_estimate <= 0 or cfacshr_report <= 0:
        raise ValueError("CRSP share factors must be positive")
    return value * cfacshr_report / cfacshr_estimate


def link_ibes_to_permno(link_rows: list[dict], ibes_ticker: str, as_of: date) -> int | None:
    """Resolve an IBES ticker to a CRSP PERMNO via the WRDS ICLINK table
    (wrdsapps.ibcrsphist): rows carry (ticker, permno, sdate, edate, score),
    score 0 = exact CUSIP+name match ... 5 = weakest. Standard practice:
    accept score <= 2, pick the best-scoring link valid at `as_of`."""
    valid = [
        r
        for r in link_rows
        if r.get("ticker") == ibes_ticker
        and (r.get("sdate") is None or r["sdate"] <= as_of)
        and (r.get("edate") is None or as_of <= r["edate"])
        and (r.get("score") is not None and int(r["score"]) <= 2)
    ]
    if not valid:
        return None
    return int(min(valid, key=lambda r: int(r["score"]))["permno"])


# ---------- config-A factor reconstruction (the plan, as code) ----------


@dataclass(frozen=True)
class PointInTimeFactors:
    """Config-A factors rebuilt with true as-of data — what FMP couldn't give.

    Anchor: consensus is taken as of the trading day BEFORE the announcement,
    so nothing published on or after announcement day can leak in.
    """

    anchor_date: date
    sue: float | None
    eps_surprise_pct: float | None
    guidance_delta: float | None
    consensus: ConsensusSnapshot
    guided_consensus: ConsensusSnapshot | None


def factor_anchor(announce_date: date) -> date:
    """The as-of date for all pre-announcement consensus reads."""
    return prev_trading_day(announce_date)


def point_in_time_factors(
    announce_date: date,
    actual_eps: float,
    reporting_period_end: date,
    detail_rows: list[dict],
    guide_midpoint: float | None = None,
    guided_period_end: date | None = None,
    guided_detail_rows: list[dict] | None = None,
) -> PointInTimeFactors:
    """SUE and guidance_delta from IBES detail, anchored the day before the
    announcement.

    - SUE: (actual - consensus mean) / consensus std, dispersion from the same
      point-in-time snapshot (None if fewer than 2 estimates).
    - guidance_delta: guide midpoint vs consensus FOR THE GUIDED PERIOD, same
      anchor. Period matching is by fiscal period END date — a mismatch is
      unrepresentable because the lookup key is the guided period itself.
    """
    anchor = factor_anchor(announce_date)
    consensus = consensus_from_detail(detail_rows, anchor, reporting_period_end)
    sue = (
        (actual_eps - consensus.mean) / consensus.std
        if consensus.std is not None and consensus.std > 0
        else None
    )
    eps_surprise_pct = (
        (actual_eps - consensus.mean) / abs(consensus.mean) if consensus.mean != 0 else None
    )
    guidance_delta = None
    guided_consensus = None
    if guide_midpoint is not None and guided_period_end is not None:
        guided_consensus = consensus_from_detail(
            guided_detail_rows or [], anchor, guided_period_end
        )
        if guided_consensus.mean != 0:
            guidance_delta = (guide_midpoint - guided_consensus.mean) / abs(guided_consensus.mean)
    return PointInTimeFactors(
        anchor_date=anchor,
        sue=sue,
        eps_surprise_pct=eps_surprise_pct,
        guidance_delta=guidance_delta,
        consensus=consensus,
        guided_consensus=guided_consensus,
    )


def guidance_midpoint_from_ibes(
    guidance_rows: list[dict], as_of: date, period_year: int, period_month_end: int
) -> float | None:
    """Company-issued guidance from the IBES Guidance file: latest row for the
    period announced on or before `as_of`. val_2 is null for point estimates.

    IBES Guidance closes the guide-side gap for config A history (no
    press-release parsing needed); exact column names are confirmed by
    scripts/wrds_smoke.py on first connection."""
    candidates = [
        r
        for r in guidance_rows
        if r.get("anndats") is not None
        and r["anndats"] <= as_of
        and int(r.get("prd_yr", 0)) == period_year
        and int(r.get("prd_mon", 0)) == period_month_end
    ]
    if not candidates:
        return None
    row = max(candidates, key=lambda r: r["anndats"])
    low = float(row["val_1"])
    high = float(row["val_2"]) if row.get("val_2") is not None else low
    return (low + high) / 2


def announcement_window(anndats: date, staleness_days: int = STALENESS_DAYS) -> tuple[date, date]:
    """The detail-row date window worth querying for one announcement:
    staleness horizon before the anchor through the announcement itself."""
    return anndats - timedelta(days=staleness_days + 7), anndats
