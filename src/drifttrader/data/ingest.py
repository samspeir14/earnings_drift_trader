"""Ingestion jobs: earnings calendar and consensus-estimate snapshots.

Idempotent: events upsert on (company, fiscal_period); estimate snapshots are
append-only with duplicate suppression (see point_in_time.record_snapshot).
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from drifttrader.adapters.base import DataProvider
from drifttrader.data.db import audit
from drifttrader.data.models import Company, EarningsEvent, Guidance, Metric
from drifttrader.data.point_in_time import record_snapshot
from drifttrader.data.trading_calendar import classify_timing_from_timestamp, reaction_day

log = structlog.get_logger(__name__)


def get_or_create_company(session: Session, symbol: str, provider: DataProvider) -> Company:
    company = session.scalars(select(Company).where(Company.symbol == symbol)).first()
    if company is not None:
        return company
    profile = provider.get_company_profile(symbol)
    company = Company(symbol=symbol)
    if profile is not None:
        company.name = profile.name
        company.cik = profile.cik
        company.sector = profile.sector
        company.industry = profile.industry
        company.market_cap = profile.market_cap
        company.is_adr = profile.is_adr
        company.ipo_date = profile.ipo_date
    session.add(company)
    session.flush()
    return company


def sync_earnings_calendar(
    session: Session,
    provider: DataProvider,
    start: date,
    end: date,
    as_of: date | None = None,
) -> int:
    """Upsert calendar items into earnings_events; returns rows touched.
    `as_of` is forwarded so backtests can replay the calendar as known then."""
    items = provider.get_earnings_calendar(start, end, as_of=as_of)
    touched = 0
    for item in items:
        company = get_or_create_company(session, item.symbol, provider)
        event = session.scalars(
            select(EarningsEvent).where(
                EarningsEvent.company_id == company.id,
                EarningsEvent.fiscal_period == item.fiscal_period,
            )
        ).first()
        if event is None:
            event = EarningsEvent(company_id=company.id, fiscal_period=item.fiscal_period)
            session.add(event)
        event.announce_date = item.announce_date
        # Never downgrade resolved timing back to the calendar's UNKNOWN.
        if item.timing_confirmed or not event.timing_confirmed:
            event.timing = item.timing
            event.timing_confirmed = item.timing_confirmed
            event.reaction_date = reaction_day(item.announce_date, item.timing)
        if item.actual_eps is not None:
            event.actual_eps = item.actual_eps
        if item.actual_revenue is not None:
            event.actual_revenue = item.actual_revenue
        event.source = provider.__class__.__name__
        touched += 1
    audit(
        session,
        actor="ingest.sync_earnings_calendar",
        action="calendar_sync",
        inputs={"start": start.isoformat(), "end": end.isoformat()},
        outputs={"events_touched": touched},
    )
    log.info("calendar_synced", start=str(start), end=str(end), events=touched)
    return touched


def seed_guidance_history(
    session: Session, provider: DataProvider, history: dict[str, list[dict]]
) -> int:
    """Insert historical guidance rows (for raise_z) idempotently. In live
    operation this history accumulates from parsed press releases; offline runs
    seed it from the bundled fixture."""
    inserted = 0
    for symbol, rows in history.items():
        company = get_or_create_company(session, symbol, provider)
        for row in rows:
            exists = session.scalars(
                select(Guidance).where(
                    Guidance.company_id == company.id,
                    Guidance.guided_period == row["guided_period"],
                    Guidance.metric == Metric(row["metric"]),
                    Guidance.midpoint == row["midpoint"],
                )
            ).first()
            if exists:
                continue
            session.add(
                Guidance(
                    company_id=company.id,
                    guided_period=row["guided_period"],
                    metric=Metric(row["metric"]),
                    midpoint=row["midpoint"],
                    prior_midpoint=row.get("prior_midpoint"),
                    as_of=datetime.fromisoformat(row["as_of"].replace("Z", "+00:00")),
                )
            )
            inserted += 1
    return inserted


def resolve_unknown_timings(session: Session, provider: DataProvider) -> int:
    """Resolve unconfirmed BMO/AMC timing from the press-release timestamp.

    UNKNOWN timing gets the conservative AMC (T+1) rule at ingest; once the
    press release exists its timestamp is definitive. Reclassify, recompute the
    reaction day, and audit-log the correction. Returns events corrected.
    """
    corrected = 0
    events = session.scalars(
        select(EarningsEvent).where(EarningsEvent.timing_confirmed.is_(False))
    ).all()
    for event in events:
        company = session.get(Company, event.company_id)
        release = provider.get_press_release(company.symbol, event.fiscal_period)
        if release is None:
            continue
        new_timing, note = classify_timing_from_timestamp(release.published_at)
        old_timing = event.timing
        old_reaction = event.reaction_date
        event.timing = new_timing
        event.timing_confirmed = True
        event.reaction_date = reaction_day(event.announce_date, new_timing)
        if event.timing != old_timing or event.reaction_date != old_reaction:
            corrected += 1
            audit(
                session,
                actor="ingest.resolve_unknown_timings",
                action="timing_corrected",
                inputs={
                    "symbol": company.symbol,
                    "fiscal_period": event.fiscal_period,
                    "press_release_at": release.published_at.isoformat(),
                },
                outputs={
                    "old_timing": str(old_timing),
                    "new_timing": str(new_timing),
                    "old_reaction_date": old_reaction.isoformat(),
                    "new_reaction_date": event.reaction_date.isoformat(),
                    "note": note,
                },
            )
            log.info(
                "timing_corrected",
                symbol=company.symbol,
                old=str(old_timing),
                new=str(new_timing),
                reaction=str(event.reaction_date),
            )
    return corrected


def sync_estimates(
    session: Session,
    provider: DataProvider,
    symbols_periods: list[tuple[str, str]],
    as_of: datetime | None = None,
) -> int:
    """Snapshot current consensus for the given (symbol, fiscal_period) pairs.

    `as_of` defaults to now; mocks provide historical as_of on each estimate,
    which takes precedence so fixtures can replay history point-in-time.
    """
    inserted = 0
    for symbol, period in symbols_periods:
        company = get_or_create_company(session, symbol, provider)
        for est in provider.get_estimates(symbol, period):
            snap = record_snapshot(
                session,
                company_id=company.id,
                fiscal_period=period,
                metric=Metric(est.metric),
                consensus=est.consensus,
                num_analysts=est.num_analysts,
                std_dev=est.std_dev,
                source=provider.__class__.__name__,
                as_of=est.as_of or as_of or datetime.now(UTC),
            )
            if snap is not None:
                inserted += 1
    audit(
        session,
        actor="ingest.sync_estimates",
        action="estimates_sync",
        inputs={"pairs": [f"{s}:{p}" for s, p in symbols_periods]},
        outputs={"snapshots_inserted": inserted},
    )
    log.info("estimates_synced", pairs=len(symbols_periods), inserted=inserted)
    return inserted
