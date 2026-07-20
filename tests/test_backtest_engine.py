"""Integration tests: the engine over the full fixture scenario set.

Every stress scenario the fixtures script must land exactly:
- KAPT delists mid-hold; TRIP halts for a day; GYRO's next earnings date moves
  after entry; ZBLK's entry falls in the regime blackout; DIPR trips the
  trailing stop; BOLT exits 2 trading days before earnings across a holiday.
"""

from datetime import date

import pytest

from drifttrader.adapters.mock import MockDataProvider
from drifttrader.backtest.engine import BacktestEngine
from drifttrader.backtest.reports import render_report, spy_benchmark
from drifttrader.settings import Config, PortfolioConfig, RegimeConfig, RiskConfig

START, END = date(2026, 7, 6), date(2026, 10, 15)


def _run(variant="A", idle_mode="tbill", config=None):
    return BacktestEngine(
        MockDataProvider(),
        config or Config(),
        START,
        END,
        variant=variant,
        idle_mode=idle_mode,
    ).run()


@pytest.fixture(scope="module")
def result_a():
    return _run("A", "tbill")


@pytest.fixture(scope="module")
def result_b():
    return _run("B", "tbill")


def _trade(result, symbol):
    matches = [t for t in result.trades if t.symbol == symbol]
    assert len(matches) == 1, f"{symbol}: expected exactly one trade, got {len(matches)}"
    return matches[0]


class TestConfigA:
    def test_expected_trade_set(self, result_a):
        assert {t.symbol for t in result_a.trades} == {
            "KAPT",
            "ACME",
            "TRIP",
            "BOLT",
            "GYRO",
            "DIPR",
            "EGGO",
        }

    def test_all_trades_closed_with_costs(self, result_a):
        for t in result_a.trades:
            assert t.exit_fill is not None
            assert t.entry_fill > t.decision_price * 0.97  # buy fill near/above open

    def test_equity_curve_consistent(self, result_a):
        assert result_a.equity_curve[0][1] > 0
        final = result_a.equity_curve[-1][1]
        pnl = sum(t.pnl for t in result_a.trades)
        # final equity = capital + trade pnl + t-bill accrual (small, positive)
        assert final == pytest.approx(10_000 + pnl, rel=0.02)


class TestScenarioDelisting:
    def test_kapt_closed_as_delisted(self, result_a):
        t = _trade(result_a, "KAPT")
        assert t.exit_reason == "delisted"
        # last bar 2026-08-07; 3 missing sessions -> closed on 08-12 at last close
        assert t.exit_date == date(2026, 8, 12)


class TestScenarioHalt:
    def test_trip_survives_halt_and_exits_max_hold(self, result_a):
        t = _trade(result_a, "TRIP")
        assert t.exit_reason == "max_hold"
        assert t.exit_date == date(2026, 9, 14)  # entry 07-16 + 60 calendar days
        # the halt day contributed no close to the path
        bars = MockDataProvider().get_daily_bars("TRIP", date(2026, 7, 27), date(2026, 7, 29))
        assert [b.bar_date for b in bars] == [date(2026, 7, 27), date(2026, 7, 29)]


class TestScenarioMovedEarnings:
    def test_gyro_exits_on_moved_date(self, result_a):
        t = _trade(result_a, "GYRO")
        assert t.exit_reason == "pre_earnings"
        # Q3 date moved 2026-10-14 -> 2026-09-15 on 08-01; 2 trading days before = 09-11.
        # Without the daily recheck the 60-day cap (09-15) would have fired instead.
        assert t.exit_date == date(2026, 9, 11)


class TestScenarioPreEarningsHoliday:
    def test_bolt_exit_skips_labor_day(self, result_a):
        t = _trade(result_a, "BOLT")
        assert t.exit_reason == "pre_earnings"
        # earnings 09-09; 2 trading days before, across Labor Day 09-07 -> 09-04
        assert t.exit_date == date(2026, 9, 4)


class TestScenarioTrailingStop:
    def test_dipr_stopped_out(self, result_a):
        t = _trade(result_a, "DIPR")
        assert t.exit_reason == "trailing_stop"
        assert t.ret < -0.10


class TestScenarioRegimeBlackout:
    def test_zblk_blocked(self, result_a):
        assert all(t.symbol != "ZBLK" for t in result_a.trades)
        blocked = [s for s in result_a.skipped if s.reason == "regime_filter"]
        assert [s.symbol for s in blocked] == ["ZBLK"]
        assert blocked[0].entry_date == date(2026, 7, 24)

    def test_zblk_enters_with_regime_disabled(self):
        config = Config(regime=RegimeConfig(enabled=False))
        result = _run("A", "tbill", config=config)
        assert any(t.symbol == "ZBLK" for t in result.trades)


