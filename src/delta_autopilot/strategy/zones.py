"""4H Supply & Demand zone detection (DBR, RBR, RBD, DBD), scoring, and lifecycle."""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from delta_autopilot.config.schema import ZoneConfig
from delta_autopilot.strategy.structure import StructureBreak


@dataclass
class SupplyDemandZone:
    """Represents a detected Supply or Demand zone on closed candles."""

    zone_id: str
    symbol: str
    timeframe: str
    pattern: str          # DBR | RBR | RBD | DBD
    direction: str        # demand | supply
    proximal: float
    distal: float
    created_index: int
    created_ts: int
    base_len: int
    impulse_atr: float
    has_fvg: bool
    has_volume_spike: bool
    caused_bos: bool
    htf_confluence: bool = False
    room_to_run_r: float = 3.0
    score: float = 0.0
    touches: int = 0
    state: str = "fresh"  # fresh | tested | broken | exhausted | stale
    score_breakdown: dict[str, float] = field(default_factory=dict)

    @property
    def width(self) -> float:
        return abs(self.proximal - self.distal)

    def contains_price(self, price: float) -> bool:
        lo = min(self.proximal, self.distal)
        hi = max(self.proximal, self.distal)
        return lo <= price <= hi


def _is_base_candle(body: float, candle_range: float, avg_body: float, atr_val: float, cfg: ZoneConfig) -> bool:
    if np.isnan(avg_body) or np.isnan(atr_val) or atr_val <= 0:
        return False
    return (body < cfg.base_max_body_ratio * max(avg_body, 1e-12)) or (
        candle_range < cfg.base_max_range_atr * atr_val
    )


def _has_fvg(highs: np.ndarray, lows: np.ndarray, leg_out_start: int, leg_out_end: int, direction: str) -> bool:
    """Check if any candle in the leg-out creates a 3-bar Fair Value Gap."""
    n = len(highs)
    for idx in range(max(2, leg_out_start), min(n, leg_out_end + 1)):
        if direction == "demand" and float(lows[idx]) > float(highs[idx - 2]):
            return True
        if direction == "supply" and float(highs[idx]) < float(lows[idx - 2]):
            return True
    return False


def _zone_boundaries(
    opens: np.ndarray,
    highs: np.ndarray,
    lows: np.ndarray,
    closes: np.ndarray,
    start: int,
    end_inclusive: int,
    direction: str,
    boundary_mode: str,
) -> tuple[float, float]:
    """Compute (proximal, distal) prices according to configured boundary mode."""
    o_sl = opens[start : end_inclusive + 1]
    c_sl = closes[start : end_inclusive + 1]
    h_sl = highs[start : end_inclusive + 1]
    l_sl = lows[start : end_inclusive + 1]

    body_high = float(np.maximum(o_sl, c_sl).max())
    body_low = float(np.minimum(o_sl, c_sl).min())
    wick_high = float(h_sl.max())
    wick_low = float(l_sl.min())

    if direction == "demand":
        if boundary_mode == "wick_both":
            return wick_high, wick_low
        if boundary_mode == "body_both":
            return body_high, body_low
        return body_high, wick_low

    if boundary_mode == "wick_both":
        return wick_low, wick_high
    if boundary_mode == "body_both":
        return body_low, body_high
    return body_low, wick_high


