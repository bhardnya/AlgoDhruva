"""Performance metrics computation for backtest results."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np

from delta_autopilot.backtest.sim_broker import ClosedSimTrade


@dataclass
class BacktestMetrics:
    initial_equity: float
    final_equity: float
    total_return_pct: float
    cagr_pct: float
    total_trades: int
    win_rate_pct: float
    profit_factor: float
    expectancy_usd: float
    avg_r: float
    max_drawdown_pct: float
    sharpe_ratio: float
    sortino_ratio: float
    longest_losing_streak: int
    total_fees_usd: float
    total_funding_usd: float
    per_asset: dict[str, dict[str, Any]]
    per_zone_type: dict[str, dict[str, Any]]


def _breakdown(trades: list[ClosedSimTrade], key_fn) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[ClosedSimTrade]] = {}
    for t in trades:
        k = key_fn(t)
        groups.setdefault(k, []).append(t)

    summary: dict[str, dict[str, Any]] = {}
    for k, items in groups.items():
        wins = [t for t in items if t.net_pnl > 0]
        losses = [t for t in items if t.net_pnl <= 0]
        gross_win = sum(t.net_pnl for t in wins)
        gross_loss = abs(sum(t.net_pnl for t in losses))
        summary[k] = {
            "trades": len(items),
            "win_rate_pct": round(len(wins) / len(items) * 100.0, 2),
            "net_pnl": round(sum(t.net_pnl for t in items), 2),
            "avg_r": round(float(np.mean([t.r_multiple for t in items])), 3),
            "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0),
        }
    return summary


def compute_backtest_metrics(
    initial_equity: float,
    equity_curve: list[tuple[int, float]],
    trades: list[ClosedSimTrade],
) -> BacktestMetrics:
    final_equity = equity_curve[-1][1] if equity_curve else initial_equity
    total_return_pct = ((final_equity - initial_equity) / max(initial_equity, 1e-9)) * 100.0

    # CAGR
    cagr_pct = 0.0
    if len(equity_curve) >= 2:
        elapsed_years = max((equity_curve[-1][0] - equity_curve[0][0]) / (365.25 * 86400.0), 1e-4)
        if final_equity > 0 and initial_equity > 0:
            cagr_pct = ((final_equity / initial_equity) ** (1.0 / elapsed_years) - 1.0) * 100.0

    # Max Drawdown from equity curve
    max_dd_pct = 0.0
    if equity_curve:
        eq_vals = np.array([e[1] for e in equity_curve], dtype=float)
        peaks = np.maximum.accumulate(eq_vals)
        dds = np.where(peaks > 0, (peaks - eq_vals) / peaks * 100.0, 0.0)
        max_dd_pct = float(dds.max()) if len(dds) else 0.0

    # Sharpe & Sortino (4h bars -> 6 * 365 = 2190 periods/year)
    sharpe = 0.0
    sortino = 0.0
    if len(equity_curve) >= 5:
        eq_vals = np.array([e[1] for e in equity_curve], dtype=float)
        rets = np.diff(eq_vals) / np.where(eq_vals[:-1] > 0, eq_vals[:-1], 1.0)
        std = float(np.std(rets, ddof=1))
        mean = float(np.mean(rets))
        ann = math.sqrt(2190.0)
        if std > 1e-12:
            sharpe = (mean / std) * ann
        downside = rets[rets < 0]
        down_std = float(np.std(downside, ddof=1)) if len(downside) > 1 else 0.0
        if down_std > 1e-12:
            sortino = (mean / down_std) * ann

    total_trades = len(trades)
    if total_trades == 0:
        return BacktestMetrics(
            initial_equity=round(initial_equity, 2),
            final_equity=round(final_equity, 2),
            total_return_pct=round(total_return_pct, 2),
            cagr_pct=round(cagr_pct, 2),
            total_trades=0,
            win_rate_pct=0.0,
            profit_factor=0.0,
            expectancy_usd=0.0,
            avg_r=0.0,
            max_drawdown_pct=round(max_dd_pct, 2),
            sharpe_ratio=round(sharpe, 3),
            sortino_ratio=round(sortino, 3),
            longest_losing_streak=0,
            total_fees_usd=0.0,
            total_funding_usd=0.0,
            per_asset={},
            per_zone_type={},
        )

    wins = [t for t in trades if t.net_pnl > 0]
    losses = [t for t in trades if t.net_pnl <= 0]
    gross_win = sum(t.net_pnl for t in wins)
    gross_loss = abs(sum(t.net_pnl for t in losses))
    pf = (gross_win / gross_loss) if gross_loss > 0 else (99.0 if gross_win > 0 else 0.0)

    win_rate = len(wins) / total_trades * 100.0
    expectancy = sum(t.net_pnl for t in trades) / total_trades
    avg_r = float(np.mean([t.r_multiple for t in trades]))

    longest_streak = 0
    curr_streak = 0
    for t in trades:
        if t.net_pnl <= 0:
            curr_streak += 1
            longest_streak = max(longest_streak, curr_streak)
        else:
            curr_streak = 0

    return BacktestMetrics(
        initial_equity=round(initial_equity, 2),
        final_equity=round(final_equity, 2),
        total_return_pct=round(total_return_pct, 2),
        cagr_pct=round(cagr_pct, 2),
        total_trades=total_trades,
        win_rate_pct=round(win_rate, 2),
        profit_factor=round(pf, 3),
        expectancy_usd=round(expectancy, 4),
        avg_r=round(avg_r, 3),
        max_drawdown_pct=round(max_dd_pct, 2),
        sharpe_ratio=round(sharpe, 3),
        sortino_ratio=round(sortino, 3),
        longest_losing_streak=longest_streak,
        total_fees_usd=round(sum(t.fees_paid for t in trades), 2),
        total_funding_usd=round(sum(t.funding_paid for t in trades), 2),
        per_asset=_breakdown(trades, lambda t: t.symbol),
        per_zone_type=_breakdown(trades, lambda t: t.zone_pattern),
    )
