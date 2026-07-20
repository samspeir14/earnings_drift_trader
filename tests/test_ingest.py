from datetime import UTC, date, datetime

from sqlalchemy import select

from drifttrader.adapters.mock import MockDataProvider
from drifttrader.data.ingest import sync_earnings_calendar, sync_estimates
from drifttrader.data.models import AuditLog, Company, EarningsEvent, EstimateSnapshot, Metric
from drifttrader.data.point_in_time import consensus_asof

WINDOW = (date(2026, 7, 13), date(2026, 7, 17))


def _sync(session, with_estimates: bool = False) -> MockDataProvider:
    provider = MockDataProvider()
    sync_earnings_calendar(session, provider, *WINDOW)
    if with_estimates:
        events = session.scalars(select(EarningsEvent)).all()
        pairs = [(session.get(Company, e.company_id).symbol, e.fiscal_period) for e in events]
        sync_estimates(session, provider, pairs)
    return provider


def test_calendar_sync_creates_events_with_reaction_days(session):
    _sync(session)
    events = {
        session.get(Company, e.company_id).symbol: e
        for e in session.scalars(select(EarningsEvent)).all()
    }
    assert len(events) == 13
    assert events["ACME"].reaction_date == date(2026, 7, 15)  # AMC Tue -> Wed
    assert events["BOLT"].reaction_date == date(2026, 7, 15)  # BMO Wed -> same day
    assert events["EGGO"].reaction_date == date(2026, 7, 20)  # AMC Fri -> Mon
    assert events["MEGA"].reaction_date == date(2026, 7, 15)  # UNKNOWN treated as AMC
    assert events["MEGA"].timing_confirmed is False
    assert events["ACME"].actual_eps == 1.32


def test_calendar_sync_is_idempotent(session):
    _sync(session)
    _sync(session)
    assert len(session.scalars(select(EarningsEvent)).all()) == 13
    assert len(session.scalars(select(Company)).all()) == 13


def test_company_profiles_hydrated(session):
    _sync(session)
    acme = session.scalars(select(Company).where(Company.symbol == "ACME")).first()
    assert acme is not None
    assert acme.sector == "Industrials"
    assert acme.cik == "0000901111"


def test_estimate_sync_preserves_history_and_dedupes(session):
    provider = _sync(session, with_estimates=True)
    acme = session.scalars(select(Company).where(Company.symbol == "ACME")).first()
    eps_snaps = session.scalars(
        select(EstimateSnapshot).where(
            EstimateSnapshot.company_id == acme.id,
            EstimateSnapshot.metric == Metric.EPS,
        )
    ).all()
    assert len(eps_snaps) == 3  # both pre-announcement snapshots + the revision
    # Re-sync inserts nothing new
    events = session.scalars(select(EarningsEvent)).all()
    pairs = [(session.get(Company, e.company_id).symbol, e.fiscal_period) for e in events]
    inserted = sync_estimates(session, provider, pairs)
    assert inserted == 0


def test_point_in_time_after_ingest(session):
    """End-to-end leakage check through the real ingest path."""
    _sync(session, with_estimates=True)
    acme = session.scalars(select(Company).where(Company.symbol == "ACME")).first()
    decision_time = datetime(2026, 7, 15, 20, 15, tzinfo=UTC)  # 16:15 ET reaction day
    snap = consensus_asof(session, acme.id, "2026Q2", Metric.EPS, decision_time)
    assert snap is not None
    assert snap.consensus == 1.15  # not the post-announcement 1.32


def test_ingest_writes_audit_log(session):
    _sync(session, with_estimates=True)
    actions = {row.action for row in session.scalars(select(AuditLog)).all()}
    assert "calendar_sync" in actions
    assert "estimates_sync" in actions
