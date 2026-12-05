"""Monte Carlo trade-sequence resampling for drawdown & return stress testing."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from delta_autopilot.backtest.sim_broker import ClosedSimTrade


@dataclass(frozen=True)
class MonteCarloResult:
    runs: int
    median_final_equity: float
    p5_final_equity: float
    p95_final_equity: float
    median_max_dd_pct: float
    p95_max_dd_pct: float
    p99_max_dd_pct: float
    ruin_probability_pct: float
    sample_paths: list[list[float]]


def run_monte_carlo(
    trades: list[ClosedSimTrade],
    initial_equity: float,
    runs: int = 500,
    seed: int = 42,
) -> MonteCarloResult:
    """Bootstrap-resample trade return percentages across `runs` sequences."""
    if not trades:
        return MonteCarloResult(runs, initial_equity, initial_equity, initial_equity, 0.0, 0.0, 0.0, 0.0, [])

    rng = np.random.default_rng(seed)
    pnls = np.array([t.net_pnl for t in trades], dtype=float)
    n_trades = len(pnls)

    final_equities = np.empty(runs, dtype=float)
    max_dds = np.empty(runs, dtype=float)
    ruins = 0
    sample_paths: list[list[float]] = []

    for r in range(runs):
        sampled = rng.choice(pnls, size=n_trades, replace=True)
        path = np.empty(n_trades + 1, dtype=float)
        path[0] = initial_equity
        peak = initial_equity
        max_dd = 0.0
        for idx, pnl in enumerate(sampled, start=1):
            next_eq = max(0.0, path[idx - 1] + pnl)
            path[idx] = next_eq
            peak = max(peak, next_eq)
            if peak > 0:
                max_dd = max(max_dd, (peak - next_eq) / peak * 100.0)

        final_equities[r] = path[-1]
        max_dds[r] = max_dd
        if path[-1] <= initial_equity * 0.25:
            ruins += 1
        if r < 25:
            sample_paths.append([round(float(x), 2) for x in path])

    return MonteCarloResult(
        runs=runs,
        median_final_equity=round(float(np.median(final_equities)), 2),
        p5_final_equity=round(float(np.percentile(final_equities, 5)), 2),
        p95_final_equity=round(float(np.percentile(final_equities, 95)), 2),
        median_max_dd_pct=round(float(np.median(max_dds)), 2),
        p95_max_dd_pct=round(float(np.percentile(max_dds, 95)), 2),
        p99_max_dd_pct=round(float(np.percentile(max_dds, 99)), 2),
        ruin_probability_pct=round(ruins / runs * 100.0, 2),
        sample_paths=sample_paths,
    )
