"""15-minute Quick Scalping engine (fast S&D + EMA 9/21 + rejection candle + 1:2 RR)."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from delta_autopilot.config.schema import AppConfig
from delta_autopilot.strategy.indicators import atr, ema, rsi
from delta_autopilot.strategy.setup_board import ASSET_LABELS
from delta_autopilot.strategy.zones import detect_zones


@dataclass(frozen=True)
class ScalpSetup15m:
    symbol: str
    asset_name: str
    live_price: float
    ema9: float
    ema21: float
    rsi14: float
    atr14: float
    signal: str        # SCALP_LONG | SCALP_SHORT | WAIT
    trigger: str       # e.g. 15m_demand_retest | 15m_bullish_engulfing | ema9_21_pullback
    entry_price: float
    stop_loss: float
    tp1_price: float
    tp2_price: float
    rr_ratio: float
    score: float


def scan_15m_scalps(
    candles_15m: dict[str, pd.DataFrame],
    cfg: AppConfig,
    live_prices: dict[str, float] | None = None,
) -> list[ScalpSetup15m]:
    """Scan closed 15m bars for quick scalp setups with tight SL and 1:2 RR."""
    live_map = live_prices or {}
    out: list[ScalpSetup15m] = []

    for sym in cfg.trading.symbols:
        label = ASSET_LABELS.get(sym, sym)
        df_raw = candles_15m.get(sym, pd.DataFrame())
        live_px = live_map.get(sym)

        if df_raw.empty or len(df_raw) < 35:
            px = float(live_px or 0.0)
            out.append(
                ScalpSetup15m(
                    symbol=sym, asset_name=label, live_price=round(px, 5),
                    ema9=px, ema21=px, rsi14=50.0, atr14=0.0,
                    signal="WAIT", trigger="insufficient_15m_bars",
                    entry_price=px, stop_loss=px, tp1_price=px, tp2_price=px,
                    rr_ratio=2.0, score=0.0,
                )
            )
            continue

        df = df_raw.sort_values("timestamp").reset_index(drop=True).copy()
        df["body"] = (df["close"] - df["open"]).abs()
        df["range"] = (df["high"] - df["low"]).clip(lower=1e-12)
        df["avg_body"] = df["body"].rolling(20, min_periods=5).mean()
        df["vol_ma"] = df["volume"].rolling(20, min_periods=5).mean()
        df["atr"] = atr(df, 14)
        df["ema9"] = ema(df["close"], 9)
        df["ema21"] = ema(df["close"], 21)
        df["rsi"] = rsi(df["close"], 14)

        zones_15m = detect_zones(df, sym, "15m", cfg.zones)
        active_zones = [z for z in zones_15m if z.state in {"fresh", "tested"}]

        last = df.iloc[-1]
        prev = df.iloc[-2]
        px = float(live_px) if live_px and live_px > 0 else float(last["close"])
        e9 = float(last["ema9"])
        e21 = float(last["ema21"])
        r14 = float(last["rsi"])
        atr_val = float(last["atr"]) if pd.notna(last["atr"]) and float(last["atr"]) > 0 else float(last["range"])

        o1, c1 = float(prev["open"]), float(prev["close"])
        o2, h2, l2, c2 = float(last["open"]), float(last["high"]), float(last["low"]), float(last["close"])
        body2 = abs(c2 - o2)
        lower_wick = min(o2, c2) - l2
        upper_wick = h2 - max(o2, c2)

        signal = "WAIT"
        trigger = "no_15m_trigger"
        score = 50.0

        # Check active 15m Demand / Supply zone retest first
        near_demand = next(
            (z for z in reversed(active_zones) if z.direction == "demand" and z.distal <= px <= z.proximal + 0.35 * atr_val),
            None,
        )
        near_supply = next(
            (z for z in reversed(active_zones) if z.direction == "supply" and z.proximal - 0.35 * atr_val <= px <= z.distal),
            None,
        )

        bull_engulf = c1 < o1 and c2 > o2 and c2 >= o1 and o2 <= c1
        bear_engulf = c1 > o1 and c2 < o2 and c2 <= o1 and o2 >= c1
        bull_pin = lower_wick >= 1.6 * max(body2, 1e-9) and c2 >= o2
        bear_pin = upper_wick >= 1.6 * max(body2, 1e-9) and c2 <= o2

        if near_demand is not None and (e9 >= e21 or bull_engulf or bull_pin) and r14 < 72:
            signal = "SCALP_LONG"
            trigger = f"15m_{near_demand.pattern}_retest"
            score = min(99.0, near_demand.score + (6.0 if (bull_engulf or bull_pin) else 0.0))
            sl_px = near_demand.distal - 0.15 * atr_val
        elif near_supply is not None and (e9 <= e21 or bear_engulf or bear_pin) and r14 > 28:
            signal = "SCALP_SHORT"
            trigger = f"15m_{near_supply.pattern}_retest"
            score = min(99.0, near_supply.score + (6.0 if (bear_engulf or bear_pin) else 0.0))
            sl_px = near_supply.distal + 0.15 * atr_val
        elif e9 > e21 and (bull_engulf or bull_pin or (l2 <= e21 and c2 > e9)) and r14 < 70:
            signal = "SCALP_LONG"
            trigger = "15m_ema9_21_momentum_pullback"
            score = 72.0
            sl_px = min(l2, float(prev["low"])) - 0.2 * atr_val
        elif e9 < e21 and (bear_engulf or bear_pin or (h2 >= e21 and c2 < e9)) and r14 > 30:
            signal = "SCALP_SHORT"
            trigger = "15m_ema9_21_momentum_pullback"
            score = 72.0
            sl_px = max(h2, float(prev["high"])) + 0.2 * atr_val
        else:
            # Provide clean default 15m levels aligned with short-term EMA bias for instant manual scalp ticket
            bias_long = e9 >= e21
            sl_dist = max(0.8 * atr_val, px * 0.0025)
            sl_px = (px - sl_dist) if bias_long else (px + sl_dist)

        risk_dist = max(abs(px - sl_px), max(0.5 * atr_val, px * 0.0015))
        if signal == "SCALP_SHORT" or (signal == "WAIT" and e9 < e21):
            sl_px = px + risk_dist
            tp1_px = px - risk_dist
            tp2_px = px - 2.0 * risk_dist
        else:
            sl_px = px - risk_dist
            tp1_px = px + risk_dist
            tp2_px = px + 2.0 * risk_dist

        out.append(
            ScalpSetup15m(
                symbol=sym,
                asset_name=label,
                live_price=round(px, 5),
                ema9=round(e9, 5),
                ema21=round(e21, 5),
                rsi14=round(r14, 1),
                atr14=round(atr_val, 5),
                signal=signal,
                trigger=trigger,
                entry_price=round(px, 5),
                stop_loss=round(sl_px, 5),
                tp1_price=round(tp1_px, 5),
                tp2_price=round(tp2_px, 5),
                rr_ratio=2.0,
                score=round(score, 1),
            )
        )

    prio = {"SCALP_LONG": 0, "SCALP_SHORT": 0, "WAIT": 1}
    out.sort(key=lambda s: (prio.get(s.signal, 2), -s.score))
    return out