def score_zone(
    zone: SupplyDemandZone,
    cfg: ZoneConfig,
    caused_bos_bonus: float = 8.0,
) -> float:
    """Compute weighted 0..100 quality score for a Supply & Demand zone."""
    w = cfg.weights
    total_w = w.total

    imp_factor = min(1.0, max(0.2, (zone.impulse_atr - 1.0) / 2.0))
    base_factor = max(0.3, 1.15 - 0.175 * zone.base_len)
    fresh_factor = max(0.0, 1.0 - 0.35 * zone.touches)
    fvg_factor = 1.0 if zone.has_fvg else 0.0
    vol_factor = 1.0 if zone.has_volume_spike else 0.2
    htf_factor = 1.0 if zone.htf_confluence else 0.0
    room_factor = min(1.0, max(0.1, zone.room_to_run_r / 3.0))

    raw = (
        w.impulse_strength * imp_factor
        + w.base_time * base_factor
        + w.freshness * fresh_factor
        + w.fvg_imbalance * fvg_factor
        + w.volume_spike * vol_factor
        + w.htf_confluence * htf_factor
        + w.room_to_run * room_factor
    )
    score = (raw / total_w) * 100.0
    if zone.caused_bos:
        score = min(100.0, score + caused_bos_bonus)

    zone.score_breakdown = {
        "impulse": round(w.impulse_strength * imp_factor / total_w * 100.0, 2),
        "base_time": round(w.base_time * base_factor / total_w * 100.0, 2),
        "freshness": round(w.freshness * fresh_factor / total_w * 100.0, 2),
        "fvg": round(w.fvg_imbalance * fvg_factor / total_w * 100.0, 2),
        "volume": round(w.volume_spike * vol_factor / total_w * 100.0, 2),
        "htf": round(w.htf_confluence * htf_factor / total_w * 100.0, 2),
        "room": round(w.room_to_run * room_factor / total_w * 100.0, 2),
        "bos_bonus": caused_bos_bonus if zone.caused_bos else 0.0,
    }
    zone.score = round(min(100.0, max(0.0, score)), 2)
    return zone.score


