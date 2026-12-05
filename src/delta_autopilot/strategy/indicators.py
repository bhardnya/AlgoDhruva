"""Technical indicators for 4H Supply & Demand, trend, volatility, and momentum."""

from __future__ import annotations

import numpy as np
import pandas as pd

from delta_autopilot.config.schema import StrategyFilterConfig, ZoneConfig


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False, min_periods=period).mean()


def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    high = df["high"]
    low = df["low"]
    prev_close = df["close"].shift(1)
    tr = pd.concat(
        [
            (high - low).abs(),
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    gain = delta.clip(lower=0.0)
    loss = (-delta).clip(lower=0.0)
    avg_gain = gain.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    avg_loss = loss.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    out = 100.0 - (100.0 / (1.0 + rs))
    return out.fillna(50.0)


def rolling_percentile_rank(series: pd.Series, window: int) -> pd.Series:
    """Compute rolling percentile rank (0..100) of the latest value inside `window`."""
    def _pct(arr: np.ndarray) -> float:
        if len(arr) < 2 or np.isnan(arr[-1]):
            return np.nan
        valid = arr[~np.isnan(arr)]
        if len(valid) < 2:
            return np.nan
        return float((valid <= arr[-1]).sum() / len(valid) * 100.0)

    return series.rolling(window=window, min_periods=min(20, window)).apply(_pct, raw=True)


def compute_indicators(
    df: pd.DataFrame,
    filter_cfg: StrategyFilterConfig,
    zone_cfg: ZoneConfig,
) -> pd.DataFrame:
    """Return a copy of `df` enriched with all required technical indicator columns."""
    if df.empty:
        return df.copy()

    out = df.copy()
    out["body"] = (out["close"] - out["open"]).abs()
    out["range"] = (out["high"] - out["low"]).clip(lower=1e-12)
    out["body_ratio_bar"] = out["body"] / out["range"]
    out["avg_body"] = out["body"].rolling(
        window=zone_cfg.avg_body_lookback,
        min_periods=min(5, zone_cfg.avg_body_lookback),
    ).mean()
    out["vol_ma"] = out["volume"].rolling(
        window=zone_cfg.volume_ma_period,
        min_periods=min(5, zone_cfg.volume_ma_period),
    ).mean()

    out["atr"] = atr(out, period=filter_cfg.atr_period)
    out["atr_pct_rank"] = rolling_percentile_rank(
        out["atr"] / out["close"].replace(0.0, np.nan),
        window=filter_cfg.atr_percentile_lookback,
    )
    out["ema_fast"] = ema(out["close"], filter_cfg.ema_fast_period)
    out["ema_slow"] = ema(out["close"], filter_cfg.ema_slow_period)
    out["ema_fast_slope"] = out["ema_fast"].diff(3)
    out["ema_slow_slope"] = out["ema_slow"].diff(3)
    out["rsi"] = rsi(out["close"], period=14)
    return out


def compute_htf_bias(df_1d: pd.DataFrame, ema_period: int = 50) -> str:
    """Determine higher-timeframe 1D directional bias ('bullish' | 'bearish' | 'neutral')."""
    if df_1d.empty or len(df_1d) < ema_period:
        return "neutral"
    htf_ema = ema(df_1d["close"], ema_period)
    last_close = float(df_1d["close"].iloc[-1])
    last_ema = float(htf_ema.iloc[-1])
    prev_ema = float(htf_ema.iloc[-2])
    if np.isnan(last_ema):
        return "neutral"
    if last_close > last_ema and last_ema >= prev_ema:
        return "bullish"
    if last_close < last_ema and last_ema <= prev_ema:
        return "bearish"
    return "neutral"
