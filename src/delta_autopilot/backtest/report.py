"""Self-contained interactive HTML backtest report generator with Plotly charts."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots

from delta_autopilot.backtest.engine import BacktestResult
from delta_autopilot.backtest.monte_carlo import MonteCarloResult
from delta_autopilot.backtest.sim_broker import ClosedSimTrade


def _ts_to_iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _build_equity_dd_fig(res: BacktestResult) -> str:
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.08, row_heights=[0.68, 0.32])
    if res.equity_curve:
        xs = [datetime.fromtimestamp(ts, tz=timezone.utc) for ts, _ in res.equity_curve]
        ys = [eq for _, eq in res.equity_curve]
        dds = [-dd for _, dd in res.drawdown_curve]
        fig.add_trace(go.Scatter(x=xs, y=ys, name="Equity ($)", line={"color": "#00d4aa", "width": 2}), row=1, col=1)
        fig.add_trace(
            go.Scatter(x=xs, y=dds, name="Drawdown (%)", fill="tozeroy", line={"color": "#ff5b5b", "width": 1.5}),
            row=2,
            col=1,
        )
    fig.update_layout(
        title="Equity Curve & Drawdown",
        template="plotly_dark",
        height=520,
        margin={"l": 40, "r": 20, "t": 50, "b": 30},
    )
    return fig.to_html(full_html=False, include_plotlyjs="cdn")


def _build_trade_chart(trade: ClosedSimTrade, df: pd.DataFrame) -> str:
    if df.empty:
        return ""
    window = df[(df["timestamp"] >= trade.opened_ts - 20 * 14400) & (df["timestamp"] <= trade.closed_ts + 8 * 14400)]
    if window.empty:
        return ""

    xs = [datetime.fromtimestamp(int(t), tz=timezone.utc) for t in window["timestamp"]]
    fig = go.Figure(
        data=[
            go.Candlestick(
                x=xs,
                open=window["open"],
                high=window["high"],
                low=window["low"],
                close=window["close"],
                name=trade.symbol,
            )
        ]
    )
    z_lo = min(trade.zone_proximal, trade.zone_distal)
    z_hi = max(trade.zone_proximal, trade.zone_distal)
    z_color = "rgba(0, 212, 170, 0.20)" if trade.direction == "long" else "rgba(255, 91, 91, 0.20)"
    fig.add_hrect(y0=z_lo, y1=z_hi, fillcolor=z_color, line_width=0, annotation_text=f"{trade.zone_pattern} Zone")
    fig.add_hline(y=trade.entry_price, line_dash="solid", line_color="#3b82f6", annotation_text="Entry")
    fig.add_hline(y=trade.initial_sl_price, line_dash="dash", line_color="#ef4444", annotation_text="SL")
    fig.add_hline(y=trade.tp1_price, line_dash="dot", line_color="#10b981", annotation_text="TP1 (1R)")
    fig.add_hline(y=trade.tp2_price, line_dash="dot", line_color="#22c55e", annotation_text="TP2")
    fig.update_layout(
        title=f"{trade.symbol} {trade.direction.upper()} ({trade.zone_pattern}, Score {trade.zone_score}) | Net ${trade.net_pnl:+.2f} ({trade.r_multiple:+.2f}R)",
        template="plotly_dark",
        xaxis_rangeslider_visible=False,
        height=360,
        margin={"l": 40, "r": 20, "t": 45, "b": 25},
    )
    return fig.to_html(full_html=False, include_plotlyjs=False)


def export_html_report(
    result: BacktestResult,
    candles_4h: dict[str, pd.DataFrame],
    output_path: str | Path = "reports/backtest_report.html",
    monte_carlo: MonteCarloResult | None = None,
    title: str = "AlgoDhruva — Delta Exchange 4H Supply & Demand Backtest Report",
    max_trade_charts: int = 12,
) -> Path:
    """Export interactive HTML report with equity, drawdown, breakdowns, MC, and trade charts."""
    out_file = Path(output_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    m = result.metrics

    eq_chart = _build_equity_dd_fig(result)

    mc_html = ""
    if monte_carlo and monte_carlo.runs > 0:
        mc_html = f"""
        <div class="card">
          <h2>Monte Carlo Simulation ({monte_carlo.runs} runs)</h2>
          <p>Median Final Equity: <b>${monte_carlo.median_final_equity:,.2f}</b> |
             5th–95th Pct: <b>${monte_carlo.p5_final_equity:,.2f} – ${monte_carlo.p95_final_equity:,.2f}</b> |
             Median Max DD: <b>{monte_carlo.median_max_dd_pct:.2f}%</b> |
             95th Pct Max DD: <b>{monte_carlo.p95_max_dd_pct:.2f}%</b> |
             Ruin Prob: <b>{monte_carlo.ruin_probability_pct:.2f}%</b></p>
        </div>
        """

    asset_rows = "".join(
        f"<tr><td>{k}</td><td>{v['trades']}</td><td>{v['win_rate_pct']}%</td><td>${v['net_pnl']:,.2f}</td><td>{v['avg_r']}R</td><td>{v['profit_factor']}</td></tr>"
        for k, v in m.per_asset.items()
    )
    zone_rows = "".join(
        f"<tr><td>{k}</td><td>{v['trades']}</td><td>{v['win_rate_pct']}%</td><td>${v['net_pnl']:,.2f}</td><td>{v['avg_r']}R</td><td>{v['profit_factor']}</td></tr>"
        for k, v in m.per_zone_type.items()
    )

    trade_rows = "".join(
        f"<tr><td>{t.trade_id}</td><td>{t.symbol}</td><td>{t.direction}</td><td>{t.zone_pattern} ({t.zone_score})</td>"
        f"<td>{_ts_to_iso(t.opened_ts)}</td><td>{_ts_to_iso(t.closed_ts)}</td>"
        f"<td>{t.entry_price:.2f}</td><td>{t.initial_sl_price:.2f}</td><td>{t.tp2_price:.2f}</td>"
        f"<td>{t.size} @ {t.leverage:.0f}x</td><td>${t.net_pnl:+.2f}</td><td>{t.r_multiple:+.2f}R</td><td>{t.exit_reason}</td></tr>"
        for t in result.trades[-100:]
    )

    sample_charts = ""
    for t in result.trades[:max_trade_charts]:
        if t.symbol in candles_4h:
            sample_charts += _build_trade_chart(t, candles_4h[t.symbol])

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>{title}</title>
<style>
  body {{ font-family: Inter, system-ui, sans-serif; background: #0f172a; color: #e2e8f0; margin: 24px; }}
  h1, h2 {{ color: #f8fafc; }}
  .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; margin-bottom: 20px; }}
  .kpi {{ background: #1e293b; padding: 14px; border-radius: 8px; border: 1px solid #334155; }}
  .kpi .lbl {{ font-size: 12px; color: #94a3b8; }}
  .kpi .val {{ font-size: 20px; font-weight: 700; margin-top: 4px; }}
  .card {{ background: #1e293b; padding: 16px; border-radius: 8px; border: 1px solid #334155; margin-bottom: 20px; overflow-x: auto; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  th, td {{ padding: 8px 10px; border-bottom: 1px solid #334155; text-align: left; }}
  th {{ color: #94a3b8; }}
</style>
</head>
<body>
<h1>{title}</h1>
<div class="grid">
  <div class="kpi"><div class="lbl">Initial -> Final Equity</div><div class="val">${m.initial_equity:,.2f} -> ${m.final_equity:,.2f}</div></div>
  <div class="kpi"><div class="lbl">Total Return / CAGR</div><div class="val">{m.total_return_pct:+.2f}% / {m.cagr_pct:+.2f}%</div></div>
  <div class="kpi"><div class="lbl">Trades / Win Rate</div><div class="val">{m.total_trades} / {m.win_rate_pct:.1f}%</div></div>
  <div class="kpi"><div class="lbl">Profit Factor / Avg R</div><div class="val">{m.profit_factor:.2f} / {m.avg_r:+.2f}R</div></div>
  <div class="kpi"><div class="lbl">Expectancy</div><div class="val">${m.expectancy_usd:+.2f}/trade</div></div>
  <div class="kpi"><div class="lbl">Max Drawdown</div><div class="val">{m.max_drawdown_pct:.2f}%</div></div>
  <div class="kpi"><div class="lbl">Sharpe / Sortino</div><div class="val">{m.sharpe_ratio:.2f} / {m.sortino_ratio:.2f}</div></div>
  <div class="kpi"><div class="lbl">Max Losing Streak / Fees</div><div class="val">{m.longest_losing_streak} / ${m.total_fees_usd:,.2f}</div></div>
</div>
<div class="card">{eq_chart}</div>
{mc_html}
<div class="card">
  <h2>Per-Asset Breakdown</h2>
  <table><tr><th>Symbol</th><th>Trades</th><th>Win Rate</th><th>Net PnL</th><th>Avg R</th><th>Profit Factor</th></tr>{asset_rows}</table>
</div>
<div class="card">
  <h2>Per-Zone-Pattern Breakdown</h2>
  <table><tr><th>Pattern</th><th>Trades</th><th>Win Rate</th><th>Net PnL</th><th>Avg R</th><th>Profit Factor</th></tr>{zone_rows}</table>
</div>
<div class="card">
  <h2>Trade Charts (Sample Setups with S&amp;D Zones, Entry, SL, TP1/TP2)</h2>
  {sample_charts}
</div>
<div class="card">
  <h2>Trade Log (Latest 100)</h2>
  <table>
    <tr><th>ID</th><th>Symbol</th><th>Dir</th><th>Zone</th><th>Opened</th><th>Closed</th><th>Entry</th><th>SL</th><th>TP2</th><th>Size</th><th>Net PnL</th><th>R</th><th>Exit</th></tr>
    {trade_rows}
  </table>
</div>
</body>
</html>
"""
    out_file.write_text(html, encoding="utf-8")
    return out_file
