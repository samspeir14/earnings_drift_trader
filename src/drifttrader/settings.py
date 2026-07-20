"""Typed configuration: strategy config from YAML, secrets from environment."""

from __future__ import annotations

import os
from pathlib import Path

import yaml
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_CONFIG_PATH = Path("config/config.yaml")


class UniverseConfig(BaseModel):
    market_cap_min: float = 300_000_000
    market_cap_max: float = 10_000_000_000
    min_price: float = 5.0
    min_adv_notional: float = 2_000_000
    adv_window_days: int = 20
    exclude_adrs: bool = True
    exclude_recent_ipos: bool = True
    ipo_seasoning_days: int = 180
    exclude_pre_revenue_biotech: bool = True
    pre_revenue_max_revenue: float = 15_000_000  # biotech under this qtr revenue = pre-revenue


class ScreenConfig(BaseModel):
    eps_surprise_min_pct: float = 0.05
    eps_small_consensus_abs: float = 0.05
    eps_abs_surprise_min: float = 0.03
    revenue_surprise_min_pct: float = 0.015
    # Pre-agreed audit fallback (docs/data_audit_spec.md): when a data source
    # fails the revenue-consensus freeze audit, EPS-only gating applies —
    # revenue surprise is still computed and recorded as lower-confidence.
    require_revenue_beat: bool = True
    guidance_delta_min: float = 0.0
    raise_z_min_history: int = 4
    reaction_return_min: float = 0.03
    clv_min: float = 0.6
    volume_ratio_min: float = 2.0
    gap_fade_open_min: float = 0.03
    gap_fade_close_max: float = 0.01
    gap_fade_clv_max: float = 0.4


class NlpWeights(BaseModel):
    tone_delta: float = 0.35
    qa_features: float = 0.30
    numeric_specificity: float = 0.15
    filing_diff: float = 0.20


class NlpConfig(BaseModel):
    enabled: bool = True
    baseline_quarters_min: int = 4
    baseline_quarters_max: int = 8
    qa_weight: float = 3.0
    veto_quantile: float = 0.2
    finbert_model: str = "ProsusAI/finbert"
    weights: NlpWeights = Field(default_factory=NlpWeights)
    transcript_retry_minutes: list[int] = Field(default_factory=lambda: [0, 60, 120, 240])


class RankingWeights(BaseModel):
    sue_rank: float = 0.35
    guidance_delta_rank: float = 0.25
    raise_z_rank: float = 0.15
    price_confirm_strength: float = 0.10
    nlp_score: float = 0.15


class RankingConfig(BaseModel):
    weights: RankingWeights = Field(default_factory=RankingWeights)


class PortfolioConfig(BaseModel):
    capital_base: float = 10_000
    max_positions: int = 10
    max_weight_per_position: float = 0.12
    max_weight_per_sector: float = 0.30
    min_candidates_full_deploy: int = 3


class EntryConfig(BaseModel):
    max_chase_pct: float = 0.02


class ExitConfig(BaseModel):
    days_before_next_earnings: int = 2
    max_hold_calendar_days: int = 60
    trailing_stop_enabled: bool = True
    trailing_stop_pct: float = 0.15


class RegimeConfig(BaseModel):
    enabled: bool = True
    spy_ma_days: int = 200
    vix_max: float = 30.0


class RiskConfig(BaseModel):
    intraday_drawdown_halt_pct: float = 0.04
    hwm_drawdown_halt_pct: float = 0.08
    max_order_notional: float = 2_000
    max_moved_from_decision_pct: float = 0.02
    max_orders_per_symbol_per_day: int = 1
    # The drawdown halts are live-ops rails (halt + page + human restart).
    # Enforcing the HWM halt inside a backtest is an absorbing state — blocked
    # trading means equity can never recover to release it — which invalidates
    # measurement. Off by default in backtests; the engine still counts the
    # days the live rail would have blocked (BacktestResult.breaker_days).
    # Live execution (execution/safety.py) is unaffected by this flag.
    enforce_breaker_in_backtest: bool = False


class BacktestConfig(BaseModel):
    start_date: str = "2015-01-01"
    commission_bps: float = 5
    slippage_bps: float = 10
    max_adv_fraction: float = 0.01  # order notional <= 1% of 20-day ADV
    tbill_annual_rate: float = 0.045  # idle-cash yield; live mode fetches 13-week T-bill
    delist_after_missing_sessions: int = 3  # no bars for N sessions -> treat as delisted
    # Fraction of the last traded close realized when a holding delists.
    # 1.0 = exit at last close (base assumption, stated in the report);
    # the report's sensitivity section reruns at 0.5 and 0.0. The WRDS lane
    # replaces this assumption with CRSP delisting returns.
    delist_recovery_pct: float = 1.0


class OpsSchedule(BaseModel):
    calendar_sync: str = "07:00"
    reaction_scoring: str = "16:15"
    nlp_rescore: str = "20:00"
    order_submit_check: str = "09:20"
    exit_management: str = "16:20"
    weekly_universe_refresh: str = "sun 10:00"


class OpsConfig(BaseModel):
    timezone: str = "America/New_York"
    schedule: OpsSchedule = Field(default_factory=OpsSchedule)
    kill_file: str = "KILL"


class DatabaseConfig(BaseModel):
    url: str = "sqlite:///drifttrader.db"


class Config(BaseModel):
    universe: UniverseConfig = Field(default_factory=UniverseConfig)
    screen: ScreenConfig = Field(default_factory=ScreenConfig)
    nlp: NlpConfig = Field(default_factory=NlpConfig)
    ranking: RankingConfig = Field(default_factory=RankingConfig)
    portfolio: PortfolioConfig = Field(default_factory=PortfolioConfig)
    entry: EntryConfig = Field(default_factory=EntryConfig)
    exit: ExitConfig = Field(default_factory=ExitConfig)
    regime: RegimeConfig = Field(default_factory=RegimeConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    ops: OpsConfig = Field(default_factory=OpsConfig)
    database: DatabaseConfig = Field(default_factory=DatabaseConfig)


class Secrets(BaseSettings):
    """Secrets and environment flags. Loaded from .env / process env, never from YAML."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    alpaca_key_id: str = ""
    alpaca_secret_key: str = ""
    alpaca_paper: bool = True
    fmp_api_key: str = ""
    edgar_user_agent: str = "DriftTrader admin@example.com"
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""
    live_trading: bool = False
    database_url: str = ""


def load_config(path: Path | None = None) -> Config:
    """Load config.yaml, falling back to spec defaults for anything omitted."""
    if path is None:
        env_path = os.environ.get("DRIFTTRADER_CONFIG")
        path = Path(env_path) if env_path else DEFAULT_CONFIG_PATH
    if not path.exists():
        return Config()
    raw = yaml.safe_load(path.read_text()) or {}
    return Config.model_validate(raw)


def load_secrets() -> Secrets:
    return Secrets()
