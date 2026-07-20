"""Unit tests for each screen formula in isolation."""

from datetime import date

import pytest

from drifttrader.adapters.base import Bar
from drifttrader.data.models import EstimateSnapshot, Metric
from drifttrader.screen.guidance_parser import ParsedGuidance
from drifttrader.screen.quant_screen import (
    PeriodMismatchError,
    clv,
    eps_surprise,
    guidance_delta,
    price_confirmation,
    raise_pct,
    raise_z,
    revenue_surprise_pct,
    sue,
)


def _bar(open_=105.0, high=110.0, low=98.0, close=108.0, volume=1_000_000):
    return Bar(
        bar_date=date(2026, 7, 15), open=open_, high=high, low=low, close=close, volume=volume
    )


class TestEpsSurprise:
    def test_normal_beat(self):
        check = eps_surprise(1.32, 1.15, 0.05, 0.05, 0.03)
        assert check.passed and not check.used_abs_fallback
        assert check.surprise_pct == pytest.approx(0.1478, abs=1e-3)

    def test_normal_miss(self):
        assert not eps_surprise(-0.12, -0.05, 0.05, 0.05, 0.03).passed

    def test_negative_consensus_beat_uses_abs_denominator(self):
        check = eps_surprise(-0.02, -0.10, 0.05, 0.05, 0.03)
        assert check.passed
        assert check.surprise_pct == pytest.approx(0.8)

    def test_near_zero_consensus_uses_absolute_fallback(self):
        check = eps_surprise(0.06, 0.02, 0.05, 0.05, 0.03)
        assert check.used_abs_fallback
        assert check.surprise_pct is None
        assert check.surprise_abs == pytest.approx(0.04)
        assert check.passed

    def test_near_zero_consensus_small_beat_fails(self):
        check = eps_surprise(0.04, 0.02, 0.05, 0.05, 0.03)
        assert check.used_abs_fallback and not check.passed

    def test_boundary_consensus_exactly_at_threshold_uses_pct(self):
        check = eps_surprise(0.06, 0.05, 0.05, 0.05, 0.03)  # |0.05| not < 0.05
        assert not check.used_abs_fallback
        assert check.passed  # +20%


class TestSueAndRevenue:
    def test_sue(self):
        assert sue(1.32, 1.15, 0.05) == pytest.approx(3.4)

    def test_sue_without_dispersion(self):
        assert sue(1.32, 1.15, None) is None
        assert sue(1.32, 1.15, 0.0) is None

    def test_revenue_beat(self):
        assert revenue_surprise_pct(512e6, 498e6) == pytest.approx(0.0281, abs=1e-3)

    def test_revenue_zero_consensus(self):
        assert revenue_surprise_pct(100e6, 0) is None


class TestGuidanceDelta:
    def _snap(self, period="2026FY", consensus=2.0e9):
        return EstimateSnapshot(
            company_id=1, fiscal_period=period, metric=Metric.REVENUE, consensus=consensus
        )

    def _guide(self, period="2026FY", mid=2.04e9):
        return ParsedGuidance(metric="REVENUE", period=period, low=mid, high=mid, midpoint=mid)

    def test_delta_positive(self):
        assert guidance_delta(self._guide(), self._snap()) == pytest.approx(0.02)

    def test_raise_vs_prior_but_below_consensus_is_negative(self):
        # Scenario (a): guide mid 1.45B beats prior guide 1.40B but consensus is 1.50B
        delta = guidance_delta(self._guide(mid=1.45e9), self._snap(consensus=1.50e9))
        assert delta == pytest.approx(-0.0333, abs=1e-3)

    def test_period_mismatch_is_impossible(self):
        with pytest.raises(PeriodMismatchError):
            guidance_delta(self._guide(period="2026FY"), self._snap(period="2026Q2"))


class TestRaiseZ:
    def test_insufficient_history_is_zero(self):
        assert raise_z(0.05, [0.01, 0.02, 0.01], min_history=4) == 0.0

    def test_serial_sandbagger_scores_near_zero(self):
        history = [0.021, 0.019, 0.020, 0.022, 0.018]
        assert abs(raise_z(0.020, history, min_history=4)) < 0.01

    def test_outsized_raise_scores_high(self):
        history = [0.005, 0.0149, 0.0079, 0.0140, 0.0081]
        assert raise_z(0.0329, history, min_history=4) > 3.0

    def test_zero_variance_history(self):
        assert raise_z(0.05, [0.02, 0.02, 0.02, 0.02], min_history=4) == 0.0

    def test_no_current_raise(self):
        assert raise_z(None, [0.01, 0.02, 0.01, 0.02], min_history=4) == 0.0

    def test_raise_pct(self):
        assert raise_pct(918e6, 900e6) == pytest.approx(0.02)
        assert raise_pct(918e6, None) is None


ARGS = dict(
    reaction_return_min=0.03,
    clv_min=0.6,
    volume_ratio_min=2.0,
    gap_fade_open_min=0.03,
    gap_fade_close_max=0.01,
    gap_fade_clv_max=0.4,
)


class TestPriceConfirmation:
    def test_clean_confirmation(self):
        confirm = price_confirmation(100.0, _bar(), adv20_shares=400_000, **ARGS)
        assert confirm.passed
        assert confirm.day_return == pytest.approx(0.08)
        assert confirm.clv == pytest.approx(10 / 12)
        assert confirm.volume_ratio == pytest.approx(2.5)

    def test_gap_and_fade_veto_weak_close(self):
        bar = _bar(open_=105.0, high=105.5, low=100.0, close=100.5, volume=1_000_000)
        confirm = price_confirmation(100.0, bar, 400_000, **ARGS)
        assert not confirm.passed and "gap-and-fade" in confirm.veto_reason

    def test_gap_and_fade_veto_low_clv_even_with_ok_close(self):
        # opened +5%, closed +3.5% (>= close threshold) but CLV 0.30 -> veto
        bar = _bar(open_=105.0, high=108.0, low=101.35, close=103.5, volume=1_000_000)
        assert clv(bar) < 0.4
        confirm = price_confirmation(100.0, bar, 400_000, **ARGS)
        assert not confirm.passed and "gap-and-fade" in confirm.veto_reason

    def test_return_below_threshold(self):
        bar = _bar(open_=100.5, high=103.0, low=99.5, close=102.0)
        confirm = price_confirmation(100.0, bar, 400_000, **ARGS)
        assert not confirm.passed and "reaction return" in confirm.veto_reason

    def test_low_volume_fails(self):
        confirm = price_confirmation(100.0, _bar(volume=500_000), 400_000, **ARGS)
        assert not confirm.passed and "volume" in confirm.veto_reason

    def test_weak_clv_fails(self):
        bar = _bar(open_=104.0, high=112.0, low=103.0, close=107.0)  # clv 0.44, no gap-fade
        confirm = price_confirmation(100.0, bar, 400_000, **ARGS)
        assert not confirm.passed and "CLV" in confirm.veto_reason

    def test_flat_bar_clv_guard(self):
        bar = _bar(open_=104.0, high=104.0, low=104.0, close=104.0)
        assert clv(bar) == 1.0
