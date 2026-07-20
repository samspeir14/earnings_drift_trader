"""The core leakage guard: the surprise must be computed against the consensus
as it stood at decision time, never a post-announcement revision."""

from datetime import UTC, datetime

from drifttrader.data.models import Company, Metric
from drifttrader.data.point_in_time import consensus_asof, record_snapshot


def _mk_company(session) -> Company:
    company = Company(symbol="ACME", name="Acme Industrial Corp")
    session.add(company)
    session.flush()
    return company


def _seed_snapshots(session, company_id: int) -> None:
    # 30 days out, a few days before the print, and a post-announcement revision
    record_snapshot(
        session, company_id, "2026Q2", Metric.EPS, 1.10, as_of=datetime(2026, 6, 15, 12, tzinfo=UTC)
    )
    record_snapshot(
        session, company_id, "2026Q2", Metric.EPS, 1.15, as_of=datetime(2026, 7, 10, 12, tzinfo=UTC)
    )
    record_snapshot(
        session, company_id, "2026Q2", Metric.EPS, 1.32, as_of=datetime(2026, 7, 20, 12, tzinfo=UTC)
    )


def test_asof_before_announcement_ignores_revision(session):
    company = _mk_company(session)
    _seed_snapshots(session, company.id)
    # Decision time: 16:15 ET on reaction day = 2026-07-15 20:15 UTC
    snap = consensus_asof(
        session,
        company.id,
        "2026Q2",
        Metric.EPS,
        as_of=datetime(2026, 7, 15, 20, 15, tzinfo=UTC),
    )
    assert snap is not None
    assert snap.consensus == 1.15  # NOT the revised 1.32


def test_asof_earlier_window_gets_older_snapshot(session):
    company = _mk_company(session)
    _seed_snapshots(session, company.id)
    snap = consensus_asof(
        session,
        company.id,
        "2026Q2",
        Metric.EPS,
        as_of=datetime(2026, 6, 20, 0, 0, tzinfo=UTC),
    )
    assert snap is not None
    assert snap.consensus == 1.10


def test_asof_before_any_snapshot_returns_none(session):
    company = _mk_company(session)
    _seed_snapshots(session, company.id)
    snap = consensus_asof(
        session,
        company.id,
        "2026Q2",
        Metric.EPS,
        as_of=datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert snap is None


def test_record_snapshot_dedupes_unchanged_consensus(session):
    company = _mk_company(session)
    first = record_snapshot(
        session, company.id, "2026Q2", Metric.EPS, 1.10, as_of=datetime(2026, 6, 15, 12, tzinfo=UTC)
    )
    dup = record_snapshot(
        session, company.id, "2026Q2", Metric.EPS, 1.10, as_of=datetime(2026, 6, 16, 12, tzinfo=UTC)
    )
    assert first is not None
    assert dup is None


def test_metrics_are_independent(session):
    company = _mk_company(session)
    record_snapshot(
        session, company.id, "2026Q2", Metric.EPS, 1.15, as_of=datetime(2026, 7, 10, 12, tzinfo=UTC)
    )
    record_snapshot(
        session,
        company.id,
        "2026Q2",
        Metric.REVENUE,
        498_000_000,
        as_of=datetime(2026, 7, 10, 12, tzinfo=UTC),
    )
    eps = consensus_asof(
        session, company.id, "2026Q2", Metric.EPS, as_of=datetime(2026, 7, 11, tzinfo=UTC)
    )
    rev = consensus_asof(
        session, company.id, "2026Q2", Metric.REVENUE, as_of=datetime(2026, 7, 11, tzinfo=UTC)
    )
    assert eps is not None and eps.consensus == 1.15
    assert rev is not None and rev.consensus == 498_000_000
