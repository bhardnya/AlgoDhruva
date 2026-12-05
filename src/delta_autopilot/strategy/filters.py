"""Strategy trade filters: EMA trend, HTF bias, volatility, funding/OI, liquidity, blackout."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone

import pandas as pd

from delta_autopilot.config.schema import StrategyFilterConfig
from delta_autopilot.strategy.structure import MarketStructureState
from delta_autopilot.strategy.zones import SupplyDemandZone


@dataclass(frozen=True)
class FilterResult:
    passed: bool
    reasons: list[str]


def _in_blackout(now_ts: int, cfg: StrategyFilterConfig) -> str | None:
    if not cfg.blackout_windows:
        return None
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    for win in cfg.blackout_windows:
        start_dt = datetime.fromisoformat(win.start_utc.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(win.end_utc.replace("Z", "+00:00"))
        if start_dt <= now_dt <= end_dt:
            return win.name
    return None


def evaluate_trade_filters(
    df_4h: pd.DataFrame,
    zone: SupplyDemandZone,
    structure: MarketStructureState,
    htf_bias: str,
    cfg: StrategyFilterConfig,
    funding_rate: float = 0.0,
    now_ts: int | None = None,
) -> FilterResult:
    """Validate whether a zone setup satisfies trend, volatility, liquidity, and macro filters."""
    reasons: list[str] = []
    if df_4h.empty:
        return FilterResult(False, ["empty_4h_data"])

    last_row = df_4h.iloc[-1]
    close_px = float(last_row["close"])
    bar_ts = int(now_ts if now_ts is not None else last_row["timestamp"])

    # 1. Session & Blackout windows
    blackout = _in_blackout(bar_ts, cfg)
    if blackout:
        reasons.append(f"blackout_window:{blackout}")

    if cfg.session_filter_enabled:
        hour = datetime.fromtimestamp(bar_ts, tz=timezone.utc).hour
        if hour not in cfg.allowed_utc_hours:
            reasons.append(f"outside_allowed_session_hour:{hour}")

    # 2. Volatility regime (ATR percentile)
    atr_pct = last_row.get("atr_pct_rank")
    if pd.notna(atr_pct):
        if float(atr_pct) < cfg.atr_min_percentile:
            reasons.append(f"dead_volatility_atr_pct:{float(atr_pct):.1f}")
        elif float(atr_pct) > cfg.atr_max_percentile:
            reasons.append(f"panic_volatility_atr_pct:{float(atr_pct):.1f}")

    # 3. 4H EMA Trend Filter
    ema_fast = last_row.get("ema_fast")
    ema_slow = last_row.get("ema_slow")
    ema_fast_slope = last_row.get("ema_fast_slope")
    if not cfg.allow_counter_trend and pd.notna(ema_fast) and pd.notna(ema_slow):
        ef = float(ema_fast)
        es = float(ema_slow)
        slope_pos = pd.notna(ema_fast_slope) and float(ema_fast_slope) > 0
        slope_neg = pd.notna(ema_fast_slope) and float(ema_fast_slope) < 0
        if zone.direction == "demand":
            if not (close_px > es and (ef > es or slope_pos)):
                reasons.append("ema_trend_not_bullish")
        else:
            if not (close_px < es and (ef < es or slope_neg)):
                reasons.append("ema_trend_not_bearish")

    # 4. Higher-Timeframe 1D EMA Bias
    if cfg.use_htf_1d_bias and not cfg.allow_counter_trend:
        if zone.direction == "demand" and htf_bias == "bearish":
            reasons.append("htf_1d_bearish_conflict")
        elif zone.direction == "supply" and htf_bias == "bullish":
            reasons.append("htf_1d_bullish_conflict")

    # 5. Structure BOS requirement
    if cfg.require_structure_bos and not zone.caused_bos:
        reasons.append("missing_bos_confirmation")

    # 6. Funding rate overcrowding guard
    if zone.direction == "demand" and funding_rate > cfg.funding_long_max:
        reasons.append(f"excessive_positive_funding:{funding_rate:.5f}")
    elif zone.direction == "supply" and funding_rate < cfg.funding_short_min:
        reasons.append(f"excessive_negative_funding:{funding_rate:.5f}")

    # 7. Liquidity awareness: avoid entries right below EQH (long) or above EQL (short)
    # unless a liquidity sweep into the zone occurred.
    if cfg.avoid_equal_highs_lows:
        atr_val = float(last_row.get("atr") or 0.0)
        for pool in structure.liquidity_pools:
            if zone.direction == "demand" and pool.kind == "EQH":
                if 0 < (pool.level - zone.proximal) < 1.5 * atr_val and not (
                    cfg.allow_liquidity_sweep_entry and structure.recent_sweep_bullish
                ):
                    reasons.append("too_close_below_eqh")
                    break
            elif zone.direction == "supply" and pool.kind == "EQL":
                if 0 < (zone.proximal - pool.level) < 1.5 * atr_val and not (
                    cfg.allow_liquidity_sweep_entry and structure.recent_sweep_bearish
                ):
                    reasons.append("too_close_above_eql")
                    break

    # 8. Extra accuracy guard: RSI extreme exhaustion check
    rsi_val = float(last_row.get("rsi", 50.0))
    if zone.direction == "demand" and rsi_val > 78.0:
        reasons.append(f"rsi_overbought:{rsi_val:.1f}")
    elif zone.direction == "supply" and rsi_val < 22.0:
        reasons.append(f"rsi_oversold:{rsi_val:.1f}")

    return FilterResult(passed=(len(reasons) == 0), reasons=reasons)
