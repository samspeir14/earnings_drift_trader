"""SQLAlchemy ORM models. Every ingested datum carries an as_of timestamp so the
backtester and screens can enforce point-in-time discipline."""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from drifttrader.data.trading_calendar import EventTiming


def utcnow() -> datetime:
    return datetime.now(UTC)


class Metric(StrEnum):
    EPS = "EPS"
    REVENUE = "REVENUE"


class CandidateStatus(StrEnum):
    PENDING = "PENDING"  # passed quant screen, awaiting NLP / ranking
    QUANT_ONLY = "QUANT_ONLY"  # scored without transcript (transcript lag)
    SCORED = "SCORED"  # fully scored
    VETOED = "VETOED"  # bottom-quintile nlp_score
    ORDERED = "ORDERED"
    SKIPPED = "SKIPPED"  # ranked below cutoff / portfolio constraints


class OrderStatus(StrEnum):
    STAGED = "STAGED"
    SUBMITTED = "SUBMITTED"
    FILLED = "FILLED"
    PARTIAL = "PARTIAL"
    CANCELED = "CANCELED"
    REJECTED = "REJECTED"


class PositionStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSON}  # noqa: RUF012 — SQLAlchemy class-level config


class Company(Base):
    __tablename__ = "companies"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(12), unique=True, index=True)
    name: Mapped[str | None] = mapped_column(String(200))
    cik: Mapped[str | None] = mapped_column(String(10), index=True)
    sector: Mapped[str | None] = mapped_column(String(64))  # GICS sector
    industry: Mapped[str | None] = mapped_column(String(128))
    market_cap: Mapped[float | None] = mapped_column(Float)
    is_adr: Mapped[bool] = mapped_column(Boolean, default=False)
    ipo_date: Mapped[date | None] = mapped_column(Date)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    events: Mapped[list[EarningsEvent]] = relationship(back_populates="company")


