"""Phase 3 tests: hand-crafted S&D fixtures (DBR/RBR/RBD/DBD), scoring, structure, filters, entries."""

from __future__ import annotations

import pandas as pd

from delta_autopilot.config.schema import EntryExitConfig, StrategyFilterConfig, ZoneConfig
from delta_autopilot.strategy.entry import generate_signals_for_symbol
from delta_autopilot.strategy.indicators import compute_indicators
from delta_autopilot.strategy.structure import analyze_market_structure
from delta_autopilot.strategy.zones import detect_zones


def _make_df(bars: list[tuple[float, float, float, float, float]], step: int = 14400) -> pd.DataFrame:
    t0 = 1_700_000_000
    rows = []
    for idx, (o, h, l, c, v) in enumerate(bars):
        rows.append(
            {
                "timestamp": t0 + idx * step,
                "open": float(o),
                "high": float(h),
                "low": float(l),
                "close": float(c),
                "volume": float(v),
            }
        )
    return pd.DataFrame(rows)


def _warmup_bars(count: int = 24, base_px: float = 100.0) -> list[tuple[float, float, float, float, float]]:
    bars = []
    for k in range(count):
        p = base_px + (0.2 if k % 2 == 0 else -0.2)
        bars.append((p, p + 1.0, p - 1.0, p + 0.3, 100.0))
    return bars


def test_detect_dbr_rbr_rbd_dbd_patterns_and_fvg() -> None:
    zcfg = ZoneConfig()
    fcfg = StrategyFilterConfig(atr_period=14, ema_fast_period=10, ema_slow_period=20)

    # 1) DBR (Drop -> Base -> Rally) with FVG + volume spike
    bars_dbr = _warmup_bars(24, 110.0)
    bars_dbr.extend(
        [
            (110.0, 110.5, 105.0, 105.5, 120.0),  # Drop leg-in
            (105.5, 108.5, 104.5, 105.0, 130.0),  # Drop leg-in (wide range -> not a base bar)
            (105.0, 105.3, 104.0, 104.8, 60.0),   # Small Base (body=0.2, wick low=104.0)
            (104.8, 112.0, 104.7, 111.5, 350.0),  # Strong Rally leg-out + volume spike
            (111.5, 114.0, 108.8, 113.5, 220.0),  # FVG gap: low(108.8) > base-1 high(108.5)
            (113.5, 114.5, 112.5, 114.0, 110.0),
        ]
    )
    df_dbr = compute_indicators(_make_df(bars_dbr), fcfg, zcfg)
    zones_dbr = detect_zones(df_dbr, "BTCUSD", "4h", zcfg)
    dbr = [z for z in zones_dbr if z.pattern == "DBR"]
    assert len(dbr) >= 1
    assert dbr[0].direction == "demand"
    assert dbr[0].proximal == 105.0
    assert dbr[0].distal == 104.0
    assert dbr[0].has_fvg is True
    assert dbr[0].has_volume_spike is True
    assert dbr[0].score >= 65.0

    # 2) RBR (Rally -> Base -> Rally)
    bars_rbr = _warmup_bars(24, 100.0)
    bars_rbr.extend(
        [
            (100.0, 104.5, 99.5, 104.0, 120.0),   # Rally leg-in
            (104.0, 104.5, 103.5, 104.1, 70.0),   # Small Base
            (104.1, 111.0, 104.0, 110.5, 300.0),  # Strong Rally leg-out
            (110.5, 112.0, 109.5, 111.0, 100.0),
        ]
    )
    df_rbr = compute_indicators(_make_df(bars_rbr), fcfg, zcfg)
    zones_rbr = detect_zones(df_rbr, "BTCUSD", "4h", zcfg)
    assert any(z.pattern == "RBR" and z.direction == "demand" for z in zones_rbr)

    # 3) RBD (Rally -> Base -> Drop)
    bars_rbd = _warmup_bars(24, 100.0)
    bars_rbd.extend(
        [
            (100.0, 105.5, 99.8, 105.0, 120.0),   # Rally leg-in
            (105.0, 106.2, 104.8, 105.2, 60.0),   # Small Base (body low=105.0, wick high=106.2)
            (105.2, 105.3, 98.0, 98.5, 320.0),    # Strong Drop leg-out
            (98.5, 99.0, 96.0, 96.5, 110.0),
        ]
    )
    df_rbd = compute_indicators(_make_df(bars_rbd), fcfg, zcfg)
    zones_rbd = detect_zones(df_rbd, "BTCUSD", "4h", zcfg)
    rbd = [z for z in zones_rbd if z.pattern == "RBD"]
    assert len(rbd) >= 1
    assert rbd[0].direction == "supply"
    assert rbd[0].proximal == 105.0
    assert rbd[0].distal == 106.2

    # 4) DBD (Drop -> Base -> Drop)
    bars_dbd = _warmup_bars(24, 110.0)
    bars_dbd.extend(
        [
            (110.0, 110.2, 105.0, 105.5, 120.0),  # Drop leg-in
            (105.5, 105.8, 105.0, 105.3, 60.0),   # Small Base
            (105.3, 105.5, 98.0, 98.5, 300.0),    # Strong Drop leg-out
            (98.5, 99.0, 97.0, 97.5, 100.0),
        ]
    )
    df_dbd = compute_indicators(_make_df(bars_dbd), fcfg, zcfg)
    zones_dbd = detect_zones(df_dbd, "BTCUSD", "4h", zcfg)
    assert any(z.pattern == "DBD" and z.direction == "supply" for z in zones_dbd)


