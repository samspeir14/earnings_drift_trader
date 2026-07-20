"""Offline mock providers backed by bundled fixture data.

Prices are generated deterministically per symbol (seeded by ticker), with each
symbol's reaction-day behavior (gap, close strength, CLV, volume spike) driven
by scenario parameters in companies.json — so screen tests can rely on exact,
reproducible OHLCV without shipping thousands of hand-written bars.
"""

from __future__ import annotations

import json
import random
from datetime import UTC, date, datetime
from functools import cache
from importlib.resources import files
from itertools import count
from typing import Any

from drifttrader.adapters.base import (
    AccountInfo,
    Bar,
    BrokerPosition,
    CompanyProfile,
    EarningsCalendarItem,
    EstimateData,
    FilingRef,
    OrderRequest,
    OrderResult,
    OrderType,
    PressRelease,
    TranscriptData,
)
from drifttrader.data.trading_calendar import EventTiming, is_trading_day, reaction_day

_SERIES_START = date(2026, 1, 2)
_SERIES_END = date(2026, 12, 31)


@cache
def _load_fixture(name: str) -> Any:
    path = files("drifttrader.adapters") / "fixtures" / name
    return json.loads(path.read_text())


def _parse_dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class MockDataProvider:
    def __init__(self) -> None:
        self._companies: dict[str, Any] = _load_fixture("companies.json")
        self._calendar: list[dict[str, Any]] = _load_fixture("calendar.json")
        self._estimates: dict[str, Any] = _load_fixture("estimates.json")
        self._series_cache: dict[str, dict[date, Bar]] = {}

    def get_company_profile(self, symbol: str) -> CompanyProfile | None:
        entry = self._companies.get(symbol)
        if entry is None:
            return None
        return CompanyProfile.model_validate(entry["profile"])

    def get_earnings_calendar(
        self, start: date, end: date, as_of: date | None = None
    ) -> list[EarningsCalendarItem]:
        """`as_of` simulates announced-date changes: a row with `announced_from`
        returns its `prior_announce_date` before that day (the date later moves,
        which the daily calendar sync must pick up mid-hold)."""
        out = []
        for row in self._calendar:
            row = dict(row)
            moved_from = row.pop("announced_from", None)
            prior_date = row.pop("prior_announce_date", None)
            if (
                as_of is not None
                and moved_from is not None
                and prior_date is not None
                and as_of < date.fromisoformat(moved_from)
            ):
                row["announce_date"] = prior_date
            item = EarningsCalendarItem.model_validate(row)
            if start <= item.announce_date <= end:
                out.append(item)
        return out

    def get_estimates(self, symbol: str, fiscal_period: str) -> list[EstimateData]:
        rows = self._estimates.get(symbol, {}).get(fiscal_period, [])
        return [
            EstimateData(
                symbol=symbol,
                fiscal_period=fiscal_period,
                metric=row["metric"],
                consensus=row["consensus"],
                num_analysts=row.get("num_analysts"),
                std_dev=row.get("std_dev"),
                as_of=_parse_dt(row["as_of"]),
            )
            for row in rows
        ]

    def get_daily_bars(self, symbol: str, start: date, end: date) -> list[Bar]:
        is_market = symbol in ("SPY", "^VIX")
        series = self._market_series(symbol) if is_market else self._series(symbol)
        return [bar for d, bar in sorted(series.items()) if start <= d <= end]

    def get_risk_free_rate(self) -> float:
        """Annualized 13-week T-bill proxy from the market fixture."""
        return float(_load_fixture("market.json")["tbill_annual_rate"])

    def _market_series(self, symbol: str) -> dict[date, Bar]:
        if symbol in self._series_cache:
            return self._series_cache[symbol]
        params = _load_fixture("market.json")[symbol]
        rng = random.Random(symbol)
        series: dict[date, Bar] = {}
        start = date.fromisoformat(params["start"])
        shocks = [
            (date.fromisoformat(s["from"]), date.fromisoformat(s["to"]), s["daily_return"])
            for s in params.get("shocks", [])
        ]
        overrides = [
            (date.fromisoformat(o["from"]), date.fromisoformat(o["to"]), o["level"])
            for o in params.get("overrides", [])
        ]
        prev_close = float(params.get("base_price") or params.get("base_level"))
        d = start
        while d <= _SERIES_END:
            if not is_trading_day(d):
                d = date.fromordinal(d.toordinal() + 1)
                continue
            level_override = next((lv for f, t, lv in overrides if f <= d <= t), None)
            if level_override is not None:
                close = open_ = level_override
                high = low = level_override
                volume = float(params.get("base_volume", 0))
            else:
                shock = next((r for f, t, r in shocks if f <= d <= t), None)
                ret = (
                    shock
                    if shock is not None
                    else (rng.gauss(0, params["noise"]) + params.get("daily_drift", 0.0))
                )
                open_ = prev_close * (1 + rng.gauss(0, params["noise"] / 3))
                close = prev_close * (1 + ret)
                high = max(open_, close) * (1 + abs(rng.gauss(0, params["noise"] / 3)))
                low = min(open_, close) * (1 - abs(rng.gauss(0, params["noise"] / 3)))
                volume = float(params.get("base_volume", 0))
            series[d] = Bar(
                bar_date=d,
                open=round(open_, 4),
                high=round(high, 4),
                low=round(low, 4),
                close=round(close, 4),
                volume=volume,
            )
            prev_close = close
            d = date.fromordinal(d.toordinal() + 1)
        self._series_cache[symbol] = series
        return series

    def get_press_release(self, symbol: str, fiscal_period: str) -> PressRelease | None:
        row = _load_fixture("press_releases.json").get(symbol, {}).get(fiscal_period)
        if row is None:
            return None
        return PressRelease(
            symbol=symbol,
            fiscal_period=fiscal_period,
            published_at=_parse_dt(row["published_at"]),
            title=row.get("title"),
            text=row["text"],
        )

    @staticmethod
    def guidance_history_fixture() -> dict[str, list[dict[str, Any]]]:
        """Historical guidance rows for seeding the guidance table offline."""
        return {k: v for k, v in _load_fixture("guidance_history.json").items() if k != "_comment"}

    def _reaction_dates(self, symbol: str) -> set[date]:
        out = set()
        for row in self._calendar:
            if row["symbol"] == symbol:
                announce = date.fromisoformat(row["announce_date"])
                timing = EventTiming(row.get("timing", "UNKNOWN"))
                out.add(reaction_day(announce, timing))
        return out

    def _series(self, symbol: str) -> dict[date, Bar]:
        if symbol in self._series_cache:
            return self._series_cache[symbol]
        entry = self._companies.get(symbol)
        if entry is None:
            self._series_cache[symbol] = {}
            return {}
        params = entry["bars"]
        scenario = params["reaction"]
        reaction_dates = self._reaction_dates(symbol)
        delist = date.fromisoformat(params["delist_date"]) if params.get("delist_date") else None
        halts = {date.fromisoformat(h) for h in params.get("halt_dates", [])}
        rng = random.Random(symbol)  # deterministic per symbol
        series: dict[date, Bar] = {}
        prev_close = float(params["base_price"])
        past_reaction = False
        d = _SERIES_START
        while d <= _SERIES_END:
            if not is_trading_day(d) or d in halts:
                d = date.fromordinal(d.toordinal() + 1)
                continue
            if delist is not None and d >= delist:
                break
            if d in reaction_dates:
                open_ = prev_close * (1 + scenario["gap_open_pct"])
                close = prev_close * (1 + scenario["day_return_pct"])
                clv = scenario["clv"]
                high = max(open_, close) * 1.02
                low = (close - clv * high) / (1 - clv) if clv < 1 else min(open_, close)
                low = min(low, min(open_, close) * 0.999)
                volume = params["base_volume"] * scenario["volume_mult"]
                past_reaction = True
            else:
                drift = params["drift_after_reaction"] if past_reaction else 0.0
                ret = rng.gauss(0, 0.01) + drift
                open_ = prev_close * (1 + rng.gauss(0, 0.003))
                close = prev_close * (1 + ret)
                high = max(open_, close) * (1 + abs(rng.gauss(0, 0.004)))
                low = min(open_, close) * (1 - abs(rng.gauss(0, 0.004)))
                volume = max(1000.0, params["base_volume"] * (1 + rng.gauss(0, 0.15)))
            series[d] = Bar(
                bar_date=d,
                open=round(open_, 4),
                high=round(high, 4),
                low=round(low, 4),
                close=round(close, 4),
                volume=round(volume),
            )
            prev_close = close
            d = date.fromordinal(d.toordinal() + 1)
        self._series_cache[symbol] = series
        return series


