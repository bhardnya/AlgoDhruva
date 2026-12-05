"""Event-driven backtester executing the exact live Strategy + RiskEngine code."""

from __future__ import annotations

import math
from dataclasses import dataclass

import pandas as pd

from delta_autopilot.backtest.metrics import BacktestMetrics, compute_backtest_metrics
from delta_autopilot.backtest.sim_broker import (
    ClosedSimTrade,
    PendingSimOrder,
    SimPosition,
    apply_slippage,
    calc_fee,
    process_bar_for_position,
    to_position_record,
)
from delta_autopilot.config.schema import AppConfig
from delta_autopilot.exchange.base import ProductSpec
from delta_autopilot.risk.engine import RiskEngine
from delta_autopilot.strategy.entry import generate_signals_for_symbol
from delta_autopilot.strategy.indicators import compute_indicators, ema


@dataclass
class BacktestResult:
    metrics: BacktestMetrics
    trades: list[ClosedSimTrade]
    equity_curve: list[tuple[int, float]]
    drawdown_curve: list[tuple[int, float]]


def run_backtest(
    cfg: AppConfig,
    candles_4h: dict[str, pd.DataFrame],
    products: dict[str, ProductSpec],
    candles_1d: dict[str, pd.DataFrame] | None = None,
    candles_ltf: dict[str, pd.DataFrame] | None = None,
    initial_equity_override: float | None = None,
) -> BacktestResult:
    """Run zero-lookahead event-driven simulation across all configured symbols."""
    init_eq = initial_equity_override if initial_equity_override is not None else cfg.backtest.initial_equity_usd
    bt_cfg = cfg.backtest
    risk_engine = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=init_eq)

    # Precompute causal indicators per symbol once upfront (strictly backward-looking).
    ind_4h: dict[str, pd.DataFrame] = {}
    ind_1d: dict[str, pd.DataFrame] = {}
    sorted_ltf: dict[str, pd.DataFrame] = {}
    runner_emas: dict[str, pd.Series] = {}
    all_ts: set[int] = set()

    for sym, df in candles_4h.items():
        if df.empty:
            continue
        sorted_df = df.sort_values("timestamp").reset_index(drop=True)
        ind_4h[sym] = compute_indicators(sorted_df, cfg.filters, cfg.zones)
        runner_emas[sym] = ema(sorted_df["close"], cfg.entry_exit.runner_ema_period)
        all_ts.update(int(x) for x in sorted_df["timestamp"].tolist())

    if candles_1d:
        for sym, df1d in candles_1d.items():
            if not df1d.empty:
                ind_1d[sym] = compute_indicators(df1d.sort_values("timestamp").reset_index(drop=True), cfg.filters, cfg.zones)
    if candles_ltf:
        for sym, dfltf in candles_ltf.items():
            if not dfltf.empty:
                sorted_ltf[sym] = dfltf.sort_values("timestamp").reset_index(drop=True)

    timeline = sorted(all_ts)
    if not timeline:
        metrics = compute_backtest_metrics(init_eq, [], [])
        return BacktestResult(metrics, [], [], [])

    # Timestamp -> row index mapping per symbol for O(1) lookup
    ts_to_idx: dict[str, dict[int, int]] = {
        sym: {int(ts): idx for idx, ts in enumerate(df["timestamp"].tolist())}
        for sym, df in ind_4h.items()
    }

    pending_orders: dict[str, PendingSimOrder] = {}
    open_positions: dict[str, SimPosition] = {}
    closed_trades: list[ClosedSimTrade] = []
    equity_curve: list[tuple[int, float]] = []
    htf_cache: dict[str, tuple[int, str, list]] = {}

    realized_balance = init_eq
    warmup_bars = max(40, cfg.filters.ema_slow_period + 5)
    zone_lookback = max(120, cfg.zones.stale_max_bars + 30)

    for step_idx, bar_ts in enumerate(timeline):
        # 1. Update open positions & pending orders on bar_ts
        for sym in list(open_positions.keys()):
            if bar_ts not in ts_to_idx.get(sym, {}):
                continue
            r_idx = ts_to_idx[sym][bar_ts]
            row = ind_4h[sym].iloc[r_idx]
            pos = open_positions[sym]
            atr_val = float(row["atr"]) if pd.notna(row["atr"]) else 0.0
            r_ema_val = float(runner_emas[sym].iloc[r_idx]) if pd.notna(runner_emas[sym].iloc[r_idx]) else None

            prev_realized = pos.realized_pnl
            closed = process_bar_for_position(
                pos=pos,
                bar_high=float(row["high"]),
                bar_low=float(row["low"]),
                bar_close=float(row["close"]),
                bar_ts=bar_ts,
                atr_val=atr_val,
                runner_ema=r_ema_val,
                bt_cfg=bt_cfg,
                entry_cfg=cfg.entry_exit,
            )
            realized_balance += (pos.realized_pnl - prev_realized)

            if closed is not None:
                closed_trades.append(closed)
                del open_positions[sym]
                risk_engine.state.record_trade_outcome(closed.net_pnl, bar_ts, cfg.risk)

        # 2. Check pending limit orders for fill or expiry/invalidation
        for sym in list(pending_orders.keys()):
            if sym in open_positions or bar_ts not in ts_to_idx.get(sym, {}):
                continue
            r_idx = ts_to_idx[sym][bar_ts]
            row = ind_4h[sym].iloc[r_idx]
            pend = pending_orders[sym]
            sig = pend.signal
            b_high, b_low, b_close = float(row["high"]), float(row["low"]), float(row["close"])

            # Expire or invalidate if zone broken / trend flipped
            expired = r_idx >= pend.expires_bar_idx
            zone_broken = (b_close < pend.zone_distal) if sig.direction == "long" else (b_close > pend.zone_distal)
            if expired or zone_broken:
                del pending_orders[sym]
                continue

            # Fill if price touches limit price
            touched = (b_low <= sig.entry_price <= b_high) or (
                sig.direction == "long" and b_low <= sig.entry_price
            ) or (sig.direction == "short" and b_high >= sig.entry_price)

            if touched:
                fill_qty = max(1, math.floor(pend.sizing.size * bt_cfg.partial_fill_ratio))
                fill_px = sig.entry_price
                if sig.entry_mode == "confirmation":
                    side = "buy" if sig.direction == "long" else "sell"
                    fill_px = apply_slippage(sig.entry_price, side, bt_cfg.slippage_bps)
                    entry_fee = calc_fee(fill_px, fill_qty, pend.product.contract_value, bt_cfg.taker_fee_rate)
                else:
                    entry_fee = calc_fee(fill_px, fill_qty, pend.product.contract_value, bt_cfg.maker_fee_rate)

                realized_balance -= entry_fee
                from delta_autopilot.risk.sizing import compute_tp_split

                tp1_q, tp2_q, run_q = compute_tp_split(fill_qty, cfg.entry_exit)
                pos = SimPosition(
                    trade_id=f"bt_{sym}_{bar_ts}_{len(closed_trades)+1}",
                    symbol=sym,
                    direction=sig.direction,
                    product=pend.product,
                    entry_price=fill_px,
                    initial_size=fill_qty,
                    remaining_size=fill_qty,
                    leverage=pend.sizing.leverage,
                    margin_used=(fill_qty * fill_px * pend.product.contract_value) / pend.sizing.leverage,
                    sl_price=sig.stop_loss,
                    initial_sl_price=sig.stop_loss,
                    tp1_price=sig.tp1_price,
                    tp2_price=sig.tp2_price,
                    tp1_qty=tp1_q,
                    tp2_qty=tp2_q,
                    runner_qty=run_q,
                    realized_pnl=-entry_fee,
                    fees_paid=entry_fee,
                    zone_id=sig.zone_id,
                    zone_pattern=sig.zone_pattern,
                    zone_score=sig.zone_score,
                    zone_proximal=pend.zone_proximal,
                    zone_distal=pend.zone_distal,
                    opened_ts=bar_ts,
                    opened_bar_idx=r_idx,
                    highest_since_entry=b_high,
                    lowest_since_entry=b_low,
                )
                open_positions[sym] = pos
                del pending_orders[sym]

        # 3. Sync mark-to-market equity & RiskEngine state
        unrealized_total = 0.0
        pos_records = []
        used_margin = 0.0
        for sym, pos in open_positions.items():
            if bar_ts in ts_to_idx.get(sym, {}):
                mark_px = float(ind_4h[sym].iloc[ts_to_idx[sym][bar_ts]]["close"])
            else:
                mark_px = pos.entry_price
            rec = to_position_record(pos, mark_px)
            pos_records.append(rec)
            unrealized_total += rec.unrealized_pnl
            used_margin += pos.margin_used

        total_equity = realized_balance + unrealized_total
        risk_engine.state.equity = total_equity
        risk_engine.state.available_margin = max(0.0, total_equity - used_margin)
        risk_engine.state.open_positions = pos_records
        risk_engine.state.sync_period(bar_ts)
        equity_curve.append((bar_ts, round(total_equity, 4)))

        # 4. Strategy evaluation on closed bars (strictly up to r_idx, zero lookahead)
        if step_idx < warmup_bars:
            continue

        candidate_signals = []
        zone_lookup = {}
        for sym in cfg.trading.symbols:
            if sym in open_positions or sym in pending_orders:
                continue
            if bar_ts not in ts_to_idx.get(sym, {}):
                continue
            r_idx = ts_to_idx[sym][bar_ts]
            if r_idx < warmup_bars:
                continue

            # Lookback window keeps runtime fast and zero-lookahead.
            w_start = max(0, r_idx - zone_lookback)
            df_4h_slice = ind_4h[sym].iloc[w_start : r_idx + 1]

            cached_htf = ("neutral", [])
            if sym in ind_1d:
                df_1d_full = ind_1d[sym]
                # Only 1D bars that fully closed by bar_ts + 4h
                df_1d_slice = df_1d_full[(df_1d_full["timestamp"] + 86400) <= (bar_ts + 14400)].tail(120)
                if not df_1d_slice.empty:
                    last_1d_ts = int(df_1d_slice["timestamp"].iloc[-1])
                    prev_entry = htf_cache.get(sym)
                    if prev_entry and prev_entry[0] == last_1d_ts:
                        cached_htf = (prev_entry[1], prev_entry[2])
                    else:
                        from delta_autopilot.strategy.indicators import compute_htf_bias
                        from delta_autopilot.strategy.zones import detect_zones

                        bias = compute_htf_bias(df_1d_slice, cfg.filters.htf_ema_period)
                        hz = detect_zones(df_1d_slice, sym, "1d", cfg.zones)
                        htf_cache[sym] = (last_1d_ts, bias, hz)
                        cached_htf = (bias, hz)

            df_ltf_slice = None
            if sym in sorted_ltf:
                df_ltf_full = sorted_ltf[sym]
                df_ltf_slice = df_ltf_full[df_ltf_full["timestamp"] <= bar_ts].tail(60)

            sigs, zones = generate_signals_for_symbol(
                symbol=sym,
                df_4h_closed=df_4h_slice,
                df_1d_closed=None,
                df_ltf_closed=df_ltf_slice,
                zone_cfg=cfg.zones,
                filter_cfg=cfg.filters,
                entry_cfg=cfg.entry_exit,
                funding_rate=bt_cfg.funding_rate_8h,
                precomputed_4h=True,
                cached_htf=cached_htf,
            )
            for z in zones:
                zone_lookup[z.zone_id] = z
            candidate_signals.extend(sigs)

        candidate_signals.sort(key=lambda s: (s.zone_score, s.rr_ratio), reverse=True)
        for sig in candidate_signals:
            if sig.symbol in open_positions or sig.symbol in pending_orders:
                continue
            prod = products.get(sig.symbol)
            if prod is None:
                continue
            dec = risk_engine.evaluate_signal(sig, prod, now_ts=bar_ts)
            if not dec.approved or dec.sizing is None:
                continue

            r_idx = ts_to_idx[sig.symbol][bar_ts]
            z_obj = zone_lookup.get(sig.zone_id)
            pending_orders[sig.symbol] = PendingSimOrder(
                signal=sig,
                sizing=dec.sizing,
                product=prod,
                placed_bar_idx=r_idx,
                expires_bar_idx=r_idx + sig.order_expiry_candles,
                zone_proximal=z_obj.proximal if z_obj else sig.entry_price,
                zone_distal=z_obj.distal if z_obj else sig.stop_loss,
            )
            # Reserve margin in risk_engine state so concurrent approvals respect limits.
            risk_engine.state.available_margin = max(0.0, risk_engine.state.available_margin - dec.sizing.required_margin_usd)

    # Compute drawdown curve
    dd_curve: list[tuple[int, float]] = []
    peak = init_eq
    for ts, eq in equity_curve:
        peak = max(peak, eq)
        dd_pct = ((peak - eq) / peak * 100.0) if peak > 0 else 0.0
        dd_curve.append((ts, round(dd_pct, 3)))

    metrics = compute_backtest_metrics(init_eq, equity_curve, closed_trades)
    return BacktestResult(
        metrics=metrics,
        trades=closed_trades,
        equity_curve=equity_curve,
        drawdown_curve=dd_curve,
    )