def test_zone_invalidation_on_close_beyond_distal_and_max_touches() -> None:
    zcfg = ZoneConfig(max_touches=2)
    fcfg = StrategyFilterConfig(atr_period=14)

    # Create DBR zone then close below distal=104.0 -> must mark broken.
    bars = _warmup_bars(24, 110.0)
    bars.extend(
        [
            (110.0, 110.5, 105.0, 105.5, 120.0),
            (105.0, 105.3, 104.0, 104.8, 60.0),
            (104.8, 112.0, 104.7, 111.5, 350.0),
            (111.5, 112.0, 104.5, 110.0, 100.0),  # Touch 1 (held above 104.0)
            (110.0, 110.5, 103.0, 103.2, 200.0),  # Close < 104.0 -> broken
        ]
    )
    df = compute_indicators(_make_df(bars), fcfg, zcfg)
    zones = detect_zones(df, "BTCUSD", "4h", zcfg)
    dbr = [z for z in zones if z.pattern == "DBR"][0]
    assert dbr.state == "broken"

    # Touch 3 times without breaking -> exhausted.
    bars_exh = _warmup_bars(24, 110.0)
    bars_exh.extend(
        [
            (110.0, 110.5, 105.0, 105.5, 120.0),
            (105.0, 105.3, 104.0, 104.8, 60.0),
            (104.8, 112.0, 104.7, 111.5, 350.0),
            (111.5, 112.0, 104.5, 108.0, 100.0),  # Touch 1
            (108.0, 109.5, 107.0, 109.0, 90.0),   # Leave zone
            (109.0, 109.5, 104.4, 107.5, 100.0),  # Touch 2
            (107.5, 109.0, 106.5, 108.5, 90.0),   # Leave zone
            (108.5, 109.0, 104.2, 106.5, 100.0),  # Touch 3 > max_touches(2) -> exhausted
        ]
    )
    df_exh = compute_indicators(_make_df(bars_exh), fcfg, zcfg)
    zones_exh = detect_zones(df_exh, "BTCUSD", "4h", zcfg)
    dbr_exh = [z for z in zones_exh if z.pattern == "DBR"][0]
    assert dbr_exh.state == "exhausted"


