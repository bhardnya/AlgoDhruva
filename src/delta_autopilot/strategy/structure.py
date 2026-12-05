"""Market structure engine: swing highs/lows, BOS, CHoCH, and liquidity levels."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd


@dataclass(frozen=True)
class SwingPoint:
    index: int
    timestamp: int
    price: float
    kind: str  # "high" | "low"


@dataclass(frozen=True)
class StructureBreak:
    index: int
    timestamp: int
    kind: str        # "BOS" | "CHoCH"
    direction: str   # "bullish" | "bearish"
    broken_level: float


@dataclass(frozen=True)
class LiquidityPool:
    kind: str        # "EQH" | "EQL"
    level: float
    first_ts: int
    second_ts: int


@dataclass
class MarketStructureState:
    swings: list[SwingPoint]
    breaks: list[StructureBreak]
    liquidity_pools: list[LiquidityPool]
    trend: str  # "bullish" | "bearish" | "neutral"
    last_swing_high: SwingPoint | None
    last_swing_low: SwingPoint | None
    recent_sweep_bullish: bool = False
    recent_sweep_bearish: bool = False


def detect_swings(df: pd.DataFrame, lookback: int = 3) -> list[SwingPoint]:
    """Detect confirmed fractal swing highs/lows with zero lookahead.

    A pivot at index `i` is only confirmed once `i + lookback` bars have closed.
    """
    n = len(df)
    if n < (2 * lookback + 1):
        return []

    highs = df["high"].to_numpy()
    lows = df["low"].to_numpy()
    timestamps = df["timestamp"].to_numpy()

    swings: list[SwingPoint] = []
    for i in range(lookback, n - lookback):
        window_h = highs[i - lookback : i + lookback + 1]
        window_l = lows[i - lookback : i + lookback + 1]
        if highs[i] == window_h.max() and (window_h == highs[i]).sum() == 1:
            swings.append(SwingPoint(index=i, timestamp=int(timestamps[i]), price=float(highs[i]), kind="high"))
        if lows[i] == window_l.min() and (window_l == lows[i]).sum() == 1:
            swings.append(SwingPoint(index=i, timestamp=int(timestamps[i]), price=float(lows[i]), kind="low"))

    swings.sort(key=lambda s: s.index)
    return swings


def analyze_market_structure(
    df: pd.DataFrame,
    lookback: int = 3,
    equal_tol_atr: float = 0.25,
) -> MarketStructureState:
    """Analyze closed bars for BOS, CHoCH, equal highs/lows, and liquidity sweeps."""
    if df.empty or len(df) < (2 * lookback + 2):
        return MarketStructureState(
            swings=[],
            breaks=[],
            liquidity_pools=[],
            trend="neutral",
            last_swing_high=None,
            last_swing_low=None,
        )

    swings = detect_swings(df, lookback=lookback)
    highs_sw = [s for s in swings if s.kind == "high"]
    lows_sw = [s for s in swings if s.kind == "low"]

    closes = df["close"].to_numpy()
    highs = df["high"].to_numpy()
    lows = df["low"].to_numpy()
    timestamps = df["timestamp"].to_numpy()

    trend = "neutral"
    breaks: list[StructureBreak] = []
    last_high: SwingPoint | None = None
    last_low: SwingPoint | None = None

    high_ptr = 0
    low_ptr = 0

    for i in range(len(df)):
        # Only unlock swings whose confirmation window (idx + lookback) has completed by bar i.
        while high_ptr < len(highs_sw) and highs_sw[high_ptr].index + lookback <= i:
            last_high = highs_sw[high_ptr]
            high_ptr += 1
        while low_ptr < len(lows_sw) and lows_sw[low_ptr].index + lookback <= i:
            last_low = lows_sw[low_ptr]
            low_ptr += 1

        close_i = float(closes[i])
        if last_high is not None and close_i > last_high.price:
            already_broken = any(
                b.broken_level == last_high.price and b.direction == "bullish" and b.timestamp >= last_high.timestamp
                for b in breaks
            )
            if not already_broken:
                kind = "CHoCH" if trend == "bearish" else "BOS"
                trend = "bullish"
                breaks.append(
                    StructureBreak(
                        index=i,
                        timestamp=int(timestamps[i]),
                        kind=kind,
                        direction="bullish",
                        broken_level=last_high.price,
                    )
                )

        if last_low is not None and close_i < last_low.price:
            already_broken = any(
                b.broken_level == last_low.price and b.direction == "bearish" and b.timestamp >= last_low.timestamp
                for b in breaks
            )
            if not already_broken:
                kind = "CHoCH" if trend == "bullish" else "BOS"
                trend = "bearish"
                breaks.append(
                    StructureBreak(
                        index=i,
                        timestamp=int(timestamps[i]),
                        kind=kind,
                        direction="bearish",
                        broken_level=last_low.price,
                    )
                )

    # Equal Highs / Equal Lows liquidity pools using latest ATR.
    atr_series = df["atr"] if "atr" in df.columns else (df["high"] - df["low"]).rolling(14).mean()
    latest_atr = float(atr_series.iloc[-1]) if pd.notna(atr_series.iloc[-1]) else float((df["high"] - df["low"]).mean())
    tol = max(1e-9, equal_tol_atr * latest_atr)

    pools: list[LiquidityPool] = []
    recent_highs = highs_sw[-6:]
    for idx_a in range(len(recent_highs)):
        for idx_b in range(idx_a + 1, len(recent_highs)):
            a, b = recent_highs[idx_a], recent_highs[idx_b]
            if abs(a.price - b.price) <= tol:
                pools.append(LiquidityPool("EQH", (a.price + b.price) / 2.0, a.timestamp, b.timestamp))

    recent_lows = lows_sw[-6:]
    for idx_a in range(len(recent_lows)):
        for idx_b in range(idx_a + 1, len(recent_lows)):
            a, b = recent_lows[idx_a], recent_lows[idx_b]
            if abs(a.price - b.price) <= tol:
                pools.append(LiquidityPool("EQL", (a.price + b.price) / 2.0, a.timestamp, b.timestamp))

    # Liquidity sweeps on the last 3 closed bars.
    sweep_bull = False
    sweep_bear = False
    recent_slice = range(max(0, len(df) - 3), len(df))
    if last_low is not None:
        for k in recent_slice:
            if lows[k] < last_low.price and closes[k] > last_low.price:
                sweep_bull = True
    if last_high is not None:
        for k in recent_slice:
            if highs[k] > last_high.price and closes[k] < last_high.price:
                sweep_bear = True

    return MarketStructureState(
        swings=swings,
        breaks=breaks,
        liquidity_pools=pools,
        trend=trend,
        last_swing_high=last_high,
        last_swing_low=last_low,
        recent_sweep_bullish=sweep_bull,
        recent_sweep_bearish=sweep_bear,
    )