class MockTranscriptProvider:
    """Honors the `available_at` timestamp in fixtures to simulate transcript lag."""

    def __init__(self) -> None:
        self._transcripts: dict[str, Any] = _load_fixture("transcripts.json")

    def get_transcript(
        self, symbol: str, fiscal_period: str, as_of: datetime | None = None
    ) -> TranscriptData | None:
        row = self._transcripts.get(symbol, {}).get(fiscal_period)
        if row is None:
            return None
        if as_of is not None and as_of < _parse_dt(row["available_at"]):
            return None
        prepared = row.get("prepared_text", "")
        qa = row.get("qa_text", "")
        return TranscriptData(
            symbol=symbol,
            fiscal_period=fiscal_period,
            call_datetime=_parse_dt(row["call_datetime"]) if row.get("call_datetime") else None,
            full_text=f"{prepared}\n\n{qa}".strip(),
            prepared_text=prepared or None,
            qa_text=qa or None,
        )


class MockFilingProvider:
    def __init__(self) -> None:
        self._filings: dict[str, list[dict[str, Any]]] = _load_fixture("filings.json")

    def list_filings(self, symbol: str, form_types: list[str], since: date) -> list[FilingRef]:
        out = []
        for row in self._filings.get(symbol, []):
            filed = date.fromisoformat(row["filed_date"])
            if row["form_type"] in form_types and filed >= since:
                out.append(
                    FilingRef(
                        symbol=symbol,
                        form_type=row["form_type"],
                        filed_date=filed,
                        accession_no=row["accession_no"],
                    )
                )
        return sorted(out, key=lambda r: r.filed_date)

    def get_filing_text(self, ref: FilingRef) -> str:
        for row in self._filings.get(ref.symbol, []):
            if row["accession_no"] == ref.accession_no:
                return (
                    "Item 1A. Risk Factors\n"
                    + row["risk_factors"]
                    + "\n\nItem 2. Management's Discussion and Analysis\n"
                    + row["mda"]
                )
        raise KeyError(f"No fixture filing {ref.accession_no}")


