"""Point-in-time reads. The one rule: nothing with as_of > decision time is
visible. The surprise must be computed against the consensus as it stood before
the announcement, never a post-announcement revision."""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from drifttrader.data.models import EstimateSnapshot, Metric


def consensus_asof(
    session: Session,
    company_id: int,
    fiscal_period: str,
    metric: Metric,
    as_of: datetime,
) -> EstimateSnapshot | None:
    """Latest consensus snapshot visible at `as_of` (i.e. snapshot.as_of <= as_of)."""
    stmt = (
        select(EstimateSnapshot)
        .where(
            EstimateSnapshot.company_id == company_id,
            EstimateSnapshot.fiscal_period == fiscal_period,
            EstimateSnapshot.metric == metric,
            EstimateSnapshot.as_of <= as_of,
        )
        .order_by(EstimateSnapshot.as_of.desc())
        .limit(1)
    )
    return session.scalars(stmt).first()


def record_snapshot(
    session: Session,
    company_id: int,
    fiscal_period: str,
    metric: Metric,
    consensus: float,
    as_of: datetime,
    num_analysts: int | None = None,
    std_dev: float | None = None,
    source: str | None = None,
) -> EstimateSnapshot | None:
    """Append a snapshot, skipping if it duplicates the latest visible one.

    Append-only by design: snapshots are never updated or deleted, so history
    can always be replayed as it was known at the time.
    """
    latest = consensus_asof(session, company_id, fiscal_period, metric, as_of)
    if (
        latest is not None
        and latest.consensus == consensus
        and latest.num_analysts == num_analysts
        and latest.std_dev == std_dev
    ):
        return None
    snap = EstimateSnapshot(
        company_id=company_id,
        fiscal_period=fiscal_period,
        metric=metric,
        consensus=consensus,
        num_analysts=num_analysts,
        std_dev=std_dev,
        source=source,
        as_of=as_of,
    )
    session.add(snap)
    return snap
