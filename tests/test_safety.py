from datetime import date
from pathlib import Path

import pytest

from drifttrader.adapters.alpaca import AlpacaBroker, LiveTradingNotAuthorized
from drifttrader.adapters.base import OrderRequest, OrderSide, OrderType
from drifttrader.execution.safety import (
    SafetyContext,
    check_order,
    circuit_breaker_tripped,
    is_duplicate_order,
)
from drifttrader.ops import killswitch

CTX = SafetyContext(
    max_order_notional=2_000,
    max_moved_from_decision_pct=0.02,
    max_orders_per_symbol_per_day=1,
    kill_switch_active=False,
    circuit_breaker_active=False,
)


def _buy(qty: float = 10, limit: float = 100.0) -> OrderRequest:
    return OrderRequest(
        symbol="ACME",
        side=OrderSide.BUY,
        qty=qty,
        order_type=OrderType.LIMIT_ON_OPEN,
        limit_price=limit,
    )


class TestCheckOrder:
    def test_clean_order_passes(self):
        verdict = check_order(
            _buy(), decision_price=100.0, current_price=100.5, orders_today_for_symbol=0, ctx=CTX
        )
        assert verdict.ok

    def test_kill_switch_blocks(self):
        ctx = SafetyContext(**{**CTX.__dict__, "kill_switch_active": True})
        verdict = check_order(_buy(), 100.0, 100.0, 0, ctx)
        assert not verdict.ok and "kill switch" in verdict.reason

    def test_circuit_breaker_blocks_buys(self):
        ctx = SafetyContext(**{**CTX.__dict__, "circuit_breaker_active": True})
        verdict = check_order(_buy(), 100.0, 100.0, 0, ctx)
        assert not verdict.ok and "circuit breaker" in verdict.reason

    def test_circuit_breaker_allows_sells(self):
        ctx = SafetyContext(**{**CTX.__dict__, "circuit_breaker_active": True})
        sell = OrderRequest(
            symbol="ACME",
            side=OrderSide.SELL,
            qty=10,
            order_type=OrderType.LIMIT,
            limit_price=100.0,
        )
        assert check_order(sell, 100.0, 100.0, 0, ctx).ok

    def test_notional_cap(self):
        verdict = check_order(_buy(qty=30, limit=100.0), 100.0, 100.0, 0, CTX)
        assert not verdict.ok and "notional" in verdict.reason

    def test_moved_from_decision_price(self):
        verdict = check_order(
            _buy(), decision_price=100.0, current_price=103.0, orders_today_for_symbol=0, ctx=CTX
        )
        assert not verdict.ok and "decision price" in verdict.reason

    def test_one_order_per_symbol_per_day(self):
        verdict = check_order(_buy(), 100.0, 100.0, orders_today_for_symbol=1, ctx=CTX)
        assert not verdict.ok and "per day" in verdict.reason


class TestCircuitBreaker:
    def test_intraday_drawdown_trips(self):
        reason = circuit_breaker_tripped(
            equity=9_500,
            open_equity=10_000,
            high_water_mark=10_000,
            intraday_halt_pct=0.04,
            hwm_halt_pct=0.08,
        )
        assert reason is not None and "intraday" in reason

    def test_hwm_drawdown_trips(self):
        reason = circuit_breaker_tripped(
            equity=9_100,
            open_equity=9_200,
            high_water_mark=10_000,
            intraday_halt_pct=0.04,
            hwm_halt_pct=0.08,
        )
        assert reason is not None and "high-water" in reason

    def test_no_trip(self):
        assert circuit_breaker_tripped(9_900, 10_000, 10_000, 0.04, 0.08) is None


class TestDuplicateAndKill:
    def test_duplicate_order(self):
        existing = {("ACME", date(2026, 7, 16))}
        assert is_duplicate_order("ACME", date(2026, 7, 16), existing)
        assert not is_duplicate_order("BOLT", date(2026, 7, 16), existing)

    def test_kill_file_lifecycle(self, tmp_path: Path):
        assert not killswitch.kill_switch_active(tmp_path)
        killswitch.engage(tmp_path, reason="test")
        assert killswitch.kill_switch_active(tmp_path)
        assert killswitch.release(tmp_path)
        assert not killswitch.kill_switch_active(tmp_path)


class TestLiveTradingGate:
    def test_live_requires_env_flag(self):
        with pytest.raises(LiveTradingNotAuthorized, match="LIVE_TRADING"):
            AlpacaBroker("key", "secret", paper=False, live_trading_env=False)

    def test_live_requires_confirmation_phrase(self):
        with pytest.raises(LiveTradingNotAuthorized, match="confirmation phrase"):
            AlpacaBroker(
                "key", "secret", paper=False, live_trading_env=True, live_confirmation="yes please"
            )

    def test_paper_needs_no_gate(self):
        broker = AlpacaBroker("key", "secret", paper=True)
        assert broker is not None