class MockBroker:
    """In-memory paper broker. auto_fill=True fills limit orders immediately at
    the limit price, which is enough for wiring tests; the backtester has its
    own fill model."""

    def __init__(self, cash: float = 10_000.0, auto_fill: bool = True) -> None:
        self._cash = cash
        self._auto_fill = auto_fill
        self._orders: dict[str, dict[str, Any]] = {}
        self._positions: dict[str, BrokerPosition] = {}
        self._ids = count(1)

    def get_account(self) -> AccountInfo:
        market_value = sum(p.qty * p.avg_entry_price for p in self._positions.values())
        equity = self._cash + market_value
        return AccountInfo(equity=equity, cash=self._cash, buying_power=self._cash, is_paper=True)

    def get_positions(self) -> list[BrokerPosition]:
        return list(self._positions.values())

    def submit_order(self, request: OrderRequest) -> OrderResult:
        order_id = f"mock-{next(self._ids)}"
        record = {"request": request, "status": "accepted", "filled_qty": 0.0, "filled_price": None}
        self._orders[order_id] = record
        can_fill = request.limit_price is not None and request.order_type in (
            OrderType.LIMIT,
            OrderType.LIMIT_ON_OPEN,
        )
        if self._auto_fill and can_fill:
            self._fill(order_id, float(request.limit_price))  # type: ignore[arg-type]
        return self._result(order_id)

    def _fill(self, order_id: str, price: float) -> None:
        record = self._orders[order_id]
        request: OrderRequest = record["request"]
        record.update(status="filled", filled_qty=request.qty, filled_price=price)
        signed = request.qty if request.side.value == "buy" else -request.qty
        self._cash -= signed * price
        existing = self._positions.get(request.symbol)
        if existing is None:
            if signed > 0:
                self._positions[request.symbol] = BrokerPosition(
                    symbol=request.symbol, qty=signed, avg_entry_price=price
                )
        else:
            new_qty = existing.qty + signed
            if new_qty <= 0:
                self._positions.pop(request.symbol)
            else:
                avg = (
                    (existing.qty * existing.avg_entry_price + max(signed, 0) * price) / new_qty
                    if signed > 0
                    else existing.avg_entry_price
                )
                self._positions[request.symbol] = BrokerPosition(
                    symbol=request.symbol, qty=new_qty, avg_entry_price=avg
                )

    def simulate_fill(self, broker_order_id: str, price: float) -> None:
        if self._orders[broker_order_id]["status"] == "accepted":
            self._fill(broker_order_id, price)

    def cancel_order(self, broker_order_id: str) -> None:
        record = self._orders.get(broker_order_id)
        if record is None:
            raise KeyError(broker_order_id)
        if record["status"] == "accepted":
            record["status"] = "canceled"

    def get_order(self, broker_order_id: str) -> OrderResult | None:
        if broker_order_id not in self._orders:
            return None
        return self._result(broker_order_id)

    def _result(self, order_id: str) -> OrderResult:
        record = self._orders[order_id]
        return OrderResult(
            broker_order_id=order_id,
            status=record["status"],
            filled_qty=record["filled_qty"],
            filled_avg_price=record["filled_price"],
        )


def frozen_now() -> datetime:
    """A stable 'now' inside the fixture window (16:15 ET on ACME's reaction day)."""
    return datetime(2026, 7, 15, 20, 15, tzinfo=UTC)
