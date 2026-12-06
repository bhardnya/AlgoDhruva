"""Pydantic v2 configuration schema with strict validation and zero magic numbers."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator


class ExchangeConfig(BaseModel):
    environment: Literal["india_live", "india_testnet", "global_live", "global_testnet"] = "india_testnet"
    rest_base_url: str | None = None
    ws_public_url: str | None = None
    ws_private_url: str | None = None
    request_timeout_s: float = Field(15.0, gt=0)
    max_retries: int = Field(4, ge=0, le=10)
    rate_limit_capacity: int = Field(20_000, gt=0)
    rate_limit_window_s: float = Field(300.0, gt=0)
    ws_heartbeat_timeout_s: float = Field(35.0, gt=5)
    rest_fallback_interval_s: float = Field(10.0, gt=1)


class TradingConfig(BaseModel):
    mode: Literal["backtest", "paper", "live"] = "paper"
    live_trading_enabled: bool = False
    confirmation_phrase_required: str = "I UNDERSTAND LIVE TRADING RISK"
    symbols: list[str] = Field(
        default_factory=lambda: ["BTCUSD", "ETHUSD", "PAXGUSD", "SLVONUSD", "XRPUSD", "SOLUSD", "BNBUSD"]
    )
    primary_timeframe: str = "4h"
    htf_timeframe: str = "1d"
    ltf_timeframe: str = "1h"
    confirm_timeframe: str = "15m"
    initial_equity_usd: float = Field(10.0, gt=0)
    scan_interval_seconds: int = Field(60, ge=5)


class ZoneWeightsConfig(BaseModel):
    impulse_strength: float = Field(20.0, ge=0)
    base_time: float = Field(15.0, ge=0)
    freshness: float = Field(20.0, ge=0)
    fvg_imbalance: float = Field(15.0, ge=0)
    volume_spike: float = Field(10.0, ge=0)
    htf_confluence: float = Field(10.0, ge=0)
    room_to_run: float = Field(10.0, ge=0)

    @property
    def total(self) -> float:
        return (
            self.impulse_strength
            + self.base_time
            + self.freshness
            + self.fvg_imbalance
            + self.volume_spike
            + self.htf_confluence
            + self.room_to_run
        )

    @model_validator(mode="after")
    def _validate_nonzero_sum(self) -> ZoneWeightsConfig:
        if self.total <= 0:
            raise ValueError("Zone quality weights must sum to > 0")
        return self


class ZoneConfig(BaseModel):
    base_min_candles: int = Field(1, ge=1, le=10)
    base_max_candles: int = Field(4, ge=1, le=12)
    base_max_body_ratio: float = Field(0.50, gt=0, le=1.0)
    base_max_range_atr: float = Field(0.80, gt=0, le=3.0)
    impulse_min_body_atr: float = Field(1.50, gt=0.5, le=10.0)
    impulse_min_candles: int = Field(1, ge=1, le=5)
    impulse_max_candles: int = Field(3, ge=1, le=6)
    avg_body_lookback: int = Field(20, ge=5, le=200)
    volume_ma_period: int = Field(20, ge=5, le=200)
    volume_spike_mult: float = Field(1.5, ge=1.0)
    boundary_mode: Literal["wick_distal_body_proximal", "wick_both", "body_both"] = "wick_distal_body_proximal"
    max_touches: int = Field(2, ge=1, le=10)
    min_score_threshold: float = Field(65.0, ge=0, le=100)
    stale_max_bars: int = Field(40, ge=5, le=500)
    htf_confluence_atr_mult: float = Field(1.0, ge=0.0, le=5.0)
    weights: ZoneWeightsConfig = Field(default_factory=ZoneWeightsConfig)

    @model_validator(mode="after")
    def _validate_base_bounds(self) -> ZoneConfig:
        if self.base_min_candles > self.base_max_candles:
            raise ValueError("base_min_candles cannot exceed base_max_candles")
        return self


class BlackoutWindow(BaseModel):
    name: str
    start_utc: str  # ISO8601 UTC timestamp
    end_utc: str    # ISO8601 UTC timestamp


class StrategyFilterConfig(BaseModel):
    ema_fast_period: int = Field(50, ge=5, le=500)
    ema_slow_period: int = Field(200, ge=10, le=1000)
    htf_ema_period: int = Field(50, ge=5, le=500)
    use_htf_1d_bias: bool = True
    allow_counter_trend: bool = False
    atr_period: int = Field(14, ge=2, le=100)
    atr_percentile_lookback: int = Field(100, ge=20, le=1000)
    atr_min_percentile: float = Field(10.0, ge=0, le=50)
    atr_max_percentile: float = Field(95.0, ge=50, le=100)
    funding_long_max: float = Field(0.001, gt=0)
    funding_short_min: float = Field(-0.001, lt=0)
    use_oi_filter: bool = True
    swing_lookback: int = Field(3, ge=1, le=20)
    require_structure_bos: bool = False
    avoid_equal_highs_lows: bool = True
    equal_level_tolerance_atr: float = Field(0.25, gt=0, le=2.0)
    allow_liquidity_sweep_entry: bool = True
    session_filter_enabled: bool = False
    allowed_utc_hours: list[int] = Field(default_factory=lambda: list(range(24)))
    blackout_windows: list[BlackoutWindow] = Field(default_factory=list)


class EntryExitConfig(BaseModel):
    entry_mode: Literal["limit_proximal", "confirmation"] = "limit_proximal"
    max_chase_distance_pct: float = Field(1.5, gt=0, le=20.0)
    order_expiry_candles: int = Field(6, ge=1, le=50)
    sl_atr_buffer: float = Field(0.20, ge=0.0, le=2.0)
    max_sl_pct: float = Field(5.0, gt=0.1, le=25.0)
    tp1_r: float = Field(1.0, gt=0.2, le=10.0)
    tp1_close_pct: float = Field(0.40, gt=0.0, le=1.0)
    move_sl_to_be_at_tp1: bool = True
    be_fee_buffer_mult: float = Field(2.0, ge=0.0, le=10.0)
    tp2_r: float = Field(2.5, gt=0.5, le=20.0)
    tp2_close_pct: float = Field(0.40, ge=0.0, le=1.0)
    use_opposing_zone_tp2: bool = True
    runner_trail_mode: Literal["chandelier", "ema", "swing"] = "chandelier"
    runner_chandelier_atr_mult: float = Field(2.0, gt=0.5, le=10.0)
    runner_ema_period: int = Field(21, ge=5, le=100)
    min_rr: float = Field(2.0, ge=0.5, le=10.0)
    small_size_1_target: Literal["tp1", "tp2"] = "tp2"
    small_size_2_split: Literal["tp1_and_runner", "tp1_and_tp2"] = "tp1_and_runner"
    post_only_limit_entry: bool = False

    @model_validator(mode="after")
    def _validate_tp_splits(self) -> EntryExitConfig:
        if self.tp1_close_pct + self.tp2_close_pct > 1.0 + 1e-9:
            raise ValueError("tp1_close_pct + tp2_close_pct cannot exceed 1.0")
        return self


class RiskConfig(BaseModel):
    sizing_mode: Literal["risk_pct", "fixed_lots", "fixed_usd"] = "fixed_usd"
    fixed_trade_usd: float = Field(1.0, gt=0, le=100_000.0)
    fixed_lots_default: int = Field(1, ge=1)
    fixed_lots_per_symbol: dict[str, int] = Field(default_factory=lambda: {"BTCUSD": 1})
    risk_per_trade_pct: float = Field(1.0, gt=0, le=100.0)
    max_risk_per_trade_pct: float = Field(35.0, gt=0, le=100.0)
    equity_basis: Literal["total_equity", "available_margin"] = "total_equity"
    target_leverage: float = Field(50.0, ge=1.0, le=200.0)
    max_leverage: float = Field(100.0, ge=1.0, le=200.0)
    margin_mode: Literal["isolated", "cross"] = "isolated"
    enforce_sl_before_liquidation: bool = True
    liquidation_safety_buffer_pct: float = Field(0.15, ge=0.0, le=0.9)
    max_concurrent_positions: int = Field(3, ge=1, le=20)
    max_margin_per_asset_pct: float = Field(60.0, gt=0, le=100.0)
    max_total_margin_pct: float = Field(90.0, gt=0, le=100.0)
    daily_loss_limit_pct: float = Field(20.0, gt=0, le=100.0)
    weekly_drawdown_limit_pct: float = Field(35.0, gt=0, le=100.0)
    max_drawdown_circuit_breaker_pct: float = Field(50.0, gt=0, le=100.0)
    max_consecutive_losses: int = Field(4, ge=1, le=50)
    consecutive_loss_pause_hours: int = Field(24, ge=1, le=168)
    correlation_groups: list[list[str]] = Field(default_factory=lambda: [["BTCUSD", "ETHUSD"]])
    max_correlated_positions: int = Field(1, ge=1, le=10)
    max_spread_pct: float = Field(0.25, gt=0, le=5.0)
    max_slippage_pct: float = Field(0.30, gt=0, le=5.0)
    kill_switch_flatten_positions: bool = True

    @model_validator(mode="after")
    def _validate_leverage(self) -> RiskConfig:
        if self.target_leverage > self.max_leverage:
            raise ValueError("target_leverage cannot exceed max_leverage")
        return self


class BacktestConfig(BaseModel):
    start_date: str = "2024-01-01"
    end_date: str = "2026-12-01"
    initial_equity_usd: float = Field(10_000.0, gt=0)
    maker_fee_rate: float = Field(0.0002, ge=0, le=0.01)
    taker_fee_rate: float = Field(0.0005, ge=0, le=0.01)
    slippage_bps: float = Field(3.0, ge=0, le=200.0)
    funding_rate_8h: float = Field(0.0001, ge=-0.01, le=0.01)
    partial_fill_ratio: float = Field(1.0, gt=0, le=1.0)
    monte_carlo_runs: int = Field(500, ge=50, le=10000)
    report_dir: str = "reports"


class StorageConfig(BaseModel):
    database_url: str = "sqlite:///delta_autopilot.db"
    candle_cache_dir: str = "data_cache"


class ApiConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = Field(8000, ge=1, le=65535)


class TelegramConfig(BaseModel):
    enabled: bool = False
    daily_summary_utc_hour: int = Field(0, ge=0, le=23)
    alert_on_new_zone: bool = True


class WhatsAppConfig(BaseModel):
    enabled: bool = False
    provider: Literal["waha", "meta", "twilio"] = "waha"
    member_numbers: list[str] = Field(default_factory=list)
    max_members: int = Field(3, ge=1, le=10)
    alert_symbols: list[str] = Field(default_factory=lambda: ["BTCUSD", "ETHUSD", "PAXGUSD"])
    alert_on_setup_detected: bool = True
    alert_on_approaching: bool = True
    alert_on_retest_confirmed: bool = True


class LoggingConfig(BaseModel):
    level: str = "INFO"
    log_dir: str = "logs"
    max_bytes: int = Field(10_485_760, ge=1024)
    backup_count: int = Field(5, ge=1, le=50)


class AppConfig(BaseModel):
    exchange: ExchangeConfig = Field(default_factory=ExchangeConfig)
    trading: TradingConfig = Field(default_factory=TradingConfig)
    zones: ZoneConfig = Field(default_factory=ZoneConfig)
    filters: StrategyFilterConfig = Field(default_factory=StrategyFilterConfig)
    entry_exit: EntryExitConfig = Field(default_factory=EntryExitConfig)
    risk: RiskConfig = Field(default_factory=RiskConfig)
    backtest: BacktestConfig = Field(default_factory=BacktestConfig)
    storage: StorageConfig = Field(default_factory=StorageConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    telegram: TelegramConfig = Field(default_factory=TelegramConfig)
    whatsapp: WhatsAppConfig = Field(default_factory=WhatsAppConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)


def load_config(path: str | Path = "config/config.yaml") -> AppConfig:
    """Load and validate AppConfig from a YAML file (with optional env DB override)."""
    cfg_path = Path(path)
    if not cfg_path.exists():
        raise FileNotFoundError(f"Config file not found: {cfg_path}")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    cfg = AppConfig.model_validate(raw)
    db_override = os.getenv("DATABASE_URL", "").strip()
    if db_override:
        cfg.storage.database_url = db_override
    return cfg
