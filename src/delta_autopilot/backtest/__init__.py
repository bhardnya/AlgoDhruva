"""Event-driven backtesting, optimization, Monte Carlo, and HTML reporting."""

from delta_autopilot.backtest.engine import BacktestResult, run_backtest
from delta_autopilot.backtest.metrics import BacktestMetrics, compute_backtest_metrics
from delta_autopilot.backtest.monte_carlo import MonteCarloResult, run_monte_carlo
from delta_autopilot.backtest.optimizer import WalkForwardFoldResult, run_walk_forward_optimization
from delta_autopilot.backtest.report import export_html_report
from delta_autopilot.backtest.sim_broker import ClosedSimTrade

__all__ = [
    "BacktestMetrics",
    "BacktestResult",
    "ClosedSimTrade",
    "MonteCarloResult",
    "WalkForwardFoldResult",
    "compute_backtest_metrics",
    "export_html_report",
    "run_backtest",
    "run_monte_carlo",
    "run_walk_forward_optimization",
]