class EarningsEvent(Base):
    __tablename__ = "earnings_events"
    __table_args__ = (UniqueConstraint("company_id", "fiscal_period"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    fiscal_period: Mapped[str] = mapped_column(String(10))  # e.g. "2026Q2"
    announce_date: Mapped[date] = mapped_column(Date, index=True)
    timing: Mapped[EventTiming] = mapped_column(String(8), default=EventTiming.UNKNOWN)
    timing_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    reaction_date: Mapped[date] = mapped_column(Date, index=True)
    actual_eps: Mapped[float | None] = mapped_column(Float)
    actual_revenue: Mapped[float | None] = mapped_column(Float)
    source: Mapped[str | None] = mapped_column(String(32))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    company: Mapped[Company] = relationship(back_populates="events")


class EstimateSnapshot(Base):
    """Append-only consensus snapshots. The surprise calculation must use the
    latest snapshot with as_of <= decision time — never a later revision."""

    __tablename__ = "estimate_snapshots"
    __table_args__ = (Index("ix_estimates_pit", "company_id", "fiscal_period", "metric", "as_of"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    fiscal_period: Mapped[str] = mapped_column(String(10))
    metric: Mapped[Metric] = mapped_column(String(10))
    consensus: Mapped[float] = mapped_column(Float)
    num_analysts: Mapped[int | None] = mapped_column(Integer)
    std_dev: Mapped[float | None] = mapped_column(Float)  # estimate dispersion, for SUE
    source: Mapped[str | None] = mapped_column(String(32))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Guidance(Base):
    __tablename__ = "guidance"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("earnings_events.id"), index=True)
    guided_period: Mapped[str] = mapped_column(String(10))  # period being guided
    metric: Mapped[Metric] = mapped_column(String(10))
    low: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    midpoint: Mapped[float | None] = mapped_column(Float)
    prior_low: Mapped[float | None] = mapped_column(Float)
    prior_high: Mapped[float | None] = mapped_column(Float)
    prior_midpoint: Mapped[float | None] = mapped_column(Float)
    consensus_at_time: Mapped[float | None] = mapped_column(Float)
    guidance_delta: Mapped[float | None] = mapped_column(Float)  # (mid - consensus)/consensus
    qualitative_only: Mapped[bool] = mapped_column(Boolean, default=False)
    low_confidence: Mapped[bool] = mapped_column(Boolean, default=False)
    manual_override: Mapped[bool] = mapped_column(Boolean, default=False)
    raw_text: Mapped[str | None] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class GuidanceOverride(Base):
    """Manual overrides for press-release guidance the parser could not handle.
    A screen run that finds no parseable guidance checks here; if a row exists
    for (company, event period, metric) it is used verbatim. Populated by a
    human via `drifttrader add-override` after reading the release."""

    __tablename__ = "guidance_overrides"
    __table_args__ = (UniqueConstraint("company_id", "event_fiscal_period", "metric"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    event_fiscal_period: Mapped[str] = mapped_column(String(10))  # the reporting quarter
    guided_period: Mapped[str] = mapped_column(String(10))  # the period being guided
    metric: Mapped[Metric] = mapped_column(String(10))
    low: Mapped[float | None] = mapped_column(Float)
    high: Mapped[float | None] = mapped_column(Float)
    midpoint: Mapped[float] = mapped_column(Float)
    prior_midpoint: Mapped[float | None] = mapped_column(Float)
    note: Mapped[str | None] = mapped_column(String(300))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Transcript(Base):
    __tablename__ = "transcripts"

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("earnings_events.id"), index=True)
    fiscal_period: Mapped[str] = mapped_column(String(10))
    call_datetime: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    full_text: Mapped[str] = mapped_column(Text)
    prepared_text: Mapped[str | None] = mapped_column(Text)
    qa_text: Mapped[str | None] = mapped_column(Text)
    source: Mapped[str | None] = mapped_column(String(32))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Filing(Base):
    __tablename__ = "filings"
    __table_args__ = (UniqueConstraint("accession_no"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    company_id: Mapped[int] = mapped_column(ForeignKey("companies.id"), index=True)
    form_type: Mapped[str] = mapped_column(String(10))  # 10-Q, 10-K
    filed_date: Mapped[date] = mapped_column(Date, index=True)
    accession_no: Mapped[str] = mapped_column(String(30))
    url: Mapped[str | None] = mapped_column(String(300))
    risk_factors_text: Mapped[str | None] = mapped_column(Text)
    mda_text: Mapped[str | None] = mapped_column(Text)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class NlpScore(Base):
    __tablename__ = "nlp_scores"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("earnings_events.id"), index=True)
    tone_delta_z: Mapped[float | None] = mapped_column(Float)
    qa_score_z: Mapped[float | None] = mapped_column(Float)
    specificity_delta_z: Mapped[float | None] = mapped_column(Float)
    filing_diff_z: Mapped[float | None] = mapped_column(Float)
    nlp_score: Mapped[float | None] = mapped_column(Float)
    vetoed: Mapped[bool] = mapped_column(Boolean, default=False)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ScreenResult(Base):
    __tablename__ = "screen_results"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("earnings_events.id"), index=True)
    eps_surprise_pct: Mapped[float | None] = mapped_column(Float)
    eps_surprise_abs: Mapped[float | None] = mapped_column(Float)
    eps_used_abs_fallback: Mapped[bool] = mapped_column(Boolean, default=False)
    sue: Mapped[float | None] = mapped_column(Float)
    revenue_surprise_pct: Mapped[float | None] = mapped_column(Float)
    guidance_delta: Mapped[float | None] = mapped_column(Float)
    guided_period: Mapped[str | None] = mapped_column(String(10))
    guidance_from_override: Mapped[bool] = mapped_column(Boolean, default=False)
    raise_z: Mapped[float | None] = mapped_column(Float)
    reaction_return: Mapped[float | None] = mapped_column(Float)
    clv: Mapped[float | None] = mapped_column(Float)
    volume_ratio: Mapped[float | None] = mapped_column(Float)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    # Passes every gate EXCEPT guidance (config B: isolates guidance-coverage
    # selection bias in backtests; guidance is still computed for coverage stats).
    passed_ex_guidance: Mapped[bool] = mapped_column(Boolean, default=False)
    unconfirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    reject_reason: Mapped[str | None] = mapped_column(String(300))
    decision_time: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    inputs: Mapped[dict[str, Any] | None] = mapped_column(JSON)  # auditability
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Candidate(Base):
    __tablename__ = "candidates"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("earnings_events.id"), index=True)
    screen_result_id: Mapped[int] = mapped_column(ForeignKey("screen_results.id"))
    composite_score: Mapped[float | None] = mapped_column(Float)
    ranks: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    status: Mapped[CandidateStatus] = mapped_column(String(12), default=CandidateStatus.PENDING)
    decision_price: Mapped[float | None] = mapped_column(Float)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Order(Base):
    __tablename__ = "orders"

    id: Mapped[int] = mapped_column(primary_key=True)
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id"))
    symbol: Mapped[str] = mapped_column(String(12), index=True)
    side: Mapped[str] = mapped_column(String(4))  # buy / sell (long-only: sells close only)
    qty: Mapped[float] = mapped_column(Float)
    order_type: Mapped[str] = mapped_column(String(16))  # limit_on_open, limit, market
    limit_price: Mapped[float | None] = mapped_column(Float)
    decision_price: Mapped[float | None] = mapped_column(Float)
    status: Mapped[OrderStatus] = mapped_column(String(12), default=OrderStatus.STAGED)
    broker_order_id: Mapped[str | None] = mapped_column(String(64), index=True)
    reason: Mapped[str | None] = mapped_column(String(200))  # entry / exit rule that fired
    trade_date: Mapped[date | None] = mapped_column(Date, index=True)
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Fill(Base):
    __tablename__ = "fills"

    id: Mapped[int] = mapped_column(primary_key=True)
    order_id: Mapped[int] = mapped_column(ForeignKey("orders.id"), index=True)
    qty: Mapped[float] = mapped_column(Float)
    price: Mapped[float] = mapped_column(Float)
    filled_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Position(Base):
    __tablename__ = "positions"

    id: Mapped[int] = mapped_column(primary_key=True)
    symbol: Mapped[str] = mapped_column(String(12), index=True)
    candidate_id: Mapped[int | None] = mapped_column(ForeignKey("candidates.id"))
    qty: Mapped[float] = mapped_column(Float)
    entry_price: Mapped[float] = mapped_column(Float)
    entry_date: Mapped[date] = mapped_column(Date)
    peak_close: Mapped[float | None] = mapped_column(Float)  # for trailing stop
    next_earnings_date: Mapped[date | None] = mapped_column(Date)
    exit_date: Mapped[date | None] = mapped_column(Date)
    exit_price: Mapped[float | None] = mapped_column(Float)
    exit_reason: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[PositionStatus] = mapped_column(String(8), default=PositionStatus.OPEN)
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DailyPnl(Base):
    __tablename__ = "daily_pnl"
    __table_args__ = (UniqueConstraint("pnl_date"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    pnl_date: Mapped[date] = mapped_column(Date, index=True)
    equity: Mapped[float] = mapped_column(Float)
    cash: Mapped[float] = mapped_column(Float)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    unrealized_pnl: Mapped[float] = mapped_column(Float, default=0.0)
    drawdown_from_hwm: Mapped[float] = mapped_column(Float, default=0.0)
    notes: Mapped[str | None] = mapped_column(String(300))
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class BacktestRun(Base):
    __tablename__ = "backtest_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    label: Mapped[str | None] = mapped_column(String(100))
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    config_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    results_json: Mapped[dict[str, Any] | None] = mapped_column(JSON)


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(40))  # job / cli command / module
    action: Mapped[str] = mapped_column(String(80))
    inputs: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    outputs: Mapped[dict[str, Any] | None] = mapped_column(JSON)
