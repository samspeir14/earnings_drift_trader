from pathlib import Path

import pytest

from drifttrader.settings import Config, load_config

CONFIG_PATH = Path(__file__).parent.parent / "config" / "config.yaml"


@pytest.fixture
def config() -> Config:
    return load_config(CONFIG_PATH)


def test_yaml_loads_and_validates(config: Config):
    assert isinstance(config, Config)


def test_spec_defaults_survive_yaml_roundtrip(config: Config):
    assert config.screen.eps_surprise_min_pct == 0.05
    assert config.screen.eps_abs_surprise_min == 0.03
    assert config.screen.revenue_surprise_min_pct == 0.015
    assert config.screen.reaction_return_min == 0.03
    assert config.screen.clv_min == 0.6
    assert config.screen.volume_ratio_min == 2.0
    assert config.screen.gap_fade_clv_max == 0.4
    assert config.universe.market_cap_min == 300_000_000
    assert config.universe.market_cap_max == 10_000_000_000
    assert config.universe.min_price == 5.0
    assert config.universe.ipo_seasoning_days == 180
    assert config.portfolio.max_positions == 10
    assert config.portfolio.max_weight_per_position == 0.12
    assert config.portfolio.max_weight_per_sector == 0.30
    assert config.portfolio.capital_base == 10_000
    assert config.exit.days_before_next_earnings == 2
    assert config.exit.max_hold_calendar_days == 60
    assert config.exit.trailing_stop_pct == 0.15
    assert config.regime.spy_ma_days == 200
    assert config.regime.vix_max == 30.0
    assert config.entry.max_chase_pct == 0.02
    assert config.backtest.commission_bps == 5
    assert config.backtest.slippage_bps == 10


def test_ranking_weights_sum_to_one(config: Config):
    w = config.ranking.weights
    total = (
        w.sue_rank + w.guidance_delta_rank + w.raise_z_rank + w.price_confirm_strength + w.nlp_score
    )
    assert abs(total - 1.0) < 1e-9


def test_nlp_weights_sum_to_one(config: Config):
    w = config.nlp.weights
    assert abs(w.tone_delta + w.qa_features + w.numeric_specificity + w.filing_diff - 1.0) < 1e-9


def test_missing_file_falls_back_to_defaults(tmp_path: Path):
    cfg = load_config(tmp_path / "nope.yaml")
    assert cfg.screen.eps_surprise_min_pct == 0.05