class TestConfigB:
    def test_b_adds_guidance_blind_candidates(self, result_a, result_b):
        extra = {t.symbol for t in result_b.trades} - {t.symbol for t in result_a.trades}
        # FLUX (guidance below consensus), JUNO (qualitative), HALO (period gap)
        assert extra == {"FLUX", "JUNO", "HALO"}

    def test_b_still_excludes_hard_rejects(self, result_b):
        symbols = {t.symbol for t in result_b.trades}
        assert not {"CRWN", "DELT", "MEGA", "ZBLK"} & symbols


class TestIdleCashVariants:
    def test_tbill_accrues_on_idle_cash(self, result_a):
        # ~30-65% deployed; cash must have earned something vs a zero-idle run
        none_run = _run("A", "none")
        assert result_a.equity_curve[-1][1] > none_run.equity_curve[-1][1]

    def test_spy_parking_runs_and_reports_pnl(self):
        result = _run("A", "spy")
        assert result.idle_mode == "spy"
        assert {t.symbol for t in result.trades} == {
            "KAPT",
            "ACME",
            "TRIP",
            "BOLT",
            "GYRO",
            "DIPR",
            "EGGO",
        }


class TestSectorCap:
    def test_tightened_sector_cap_blocks_second_industrial(self):
        # ACME and GYRO are both Industrials at ~10% each; a 15% sector cap
        # admits the first and must block the second.
        config = Config(portfolio=PortfolioConfig(max_weight_per_sector=0.15))
        result = _run("A", "tbill", config=config)
        symbols = {t.symbol for t in result.trades}
        assert "ACME" in symbols
        assert "GYRO" not in symbols
        assert any(s.symbol == "GYRO" and s.reason == "sector_cap" for s in result.skipped)


class TestLiquidityCap:
    def test_cap_binds_with_large_capital(self):
        config = Config(portfolio=PortfolioConfig(capital_base=5_000_000))
        result = _run("A", "tbill", config=config)
        t = _trade(result, "EGGO")
        notional = t.qty * t.entry_fill
        # EGGO ADV20 notional ~= $8M; 1% cap ~= $80k, far below the $500k target
        assert notional < 150_000
        cap = 0.01 * result_a_adv20_eggo()
        assert notional == pytest.approx(cap, rel=0.25)


def result_a_adv20_eggo() -> float:
    provider = MockDataProvider()
    bars = provider.get_daily_bars("EGGO", date(2026, 5, 1), date(2026, 7, 20))
    window = [b for b in bars if b.bar_date < date(2026, 7, 21)][-20:]
    return sum(b.volume * b.close for b in window) / len(window)


class TestCircuitBreakerBacktestMode:
    """The drawdown halt is a live rail; enforced in a backtest the HWM leg is
    an absorbing state (no trading -> no recovery). Default: off in backtests,
    with the would-have-halted days still counted."""

    @staticmethod
    def _tripwire(enforce: bool) -> Config:
        # Thresholds near zero so any mark-to-market dip trips the halt.
        return Config(
            risk=RiskConfig(
                intraday_drawdown_halt_pct=1e-6,
                hwm_drawdown_halt_pct=1e-6,
                enforce_breaker_in_backtest=enforce,
            )
        )

    def test_default_backtest_ignores_halt_but_counts_days(self):
        result = _run("A", "tbill", config=self._tripwire(False))
        assert not any(s.reason == "circuit_breaker" for s in result.skipped)
        assert result.breaker_days > 0
        # measurement unchanged: the full fixture trade set is taken
        assert {t.symbol for t in result.trades} == {
            "KAPT",
            "ACME",
            "TRIP",
            "BOLT",
            "GYRO",
            "DIPR",
            "EGGO",
        }

    def test_enforced_halt_blocks_entries(self):
        result = _run("A", "tbill", config=self._tripwire(True))
        assert any(s.reason == "circuit_breaker" for s in result.skipped)
        assert len(result.trades) < 7


class TestGuidanceCoverageAndReport:
    def test_screen_rows_have_coverage_flags(self, result_a):
        assert len(result_a.screen_rows) >= 13
        covered = [r for r in result_a.screen_rows if r["guidance_covered"]]
        uncovered = [r for r in result_a.screen_rows if not r["guidance_covered"]]
        assert covered and uncovered  # both cases present in fixtures

    def test_report_renders_all_sections(self, result_a, result_b):
        provider = MockDataProvider()
        benchmark = spy_benchmark(provider, Config(), START, END)
        text = render_report([result_a, result_b], benchmark, Config(), on_fixtures=True)
        for needle in (
            "Config A",
            "Config B",
            "drift decay",
            "Guidance coverage",
            "SPY buy-and-hold benchmark",
            "SYNTHETIC fixture data",
            "per-trade table",
            "skipped/blocked",
        ):
            assert needle in text
        assert "ZBLK" in text  # blocked entry is visible, not silently dropped
