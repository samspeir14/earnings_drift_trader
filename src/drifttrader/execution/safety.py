"""Order-safety rails. All pure functions so every rule is unit-testable.
These run before ANY order reaches a broker adapter — no exceptions."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from drifttrader.adapters.base import OrderRequest


@dataclass(frozen=True)
class SafetyContext:
    max_order_notional: float
    max_moved_from_decision_pct: float
    max_orders_per_symbol_per_day: int
    kill_switch_active: bool
    circuit_breaker_active: bool


@dataclass(frozen=True)
class SafetyVerdict:
    ok: bool
    reason: str = ""


def check_order(
    request: OrderRequest,
    decision_price: float,
    current_price: float,
    orders_today_for_symbol: int,
    ctx: SafetyContext,
) -> SafetyVerdict:
    """Gauntlet for a staged entry order. First failure wins."""
    if ctx.kill_switch_active:
        return SafetyVerdict(False, "kill switch active")
    if ctx.circuit_breaker_active and request.side.value == "buy":
        return SafetyVerdict(False, "circuit breaker: new entries blocked")
    if orders_today_for_symbol >= ctx.max_orders_per_symbol_per_day:
        return SafetyVerdict(False, "max orders per symbol per day reached")
    notional = request.qty * (request.limit_price or current_price)
    if notional > ctx.max_order_notional:
        return SafetyVerdict(
            False, f"notional {notional:.0f} exceeds cap {ctx.max_order_notional:.0f}"
        )
    if decision_price > 0:
        moved = abs(current_price - decision_price) / decision_price
        if moved > ctx.max_moved_from_decision_pct:
            return SafetyVerdict(
                False,
                f"moved {moved:.1%} from decision price (cap {ctx.max_moved_from_decision_pct:.1%})",
            )
    return SafetyVerdict(True)


def circuit_breaker_tripped(
    equity: float,
    open_equity: float,
    high_water_mark: float,
    intraday_halt_pct: float,
    hwm_halt_pct: float,
) -> str | None:
    """Returns the trip reason, or None. Trips block NEW entries only —
    nothing is auto-liquidated."""
    if open_equity > 0 and (open_equity - equity) / open_equity > intraday_halt_pct:
        return f"intraday drawdown > {intraday_halt_pct:.0%}"
    if high_water_mark > 0 and (high_water_mark - equity) / high_water_mark > hwm_halt_pct:
        return f"drawdown from high-water mark > {hwm_halt_pct:.0%}"
    return None


def is_duplicate_order(symbol: str, trade_date: date, existing: set[tuple[str, date]]) -> bool:
    return (symbol, trade_date) in existing