def test_structure_bos_choch_and_zero_lookahead() -> None:
    bars = []
    # Uptrend swings then break down -> CHoCH
    seq = [100, 103, 107, 104, 102, 105, 110, 106, 103, 108, 112, 107, 101, 98]
    for px in seq:
        bars.append((px - 0.5, px + 1.0, px - 1.0, px, 100.0))
    df_full = _make_df(bars)
    state_full = analyze_market_structure(df_full, lookback=2)
    assert any(b.kind == "BOS" and b.direction == "bullish" for b in state_full.breaks)
    assert any(b.kind == "CHoCH" and b.direction == "bearish" for b in state_full.breaks)

    # Zero-lookahead check: breaks observed up to bar 9 must match truncated prefix df[:10]
    df_prefix = df_full.iloc[:10].copy()
    state_prefix = analyze_market_structure(df_prefix, lookback=2)
    breaks_before_10 = [b for b in state_full.breaks if b.index < 10]
    assert [(b.index, b.kind, b.direction) for b in state_prefix.breaks] == [
        (b.index, b.kind, b.direction) for b in breaks_before_10
    ]


def test_signal_generation_mode_a_and_mode_b_with_min_1_to_2_rr() -> None:
    zcfg = ZoneConfig(min_score_threshold=60.0)
    fcfg = StrategyFilterConfig(
        atr_period=14,
        ema_fast_period=10,
        ema_slow_period=20,
        use_htf_1d_bias=False,
        avoid_equal_highs_lows=False,
        atr_max_percentile=100.0,
    )
    ecfg_a = EntryExitConfig(entry_mode="limit_proximal", min_rr=2.0, tp2_r=2.0, max_chase_distance_pct=6.0)

    # Build uptrend + fresh DBR demand zone near current price
    bars = _warmup_bars(28, 100.0)
    bars.extend(
        [
            (103.0, 103.5, 101.0, 101.5, 110.0),
            (101.5, 102.0, 100.8, 101.7, 60.0),   # Base: proximal=101.7, distal=100.8
            (101.7, 108.0, 101.6, 107.5, 320.0),  # Strong rally leg-out
            (107.5, 108.5, 103.5, 104.2, 110.0),  # Pullback approaching proximal (not touching)
        ]
    )
    df_4h = _make_df(bars)

    sigs_a, _ = generate_signals_for_symbol(
        symbol="BTCUSD",
        df_4h_closed=df_4h,
        df_1d_closed=None,
        df_ltf_closed=None,
        zone_cfg=zcfg,
        filter_cfg=fcfg,
        entry_cfg=ecfg_a,
    )
    assert len(sigs_a) >= 1
    sig = sigs_a[0]
    assert sig.direction == "long"
    assert sig.rr_ratio >= 2.0
    assert sig.stop_loss < sig.entry_price < sig.tp1_price < sig.tp2_price

    # Mode B: price inside zone + 1h bullish engulfing confirmation
    bars_b = list(bars)
    bars_b[-1] = (107.5, 108.0, 101.1, 101.4, 120.0)  # Inside zone [100.8, 101.7]
    df_4h_b = _make_df(bars_b)
    df_1h = _make_df(
        [
            (102.0, 102.2, 101.5, 101.8, 50.0),
            (101.8, 102.0, 101.4, 101.6, 50.0),
            (101.6, 101.8, 101.2, 101.4, 50.0),
            (101.6, 101.7, 101.1, 101.2, 70.0),  # Bearish bar
            (101.1, 102.0, 101.0, 101.9, 130.0), # Bullish engulfing bar
        ],
        step=3600,
    )
    ecfg_b = EntryExitConfig(entry_mode="confirmation", min_rr=2.0, tp2_r=2.0)
    sigs_b, _ = generate_signals_for_symbol(
        symbol="BTCUSD",
        df_4h_closed=df_4h_b,
        df_1d_closed=None,
        df_ltf_closed=df_1h,
        zone_cfg=zcfg,
        filter_cfg=fcfg,
        entry_cfg=ecfg_b,
    )
    assert len(sigs_b) >= 1
    assert sigs_b[0].metadata["confirm_reason"] == "bullish_engulfing"
    assert sigs_b[0].rr_ratio >= 2.0
