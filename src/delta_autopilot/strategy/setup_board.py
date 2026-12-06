"""Possible Supply & Demand trade setup scanner (Intraday 1H & Swing 4H) for dashboard & alerts."""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from delta_autopilot.config.schema import AppConfig
from delta_autopilot.strategy.entry import _pick_targets
from delta_autopilot.strategy.filters import evaluate_trade_filters
from delta_autopilot.strategy.indicators import compute_htf_bias, compute_indicators
from delta_autopilot.strategy.structure import analyze_market_structure
from delta_autopilot.strategy.zones import detect_zones

ASSET_LABELS: dict[str, str] = {
    "BTCUSD": "Bitcoin (BTC)",
    "ETHUSD": "Ethereum (ETH)",
    "PAXGUSD": "Gold (PAXG)",
    "XAUTUSD": "Gold (XAUT)",
    "SLVONUSD": "Silver (SLVON)",
    "XRPUSD": "XRP",
    "SOLUSD": "Solana (SOL)",
    "BNBUSD": "BNB",
}


@dataclass(frozen=True)
class PossibleTradeSetup:
    symbol: str
    asset_name: str
    timeframe: str
    current_price: float
    change_24h_pct: float | None
    trend_bias: str
    htf_bias_1d: str
    status: str            # READY_RETEST | APPROACHING_ZONE | WATCHING_PULLBACK | FILTER_WAIT | NO_ZONE
    direction: str         # long | short | -
    pattern: str           # DBR | RBR | RBD | DBD | -
    zone_score: float
    zone_state: str
    proximal: float | None
    distal: float | None
    distance_pct: float | None
    entry_price: float | None
    stop_loss: float | None
    tp1_price: float | None
    tp2_price: float | None
    rr_ratio: float | None
    filter_note: str


