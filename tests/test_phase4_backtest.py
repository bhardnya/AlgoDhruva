"""Phase 4 tests: event-driven backtester, fees/funding, zero lookahead, Monte Carlo, HTML report."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from delta_autopilot.backtest.engine import run_backtest
from delta_autopilot.backtest.monte_carlo import run_monte_carlo
from delta_autopilot.backtest.report import export_html_report
from delta_autopilot.config.schema import AppConfig
from delta_autopilot.exchange.base import ProductSpec


def _btc_spec() -> ProductSpec:
    return ProductSpec(
        product_id=27,
        symbol="BTCUSD",
        tick_size=0.5,
        contract_value=0.001,
        contract_unit_currency="BTC",
        quoting_asset="USD",
        settling_asset="USD",
        contract_type="perpetual_futures",
        state="live",
        default_leverage=200.0,
        raw={"maintenance_margin": "0.25"},
    )


def _synthetic_trend_data(n_bars: int = 120) -> pd.DataFrame:
    t0 = 1_700_008_000 - (1_700_008_000 % 14400)
    rows = []
    px = 40000.0
    saved_proximal = 0.0
    for i in range(n_bars):
        # Periodic DBR impulse + pullback setup in an uptrend
        if i in {55, 85}:
            # Drop leg-in
            o, h, l, c, v = px, px + 30, px - 220, px - 180, 150.0
        elif i in {56, 86}:
            # Tight small base: body=5, range=30
            o, h, l, c, v = px, px + 15, px - 15, px + 5, 60.0
            saved_proximal = c
        elif i in {57, 87}:
            # Strong rally leg-out with volume spike
            o, h, l, c, v = px, px + 450, px - 10, px + 420, 500.0
        elif i in {58, 88}:
            # Continuation / FVG
            o, h, l, c, v = px, px + 260, px - 20, px + 220, 220.0
        elif i in {59, 89}:
            # Pullback dips directly to saved_proximal to fill the limit order, closes above
            o, h, l, c, v = px, px + 20, saved_proximal - 5.0, saved_proximal + 80.0, 140.0
        elif i in {60, 90}:
            # Rally through TP1 (1R) and TP2 (2R)
            o, h, l, c, v = px, px + 600, px - 10, px + 550, 250.0
        else:
            step = 55.0 if i % 2 == 0 else -35.0
            o = px
            c = px + step
            h = max(o, c) + 25.0
            l = min(o, c) - 25.0
            v = 100.0
        px = c
        rows.append({"timestamp": t0 + i * 14400, "open": o, "high": h, "low": l, "close": c, "volume": v})
    return pd.DataFrame(rows)


def test_backtest_executes_trades_with_fees_and_zero_lookahead(tmp_path: Path) -> None:
    cfg = AppConfig.model_validate(
        {
            "trading": {"symbols": ["BTCUSD"]},
            "filters": {
                "ema_fast_period": 10,
                "ema_slow_period": 20,
                "use_htf_1d_bias": False,
                "avoid_equal_highs_lows": False,
                "atr_max_percentile": 100.0,
            },
            "zones": {"min_score_threshold": 55.0},
            "entry_exit": {"min_rr": 2.0, "tp2_r": 2.0, "max_chase_distance_pct": 8.0},
            "risk": {
                "sizing_mode": "risk_pct",
                "risk_per_trade_pct": 1.0,
                "max_risk_per_trade_pct": 3.0,
                "target_leverage": 5.0,
                "max_leverage": 5.0,
                "max_margin_per_asset_pct": 100.0,
                "max_total_margin_pct": 100.0,
            },
            "backtest": {"initial_equity_usd": 10_000.0, "monte_carlo_runs": 60},
        }
    )

    df = _synthetic_trend_data(120)
    products = {"BTCUSD": _btc_spec()}

    res_full = run_backtest(cfg, {"BTCUSD": df}, products)
    assert res_full.metrics.total_trades >= 1
    assert res_full.metrics.total_fees_usd > 0

    # Zero-lookahead check: prefix backtest up to bar 75 must match trades closed by bar 75
    cut_ts = int(df["timestamp"].iloc[75])
    res_prefix = run_backtest(cfg, {"BTCUSD": df.iloc[:76].copy()}, products)
    trades_full_before_cut = [t for t in res_full.trades if t.closed_ts <= cut_ts]
    assert [(t.opened_ts, t.entry_price, t.net_pnl) for t in res_prefix.trades] == [
        (t.opened_ts, t.entry_price, t.net_pnl) for t in trades_full_before_cut
    ]

    mc = run_monte_carlo(res_full.trades, 10_000.0, runs=60)
    assert mc.runs == 60
    report_path = export_html_report(res_full, {"BTCUSD": df}, output_path=tmp_path / "report.html", monte_carlo=mc)
    assert report_path.exists()
    assert "Equity Curve" in report_path.read_text(encoding="utf-8")