def detect_zones(
    df: pd.DataFrame,
    symbol: str,
    timeframe: str,
    cfg: ZoneConfig,
    structure_breaks: list[StructureBreak] | None = None,
    htf_zones: list[SupplyDemandZone] | None = None,
) -> list[SupplyDemandZone]:
    """Detect DBR, RBR, RBD, and DBD zones strictly on closed bars, then track lifecycle."""
    n = len(df)
    if n < 25:
        return []

    opens = df["open"].to_numpy(dtype=float)
    highs = df["high"].to_numpy(dtype=float)
    lows = df["low"].to_numpy(dtype=float)
    closes = df["close"].to_numpy(dtype=float)
    volumes = df["volume"].to_numpy(dtype=float)
    timestamps = df["timestamp"].to_numpy(dtype=np.int64)
    bodies = df["body"].to_numpy(dtype=float)
    ranges = df["range"].to_numpy(dtype=float)
    avg_bodies = df["avg_body"].to_numpy(dtype=float)
    atrs = df["atr"].to_numpy(dtype=float)
    vol_mas = df["vol_ma"].to_numpy(dtype=float)

    breaks = structure_breaks or []
    htf_list = htf_zones or []
    zones: list[SupplyDemandZone] = []

    i = 2
    while i < n - cfg.impulse_min_candles:
        atr_val = float(atrs[i])
        avg_body = float(avg_bodies[i])
        if np.isnan(atr_val) or atr_val <= 0:
            i += 1
            continue

        base_start = i
        base_end = i - 1
        max_b = min(n - cfg.impulse_min_candles, i + cfg.base_max_candles)
        for b_idx in range(i, max_b):
            b_avg = float(avg_bodies[b_idx]) if not np.isnan(avg_bodies[b_idx]) else avg_body
            b_atr = float(atrs[b_idx]) if not np.isnan(atrs[b_idx]) else atr_val
            if _is_base_candle(float(bodies[b_idx]), float(ranges[b_idx]), b_avg, b_atr, cfg):
                base_end = b_idx
            else:
                break

        base_len = base_end - base_start + 1
        if base_len < cfg.base_min_candles or base_len > cfg.base_max_candles:
            i += 1
            continue

        leg_out_start = base_end + 1
        leg_out_max_end = min(n - 1, leg_out_start + cfg.impulse_max_candles - 1)

        best_leg_dir: str | None = None
        best_leg_end = leg_out_start
        best_impulse_atr = 0.0

        for end_idx in range(leg_out_start, leg_out_max_end + 1):
            net_move = float(closes[end_idx] - opens[leg_out_start])
            sum_body = float(bodies[leg_out_start : end_idx + 1].sum())
            ref_atr = float(atrs[end_idx]) if not np.isnan(atrs[end_idx]) else atr_val
            if ref_atr <= 0:
                continue

            max_single_body_atr = float(bodies[leg_out_start : end_idx + 1].max()) / ref_atr
            net_atr = abs(net_move) / ref_atr
            if abs(net_move) >= 0.7 * max(sum_body, 1e-12) and (
                max_single_body_atr >= cfg.impulse_min_body_atr or net_atr >= cfg.impulse_min_body_atr
            ):
                imp_atr = max(max_single_body_atr, net_atr)
                if imp_atr > best_impulse_atr:
                    best_impulse_atr = imp_atr
                    best_leg_dir = "demand" if net_move > 0 else "supply"
                    best_leg_end = end_idx

        if best_leg_dir is None:
            i = base_end + 1
            continue

        leg_in_start = max(0, base_start - 2)
        leg_in_move = float(closes[base_start - 1] - opens[leg_in_start])
        if best_leg_dir == "demand":
            pattern = "DBR" if leg_in_move < 0 else "RBR"
        else:
            pattern = "RBD" if leg_in_move > 0 else "DBD"

        proximal, distal = _zone_boundaries(
            opens, highs, lows, closes, base_start, base_end, best_leg_dir, cfg.boundary_mode
        )
        if abs(proximal - distal) <= 1e-9:
            distal = (proximal - 0.15 * atr_val) if best_leg_dir == "demand" else (proximal + 0.15 * atr_val)

        has_fvg = _has_fvg(highs, lows, leg_out_start, best_leg_end, best_leg_dir)
        v_sl = volumes[leg_out_start : best_leg_end + 1]
        vm_sl = np.nan_to_num(vol_mas[leg_out_start : best_leg_end + 1], nan=0.0)
        has_vol_spike = bool(((v_sl >= cfg.volume_spike_mult * vm_sl) & (vm_sl > 0)).any())

        expected_break_dir = "bullish" if best_leg_dir == "demand" else "bearish"
        caused_bos = any(
            b.direction == expected_break_dir and leg_out_start <= b.index <= best_leg_end + 2
            for b in breaks
        )

        htf_conf = False
        buf = cfg.htf_confluence_atr_mult * atr_val
        z_lo, z_hi = min(proximal, distal), max(proximal, distal)
        for hz in htf_list:
            if hz.direction != best_leg_dir or hz.state in {"broken", "exhausted"}:
                continue
            hz_lo, hz_hi = min(hz.proximal, hz.distal), max(hz.proximal, hz.distal)
            if not (z_hi < hz_lo - buf or z_lo > hz_hi + buf):
                htf_conf = True
                break

        created_ts = int(timestamps[best_leg_end])
        zone = SupplyDemandZone(
            zone_id=f"{symbol}_{timeframe}_{pattern}_{created_ts}",
            symbol=symbol,
            timeframe=timeframe,
            pattern=pattern,
            direction=best_leg_dir,
            proximal=float(proximal),
            distal=float(distal),
            created_index=best_leg_end,
            created_ts=created_ts,
            base_len=base_len,
            impulse_atr=round(best_impulse_atr, 3),
            has_fvg=has_fvg,
            has_volume_spike=has_vol_spike,
            caused_bos=caused_bos,
            htf_confluence=htf_conf,
        )

        in_zone = False
        for k in range(best_leg_end + 1, n):
            c_high = float(highs[k])
            c_low = float(lows[k])
            c_close = float(closes[k])

            if best_leg_dir == "demand":
                if c_close < distal:
                    zone.state = "broken"
                    break
                touched = c_low <= proximal and c_high >= distal
            else:
                if c_close > distal:
                    zone.state = "broken"
                    break
                touched = c_high >= proximal and c_low <= distal

            if touched and not in_zone:
                zone.touches += 1
                in_zone = True
                if zone.touches > cfg.max_touches:
                    zone.state = "exhausted"
                    break
                zone.state = "tested"
            elif not touched:
                in_zone = False

        if zone.state in {"fresh", "tested"} and (n - 1 - zone.created_index) > cfg.stale_max_bars and zone.touches == 0:
            zone.state = "stale"

        zones.append(zone)
        i = best_leg_end + 1

    active_zones = [z for z in zones if z.state in {"fresh", "tested"}]
    for z in zones:
        risk_dist = max(z.width, 1e-9)
        if z.direction == "demand":
            opposing = [oz.proximal for oz in active_zones if oz.direction == "supply" and oz.proximal > z.proximal]
            if opposing:
                z.room_to_run_r = round((min(opposing) - z.proximal) / risk_dist, 2)
        else:
            opposing = [oz.proximal for oz in active_zones if oz.direction == "demand" and oz.proximal < z.proximal]
            if opposing:
                z.room_to_run_r = round((z.proximal - max(opposing)) / risk_dist, 2)
        score_zone(z, cfg)

    return zones
