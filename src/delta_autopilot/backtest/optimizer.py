"""Walk-forward parameter optimization using Optuna with out-of-sample validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import optuna
import pandas as pd

from delta_autopilot.backtest.engine import BacktestResult, run_backtest
from delta_autopilot.config.schema import AppConfig
from delta_autopilot.exchange.base import ProductSpec

optuna.logging.set_verbosity(optuna.logging.WARNING)


@dataclass
class WalkForwardFoldResult:
    fold: int
    best_params: dict[str, Any]
    in_sample_return_pct: float
    out_of_sample_return_pct: float
    out_of_sample_pf: float
    out_of_sample_trades: int


def run_walk_forward_optimization(
    cfg: AppConfig,
    candles_4h: dict[str, pd.DataFrame],
    products: dict[str, ProductSpec],
    candles_1d: dict[str, pd.DataFrame] | None = None,
    n_folds: int = 3,
    n_trials: int = 12,
) -> list[WalkForwardFoldResult]:
    """Perform rolling in-sample Optuna tuning + out-of-sample validation across folds."""
    all_ts = sorted({int(ts) for df in candles_4h.values() if not df.empty for ts in df["timestamp"].tolist()})
    if len(all_ts) < 300:
        return []

    fold_size = len(all_ts) // (n_folds + 1)
    results: list[WalkForwardFoldResult] = []

    for fold in range(n_folds):
        train_end_ts = all_ts[(fold + 1) * fold_size]
        test_end_idx = min(len(all_ts) - 1, (fold + 2) * fold_size)
        test_end_ts = all_ts[test_end_idx]

        train_4h = {s: df[df["timestamp"] <= train_end_ts].copy() for s, df in candles_4h.items()}
        test_4h = {s: df[(df["timestamp"] > train_end_ts - 86400 * 40) & (df["timestamp"] <= test_end_ts)].copy() for s, df in candles_4h.items()}

        def objective(trial: optuna.Trial) -> float:
            trial_cfg = cfg.model_copy(deep=True)
            trial_cfg.zones.min_score_threshold = trial.suggest_float("min_score_threshold", 55.0, 80.0, step=5.0)
            trial_cfg.zones.impulse_min_body_atr = trial.suggest_float("impulse_min_body_atr", 1.3, 2.2, step=0.1)
            trial_cfg.entry_exit.sl_atr_buffer = trial.suggest_float("sl_atr_buffer", 0.1, 0.35, step=0.05)
            trial_cfg.entry_exit.tp2_r = trial.suggest_float("tp2_r", 2.0, 3.0, step=0.5)

            res = run_backtest(trial_cfg, train_4h, products, candles_1d=candles_1d)
            if res.metrics.total_trades < 5:
                return -10.0
            # Objective balances Sharpe and drawdown penalty.
            return res.metrics.sharpe_ratio - (res.metrics.max_drawdown_pct / 50.0)

        study = optuna.create_study(direction="maximize", sampler=optuna.samplers.TPESampler(seed=42 + fold))
        study.optimize(objective, n_trials=n_trials)

        best = study.best_params
        opt_cfg = cfg.model_copy(deep=True)
        opt_cfg.zones.min_score_threshold = float(best["min_score_threshold"])
        opt_cfg.zones.impulse_min_body_atr = float(best["impulse_min_body_atr"])
        opt_cfg.entry_exit.sl_atr_buffer = float(best["sl_atr_buffer"])
        opt_cfg.entry_exit.tp2_r = float(best["tp2_r"])

        is_res: BacktestResult = run_backtest(opt_cfg, train_4h, products, candles_1d=candles_1d)
        oos_res: BacktestResult = run_backtest(opt_cfg, test_4h, products, candles_1d=candles_1d)
        results.append(
            WalkForwardFoldResult(
                fold=fold + 1,
                best_params=best,
                in_sample_return_pct=is_res.metrics.total_return_pct,
                out_of_sample_return_pct=oos_res.metrics.total_return_pct,
                out_of_sample_pf=oos_res.metrics.profit_factor,
                out_of_sample_trades=oos_res.metrics.total_trades,
            )
        )

    return results