def build_possible_setups(
    candles_tf: dict[str, pd.DataFrame],
    candles_1d: dict[str, pd.DataFrame],
    cfg: AppConfig,
    timeframe: str = "4h",
    live_prices: dict[str, float] | None = None,
    changes_24h: dict[str, float] | None = None,
) -> tuple[list[PossibleTradeSetup], dict[str, list]]:
    """Evaluate every symbol and return the best intraday/4H S&D setup with live current price."""
    setups: list[PossibleTradeSetup] = []
    zones_by_symbol: dict[str, list] = {}
    live_map = live_prices or {}
    chg_map = changes_24h or {}

    for sym in cfg.trading.symbols:
        label = ASSET_LABELS.get(sym, sym)
        df_raw = candles_tf.get(sym, pd.DataFrame())
        df1d_raw = candles_1d.get(sym, pd.DataFrame())
        live_px = live_map.get(sym)
        chg_pct = chg_map.get(sym)

        if df_raw.empty or len(df_raw) < 30:
            zones_by_symbol[sym] = []
            setups.append(
                PossibleTradeSetup(
                    symbol=sym,
                    asset_name=label,
                    timeframe=timeframe,
                    current_price=round(float(live_px or 0.0), 5),
                    change_24h_pct=chg_pct,
                    trend_bias="Neutral",
                    htf_bias_1d="neutral",
                    status="NO_DATA",
                    direction="-",
                    pattern="-",
                    zone_score=0.0,
                    zone_state="-",
                    proximal=None,
                    distal=None,
                    distance_pct=None,
                    entry_price=None,
                    stop_loss=None,
                    tp1_price=None,
                    tp2_price=None,
                    rr_ratio=None,
                    filter_note=f"insufficient_{timeframe}_candles",
                )
            )
            continue

        df = compute_indicators(df_raw, cfg.filters, cfg.zones)
        struct = analyze_market_structure(
            df, lookback=cfg.filters.swing_lookback, equal_tol_atr=cfg.filters.equal_level_tolerance_atr
        )

        htf_bias = "neutral"
        htf_zones = []
        if not df1d_raw.empty:
            df1d = compute_indicators(df1d_raw, cfg.filters, cfg.zones)
            htf_bias = compute_htf_bias(df1d, cfg.filters.htf_ema_period)
            htf_zones = detect_zones(df1d, sym, "1d", cfg.zones)

        zones = detect_zones(df, sym, timeframe, cfg.zones, structure_breaks=struct.breaks, htf_zones=htf_zones)
        zones_by_symbol[sym] = zones

        last_row = df.iloc[-1]
        px = float(live_px) if live_px is not None and live_px > 0 else float(last_row["close"])
        atr_val = float(last_row["atr"]) if pd.notna(last_row["atr"]) else 0.0
        ef = float(last_row["ema_fast"]) if pd.notna(last_row["ema_fast"]) else px
        es = float(last_row["ema_slow"]) if pd.notna(last_row["ema_slow"]) else px
        trend_bias = "Bullish" if (px > es and ef > es) else ("Bearish" if (px < es and ef < es) else "Neutral")

        candidates = [z for z in zones if z.state in {"fresh", "tested"} and z.score >= cfg.zones.min_score_threshold]
        if not candidates:
            candidates = [z for z in zones if z.state in {"fresh", "tested"}]

        if not candidates:
            setups.append(
                PossibleTradeSetup(
                    symbol=sym,
                    asset_name=label,
                    timeframe=timeframe,
                    current_price=round(px, 5),
                    change_24h_pct=chg_pct,
                    trend_bias=trend_bias,
                    htf_bias_1d=htf_bias,
                    status="NO_ZONE",
                    direction="-",
                    pattern="-",
                    zone_score=0.0,
                    zone_state="-",
                    proximal=None,
                    distal=None,
                    distance_pct=None,
                    entry_price=None,
                    stop_loss=None,
                    tp1_price=None,
                    tp2_price=None,
                    rr_ratio=None,
                    filter_note=f"no_active_{timeframe}_zone",
                )
            )
            continue

        ranked: list[tuple[int, float, float, object, object]] = []
        for z in candidates:
            flt = evaluate_trade_filters(df, z, struct, htf_bias, cfg.filters)
            dist_pct = abs(px - z.proximal) / max(px, 1e-9) * 100.0
            ranked.append((1 if flt.passed else 0, -dist_pct, z.score, z, flt))
        ranked.sort(key=lambda t: (t[0], t[2], t[1]), reverse=True)

        _, _, _, best_z, best_flt = ranked[0]
        direction = "long" if best_z.direction == "demand" else "short"
        entry_px = best_z.proximal if (
            (direction == "long" and px >= best_z.proximal) or (direction == "short" and px <= best_z.proximal)
        ) else px
        sl_buf = cfg.entry_exit.sl_atr_buffer * max(atr_val, 1e-9)
        sl_px = (best_z.distal - sl_buf) if direction == "long" else (best_z.distal + sl_buf)
        tp1_px, tp2_px, rr = _pick_targets(direction, entry_px, sl_px, zones, cfg.entry_exit)
        dist_pct = abs(px - best_z.proximal) / max(px, 1e-9) * 100.0

        if best_flt.passed and (best_z.contains_price(px) or dist_pct <= cfg.entry_exit.max_chase_distance_pct) and rr >= cfg.entry_exit.min_rr:
            status = "READY_RETEST" if best_z.contains_price(px) else "APPROACHING_ZONE"
        elif best_flt.passed:
            status = "WATCHING_PULLBACK"
        else:
            status = "FILTER_WAIT"

        setups.append(
            PossibleTradeSetup(
                symbol=sym,
                asset_name=label,
                timeframe=timeframe,
                current_price=round(px, 5),
                change_24h_pct=chg_pct,
                trend_bias=trend_bias,
                htf_bias_1d=htf_bias,
                status=status,
                direction=direction,
                pattern=best_z.pattern,
                zone_score=best_z.score,
                zone_state=best_z.state,
                proximal=round(best_z.proximal, 5),
                distal=round(best_z.distal, 5),
                distance_pct=round(dist_pct, 2),
                entry_price=round(entry_px, 5),
                stop_loss=round(sl_px, 5),
                tp1_price=round(tp1_px, 5),
                tp2_price=round(tp2_px, 5),
                rr_ratio=round(rr, 2),
                filter_note="ready" if best_flt.passed else ", ".join(best_flt.reasons),
            )
        )

    return setups, zones_by_symbol
