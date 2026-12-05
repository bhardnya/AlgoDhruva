"""Entry signal generation (Mode A limit at proximal & Mode B LTF confirmation) with 1:2+ RR."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import pandas as pd

from delta_autopilot.config.schema import EntryExitConfig, StrategyFilterConfig, ZoneConfig
from delta_autopilot.strategy.filters import evaluate_trade_filters
from delta_autopilot.strategy.indicators import compute_htf_bias, compute_indicators
from delta_autopilot.strategy.structure import analyze_market_structure
from delta_autopilot.strategy.zones import SupplyDemandZone, detect_zones


@dataclass(frozen=True)
class TradeSignal:
    """Actionable strategy output handed to RiskEngine for sizing & approval."""

    signal_id: str
    symbol: str
    direction: str          # "long" | "short"
    entry_mode: str         # "limit_proximal" | "confirmation"
    entry_price: float
    stop_loss: float
    tp1_price: float
    tp2_price: float
    risk_distance: float
    rr_ratio: float
    zone_id: str
    zone_pattern: str
    zone_score: float
    atr: float
    created_ts: int
    order_expiry_candles: int
    metadata: dict[str, object]


def _has_ltf_confirmation(df_ltf: pd.DataFrame, direction: str) -> tuple[bool, str]:
    """Check closed lower-timeframe candles for engulfing, pin bar, or MSS."""
    if df_ltf.empty or len(df_ltf) < 5:
        return False, "insufficient_ltf_bars"

    c1 = df_ltf.iloc[-2]
    c2 = df_ltf.iloc[-1]
    o1, h1, l1, cl1 = float(c1["open"]), float(c1["high"]), float(c1["low"]), float(c1["close"])
    o2, h2, l2, cl2 = float(c2["open"]), float(c2["high"]), float(c2["low"]), float(c2["close"])

    body2 = abs(cl2 - o2)
    rng2 = max(h2 - l2, 1e-12)
    upper_wick = h2 - max(o2, cl2)
    lower_wick = min(o2, cl2) - l2

    if direction == "long":
        # Bullish engulfing
        if cl1 < o1 and cl2 > o2 and cl2 >= o1 and o2 <= cl1:
            return True, "bullish_engulfing"
        # Bullish pin bar / hammer
        if lower_wick >= 2.0 * max(body2, 1e-9) and lower_wick / rng2 >= 0.55 and cl2 >= o2:
            return True, "bullish_pin_bar"
        # Bullish lower-timeframe MSS (close above recent 3-bar swing high)
        prev_high = float(df_ltf["high"].iloc[-5:-1].max())
        if cl2 > prev_high:
            return True, "ltf_bullish_mss"
    else:
        # Bearish engulfing
        if cl1 > o1 and cl2 < o2 and cl2 <= o1 and o2 >= cl1:
            return True, "bearish_engulfing"
        # Bearish pin bar / shooting star
        if upper_wick >= 2.0 * max(body2, 1e-9) and upper_wick / rng2 >= 0.55 and cl2 <= o2:
            return True, "bearish_pin_bar"
        # Bearish lower-timeframe MSS (close below recent 3-bar swing low)
        prev_low = float(df_ltf["low"].iloc[-5:-1].min())
        if cl2 < prev_low:
            return True, "ltf_bearish_mss"

    return False, "no_ltf_confirmation"


def _pick_targets(
    direction: str,
    entry: float,
    sl: float,
    active_zones: list[SupplyDemandZone],
    cfg: EntryExitConfig,
) -> tuple[float, float, float]:
    """Compute (tp1, tp2, rr_ratio) enforcing minimum RR (default 1:2)."""
    risk_dist = abs(entry - sl)
    if risk_dist <= 0:
        return entry, entry, 0.0

    if direction == "long":
        tp1 = entry + cfg.tp1_r * risk_dist
        tp2 = entry + cfg.tp2_r * risk_dist
        if cfg.use_opposing_zone_tp2:
            opp = [z.proximal for z in active_zones if z.direction == "supply" and z.proximal > entry]
            if opp:
                nearest_opp = min(opp)
                opp_r = (nearest_opp - entry) / risk_dist
                # Use opposing zone if it meets minimum 1:2 RR, otherwise check if room is blocked.
                if opp_r >= cfg.min_rr:
                    tp2 = min(tp2, nearest_opp) if opp_r >= cfg.tp2_r else nearest_opp
                else:
                    # Blocked before 2R by strong opposing supply -> lower RR reflects tight room.
                    tp2 = nearest_opp
        rr = (tp2 - entry) / risk_dist
        return tp1, tp2, rr

    tp1 = entry - cfg.tp1_r * risk_dist
    tp2 = entry - cfg.tp2_r * risk_dist
    if cfg.use_opposing_zone_tp2:
        opp = [z.proximal for z in active_zones if z.direction == "demand" and z.proximal < entry]
        if opp:
            nearest_opp = max(opp)
            opp_r = (entry - nearest_opp) / risk_dist
            if opp_r >= cfg.min_rr:
                tp2 = max(tp2, nearest_opp) if opp_r >= cfg.tp2_r else nearest_opp
            else:
                tp2 = nearest_opp
    rr = (entry - tp2) / risk_dist
    return tp1, tp2, rr


def generate_signals_for_symbol(
    symbol: str,
    df_4h_closed: pd.DataFrame,
    df_1d_closed: pd.DataFrame | None,
    df_ltf_closed: pd.DataFrame | None,
    zone_cfg: ZoneConfig,
    filter_cfg: StrategyFilterConfig,
    entry_cfg: EntryExitConfig,
    funding_rate: float = 0.0,
    precomputed_4h: bool = False,
    cached_htf: tuple[str, list[SupplyDemandZone]] | None = None,
) -> tuple[list[TradeSignal], list[SupplyDemandZone]]:
    """Run full 4H S&D pipeline on closed candles and emit validated TradeSignals."""
    if df_4h_closed.empty or len(df_4h_closed) < 30:
        return [], []

    df_4h = df_4h_closed if precomputed_4h else compute_indicators(df_4h_closed, filter_cfg, zone_cfg)
    structure = analyze_market_structure(
        df_4h,
        lookback=filter_cfg.swing_lookback,
        equal_tol_atr=filter_cfg.equal_level_tolerance_atr,
    )

    if cached_htf is not None:
        htf_bias, htf_zones = cached_htf
    else:
        htf_zones = []
        htf_bias = "neutral"
        if df_1d_closed is not None and not df_1d_closed.empty:
            df_1d_ind = compute_indicators(df_1d_closed, filter_cfg, zone_cfg)
            htf_bias = compute_htf_bias(df_1d_ind, filter_cfg.htf_ema_period)
            htf_zones = detect_zones(df_1d_ind, symbol, "1d", zone_cfg)

    zones = detect_zones(
        df_4h,
        symbol=symbol,
        timeframe="4h",
        cfg=zone_cfg,
        structure_breaks=structure.breaks,
        htf_zones=htf_zones,
    )

    last_close = float(df_4h["close"].iloc[-1])
    last_atr = float(df_4h["atr"].iloc[-1]) if pd.notna(df_4h["atr"].iloc[-1]) else 0.0
    last_ts = int(df_4h["timestamp"].iloc[-1])
    if last_atr <= 0:
        return [], zones

    active_zones = [
        z
        for z in zones
        if z.state in {"fresh", "tested"} and z.score >= zone_cfg.min_score_threshold
    ]
    # Highest quality zones evaluated first.
    active_zones.sort(key=lambda z: (z.score, z.created_ts), reverse=True)

    signals: list[TradeSignal] = []
    for z in active_zones:
        flt = evaluate_trade_filters(
            df_4h=df_4h,
            zone=z,
            structure=structure,
            htf_bias=htf_bias,
            cfg=filter_cfg,
            funding_rate=funding_rate,
            now_ts=last_ts,
        )
        if not flt.passed:
            continue

        direction = "long" if z.direction == "demand" else "short"

        if entry_cfg.entry_mode == "limit_proximal":
            # Skip if price already moved too far away OR already closed through distal.
            if direction == "long" and last_close < z.distal:
                continue
            if direction == "short" and last_close > z.distal:
                continue
            dist_pct = abs(last_close - z.proximal) / max(last_close, 1e-9) * 100.0
            if dist_pct > entry_cfg.max_chase_distance_pct:
                continue
            entry_px = z.proximal if (
                (direction == "long" and last_close >= z.proximal)
                or (direction == "short" and last_close <= z.proximal)
            ) else last_close
            confirm_reason = "limit_at_proximal"
        else:
            # Mode B: require price inside the zone + LTF confirmation candle.
            if not z.contains_price(last_close):
                continue
            if df_ltf_closed is None or df_ltf_closed.empty:
                continue
            ok, confirm_reason = _has_ltf_confirmation(df_ltf_closed, direction)
            if not ok:
                continue
            entry_px = float(df_ltf_closed["close"].iloc[-1])

        sl_buf = entry_cfg.sl_atr_buffer * last_atr
        sl_px = (z.distal - sl_buf) if direction == "long" else (z.distal + sl_buf)
        sl_pct = abs(entry_px - sl_px) / max(entry_px, 1e-9) * 100.0
        if sl_pct <= 0 or sl_pct > entry_cfg.max_sl_pct:
            continue

        tp1_px, tp2_px, rr = _pick_targets(direction, entry_px, sl_px, zones, entry_cfg)
        if rr < entry_cfg.min_rr:
            continue

        signals.append(
            TradeSignal(
                signal_id=f"sig_{symbol}_{last_ts}_{uuid.uuid4().hex[:8]}",
                symbol=symbol,
                direction=direction,
                entry_mode=entry_cfg.entry_mode,
                entry_price=round(entry_px, 8),
                stop_loss=round(sl_px, 8),
                tp1_price=round(tp1_px, 8),
                tp2_price=round(tp2_px, 8),
                risk_distance=abs(entry_px - sl_px),
                rr_ratio=round(rr, 2),
                zone_id=z.zone_id,
                zone_pattern=z.pattern,
                zone_score=z.score,
                atr=last_atr,
                created_ts=last_ts,
                order_expiry_candles=entry_cfg.order_expiry_candles,
                metadata={
                    "htf_bias": htf_bias,
                    "confirm_reason": confirm_reason,
                    "caused_bos": z.caused_bos,
                    "has_fvg": z.has_fvg,
                    "htf_confluence": z.htf_confluence,
                    "touches": z.touches,
                    "score_breakdown": z.score_breakdown,
                },
            )
        )

    return signals, zones
