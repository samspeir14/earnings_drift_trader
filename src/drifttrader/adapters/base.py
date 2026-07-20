"""Adapter contracts. Every external dependency sits behind one of these
protocols so providers are swappable and tests/demos run fully offline on mocks."""

from __future__ import annotations

from datetime import date, datetime
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel

from drifttrader.data.trading_calendar import EventTiming


class CompanyProfile(BaseModel):
    symbol: str
    name: str | None = None
    cik: str | None = None
    sector: str | None = None
    industry: str | None = None
    market_cap: float | None = None
    is_adr: bool = False
    ipo_date: date | None = None


class EarningsCalendarItem(BaseModel):
    symbol: str
    announce_date: date
    timing: EventTiming = EventTiming.UNKNOWN
    timing_confirmed: bool = False
    fiscal_period: str  # e.g. "2026Q2"
    actual_eps: float | None = None
    actual_revenue: float | None = None


class EstimateData(BaseModel):
    symbol: str
    fiscal_period: str
    metric: str  # "EPS" | "REVENUE"
    consensus: float
    num_analysts: int | None = None
    std_dev: float | None = None  # analyst dispersion, for SUE
    as_of: datetime


class Bar(BaseModel):
    bar_date: date
    open: float
    high: float
    low: float
    close: float
    volume: float


class TranscriptData(BaseModel):
    symbol: str
    fiscal_period: str
    call_datetime: datetime | None = None
    full_text: str
    prepared_text: str | None = None
    qa_text: str | None = None


class FilingRef(BaseModel):
    symbol: str
    cik: str | None = None
    form_type: str  # 10-Q | 10-K
    filed_date: date
    accession_no: str
    url: str | None = None


class PressRelease(BaseModel):
    symbol: str
    fiscal_period: str | None = None
    published_at: datetime
    title: str | None = None
    text: str


class OrderSide(StrEnum):
    BUY = "buy"
    SELL = "sell"


class OrderType(StrEnum):
    LIMIT_ON_OPEN = "limit_on_open"
    LIMIT = "limit"
    MARKET = "market"


class OrderRequest(BaseModel):
    symbol: str
    side: OrderSide
    qty: float
    order_type: OrderType
    limit_price: float | None = None
    client_order_id: str | None = None


class OrderResult(BaseModel):
    broker_order_id: str
    status: str
    filled_qty: float = 0.0
    filled_avg_price: float | None = None


class AccountInfo(BaseModel):
    equity: float
    cash: float
    buying_power: float
    is_paper: bool = True


class BrokerPosition(BaseModel):
    symbol: str
    qty: float
    avg_entry_price: float
    market_value: float | None = None


@runtime_checkable
class DataProvider(Protocol):
    def get_company_profile(self, symbol: str) -> CompanyProfile | None: ...

    def get_earnings_calendar(
        self, start: date, end: date, as_of: date | None = None
    ) -> list[EarningsCalendarItem]:
        """`as_of` requests the calendar as it was known on that date. Live
        providers return current knowledge regardless; mocks honor it so
        backtests can replay announced-date changes."""
        ...

    def get_estimates(self, symbol: str, fiscal_period: str) -> list[EstimateData]: ...

    def get_daily_bars(self, symbol: str, start: date, end: date) -> list[Bar]: ...

    def get_press_release(self, symbol: str, fiscal_period: str) -> PressRelease | None:
        """The earnings press release: guidance text and the definitive
        published_at timestamp used to resolve BMO/AMC timing."""
        ...


@runtime_checkable
class TranscriptProvider(Protocol):
    def get_transcript(
        self, symbol: str, fiscal_period: str, as_of: datetime | None = None
    ) -> TranscriptData | None:
        """Return the transcript if available (transcripts lag calls by hours;
        callers must retry). `as_of` lets mocks/backtests simulate that lag."""
        ...


@runtime_checkable
class FilingProvider(Protocol):
    def list_filings(self, symbol: str, form_types: list[str], since: date) -> list[FilingRef]: ...

    def get_filing_text(self, ref: FilingRef) -> str: ...


@runtime_checkable
class Broker(Protocol):
    def get_account(self) -> AccountInfo: ...

    def get_positions(self) -> list[BrokerPosition]: ...

    def submit_order(self, request: OrderRequest) -> OrderResult: ...

    def cancel_order(self, broker_order_id: str) -> None: ...

    def get_order(self, broker_order_id: str) -> OrderResult | None: ...
