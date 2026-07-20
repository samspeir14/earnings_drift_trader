"""Unit tests for backtest arithmetic: costs, metrics, ranking."""

from datetime import date

import pytest

from drifttrader.backtest.costs import chase_ok, fill_price, liquidity_capped_notional
from drifttrader.backtest.metrics import (
    cagr,
    cap_bucket,
    drift_decay,
    hit_rate,
    max_drawdown,
    sharpe,
    total_return,
)
from drifttrader.portfolio.ranker import RankInput, rank_candidates


class TestCosts:
    def test_buy_pays_up_sell_receives_less(self):
        assert fill_price(100.0, "buy", 5, 10) == pytest.approx(100.15)
        assert fill_price(100.0, "sell", 5, 10) == pytest.approx(99.85)

    def test_chase_band(self):
        assert chase_ok(101.9, 100.0, 0.02)
        assert not chase_ok(102.1, 100.0, 0.02)
        assert not chase_ok(100.0, 0.0, 0.02)

    def test_liquidity_cap_scales(self):
        # $2M ADV, 1% cap -> $20k max; target $50k scaled down
        assert liquidity_capped_notional(50_000, 2_000_000, 0.01) == 20_000
        assert liquidity_capped_notional(10_000, 2_000_000, 0.01) == 10_000


class TestMetrics:
    def _curve(self, values):
        d0 = date(2026, 1, 2)
        return [(date.fromordinal(d0.toordinal() + i), v) for i, v in enumerate(values)]

    def test_total_return_and_cagr(self):
        curve = self._curve([100, 110])
        assert total_return(curve) == pytest.approx(0.10)
        assert cagr(curve) == pytest.approx((1.10) ** 365.25 - 1, rel=1e-6)

    def test_max_drawdown(self):
        curve = self._curve([100, 120, 90, 95, 130])
        assert max_drawdown(curve) == pytest.approx(90 / 120 - 1)

    def test_sharpe_positive_for_steady_gains(self):
        curve = self._curve([100 * (1.001**i) for i in range(50)])
        assert sharpe(curve, rf_annual=0.0) > 5

    def test_hit_rate(self):
        assert hit_rate([0.1, -0.05, 0.2, 0.0]) == pytest.approx(0.5)
        assert hit_rate([]) is None

    def test_drift_decay_averages_and_dropout(self):
        paths = [[100, 101, 102, 103], [100, 99]]  # second trade exits after day 1
        curve = drift_decay(paths, max_days=5)
        assert curve[0] == pytest.approx((0.01 - 0.01) / 2)
        assert curve[1] == pytest.approx(0.02)  # only the surviving trade
        assert len(curve) == 3

    def test_cap_bucket(self):
        assert cap_bucket(6.2e8) == "300M-1B"
        assert cap_bucket(2.1e9) == "1B-3B"
        assert cap_bucket(4.8e9) == "3B-10B"
        assert cap_bucket(5e10) == ">10B"
        assert cap_bucket(None) == "unknown"


def _cand(symbol, sue, guide, rz, ret, clv, vol, sector="Tech"):
    return RankInput(
        symbol=symbol,
        sector=sector,
        sue=sue,
        eps_surprise_pct=None,
        guidance_delta=guide,
        raise_z=rz,
        reaction_return=ret,
        clv=clv,
        volume_ratio=vol,
    )


WEIGHTS = {
    "sue_rank": 0.35,
    "guidance_delta_rank": 0.25,
    "raise_z_rank": 0.15,
    "price_confirm_strength": 0.10,
    "nlp_score": 0.15,
}


class TestRanker:
    def test_dominant_candidate_ranks_first(self):
        strong = _cand("AAA", sue=4.0, guide=0.05, rz=3.0, ret=0.08, clv=0.9, vol=3.0)
        weak = _cand("BBB", sue=1.0, guide=0.01, rz=0.0, ret=0.03, clv=0.6, vol=2.0)
        ranked = rank_candidates([strong, weak], WEIGHTS)
        assert [r.symbol for r in ranked] == ["AAA", "BBB"]
        assert ranked[0].composite > ranked[1].composite

    def test_no_guidance_mode_drops_guidance_components(self):
        a = _cand("AAA", sue=1.0, guide=0.50, rz=9.0, ret=0.03, clv=0.6, vol=2.0)
        b = _cand("BBB", sue=4.0, guide=None, rz=None, ret=0.08, clv=0.9, vol=3.0)
        ranked = rank_candidates([a, b], WEIGHTS, include_guidance=False)
        # Without guidance, BBB's superior surprise+price must win despite AAA's guidance
        assert ranked[0].symbol == "BBB"
        assert "guidance_delta_rank" not in ranked[0].components

    def test_single_candidate_gets_midpoint_ranks(self):
        ranked = rank_candidates(
            [_cand("AAA", sue=2.0, guide=0.02, rz=1.0, ret=0.05, clv=0.8, vol=2.5)], WEIGHTS
        )
        assert ranked[0].composite == pytest.approx(0.5)

    def test_sue_fallback_to_eps_surprise(self):
        a = RankInput(
            symbol="AAA",
            sector=None,
            sue=None,
            eps_surprise_pct=0.30,
            guidance_delta=0.01,
            raise_z=0.0,
            reaction_return=0.05,
            clv=0.7,
            volume_ratio=2.0,
        )
        b = RankInput(
            symbol="BBB",
            sector=None,
            sue=None,
            eps_surprise_pct=0.05,
            guidance_delta=0.01,
            raise_z=0.0,
            reaction_return=0.05,
            clv=0.7,
            volume_ratio=2.0,
        )
        ranked = rank_candidates([a, b], WEIGHTS)
        assert ranked[0].symbol == "AAA"
