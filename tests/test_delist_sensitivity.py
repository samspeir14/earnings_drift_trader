"""Delisting exit-price sensitivity: the assumption is stated and quantified."""

from datetime import date

import pytest

from drifttrader.adapters.mock import MockDataProvider
from drifttrader.backtest.engine import BacktestEngine
from drifttrader.backtest.reports import delist_sensitivity_report
from drifttrader.settings import BacktestConfig, Config

START, END = date(2026, 7, 6), date(2026, 10, 15)


def _run(recovery: float):
    config = Config(backtest=BacktestConfig(delist_recovery_pct=recovery))
    return BacktestEngine(
        MockDataProvider(), config, START, END, variant="A", idle_mode="tbill"
    ).run()


def _kapt(result):
    return next(t for t in result.trades if t.symbol == "KAPT")


class TestRecoveryFactor:
    def test_zero_recovery_is_total_loss(self):
        t = _kapt(_run(0.0))
        assert t.exit_reason == "delisted"
        assert t.exit_fill == 0.0
        assert t.ret == pytest.approx(-1.0)

    def test_half_recovery_halves_proceeds(self):
        full = _kapt(_run(1.0))
        half = _kapt(_run(0.5))
        assert half.exit_fill == pytest.approx(full.exit_fill / 2)

    def test_recovery_only_touches_delisted_trades(self):
        full = _run(1.0)
        zero = _run(0.0)
        for symbol in ("ACME", "BOLT", "GYRO", "TRIP", "DIPR", "EGGO"):
            a = next(t for t in full.trades if t.symbol == symbol)
            b = next(t for t in zero.trades if t.symbol == symbol)
            assert a.exit_fill == pytest.approx(b.exit_fill)


@pytest.fixture(scope="module")
def report():
    return delist_sensitivity_report(
        MockDataProvider(), Config(), START, END, variant="A", idle_mode="tbill"
    )


class TestSensitivityReport:
    def test_assumption_stated_explicitly(self, report):
        assert "ASSUMPTION" in report
        assert "last traded close" in report
        assert "CRSP delisting returns" in report

    def test_three_scenarios_rendered(self, report):
        for label in ("last close (base)", "50% haircut", "zero recovery"):
            assert label in report

    def test_kapt_quantified_in_every_scenario(self, report):
        # KAPT appears once per scenario with return and P&L numbers
        assert report.count("KAPT") == 3
        assert "P&L" in report

    def test_base_row_deltas_are_zero(self, report):
        base_line = next(
            line for line in report.splitlines() if line.strip().startswith("last close (base)")
        )
        assert "+0.00" in base_line

    def test_metrics_move_monotonically_with_recovery(self):
        curves = {rec: _run(rec).equity_curve[-1][1] for rec in (1.0, 0.5, 0.0)}
        assert curves[1.0] > curves[0.5] > curves[0.0]
