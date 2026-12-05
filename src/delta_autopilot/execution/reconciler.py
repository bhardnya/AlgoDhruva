"""Startup state reconciliation between local SQLite DB and live exchange state."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

from delta_autopilot.data.db import Database
from delta_autopilot.data.models import OrderRow, TradeRow
from delta_autopilot.exchange.base import (
    ExchangeClient,
    OrderRequest,
    OrderSide,
    OrderType,
    ProductSpec,
    StopOrderType,
)
from delta_autopilot.exchange.rest_client import make_client_order_id, round_to_tick
from delta_autopilot.risk.engine import RiskEngine

logger = logging.getLogger("delta_autopilot.execution.reconciler")


@dataclass
class ReconciliationSummary:
    recovered_positions: int
    closed_offline_trades: int
    synced_orders: int
    emergency_sls_placed: int


async def reconcile_startup_state(
    exchange: ExchangeClient,
    db: Database,
    risk_engine: RiskEngine,
    products: dict[str, ProductSpec],
    fallback_sl_pct: float = 0.02,
) -> ReconciliationSummary:
    """Reconcile balances, open positions, and open orders after crash or restart."""
    balances = await exchange.fetch_balances()
    usd_bal = next((b for b in balances if b.asset_symbol.upper() in {"USD", "USDT", "USDC"}), None)
    if usd_bal is not None:
        risk_engine.state.equity = usd_bal.balance
        risk_engine.state.available_margin = usd_bal.available_balance

    live_positions = await exchange.fetch_positions()
    live_orders = await exchange.fetch_open_orders()
    risk_engine.state.open_positions = live_positions

    local_trades = db.list_open_trades()
    local_by_sym = {t.symbol: t for t in local_trades}
    live_by_sym = {p.product_symbol: p for p in live_positions if p.size != 0}

    recovered = 0
    closed_offline = 0
    emergency_sls = 0

    # 1. Recover exchange positions missing from local DB & enforce exchange-side SL.
    for sym, pos in live_by_sym.items():
        direction = "long" if pos.size > 0 else "short"
        abs_size = abs(pos.size)
        if sym not in local_by_sym:
            recovered += 1
            default_sl = pos.entry_price * (1.0 - fallback_sl_pct if direction == "long" else 1.0 + fallback_sl_pct)
            tr = TradeRow(
                trade_id=f"rec_{sym}_{uuid.uuid4().hex[:8]}",
                symbol=sym,
                direction=direction,
                entry_price=pos.entry_price,
                size=abs_size,
                remaining_size=abs_size,
                leverage=pos.leverage,
                sl_price=default_sl,
                tp1_price=pos.entry_price * (1.0 + fallback_sl_pct if direction == "long" else 1.0 - fallback_sl_pct),
                tp2_price=pos.entry_price * (1.0 + 2 * fallback_sl_pct if direction == "long" else 1.0 - 2 * fallback_sl_pct),
                status="open",
                zone_pattern="RECOVERED",
            )
            db.save_trade(tr)
            db.log_audit(
                "reconcile_recovered_position",
                f"Recovered orphaned exchange position {sym} size={pos.size} @ {pos.entry_price}",
                symbol=sym,
            )
            local_by_sym[sym] = tr
        else:
            tr = local_by_sym[sym]
            if tr.remaining_size != abs_size:
                tr.remaining_size = abs_size
                db.save_trade(tr)

        # Ensure protective exchange-side SL exists for every live position!
        has_sl = any(
            o.product_symbol == sym and o.reduce_only and o.stop_order_type == StopOrderType.STOP_LOSS.value
            for o in live_orders
        )
        if not has_sl and sym in products:
            prod = products[sym]
            sl_px = round_to_tick(local_by_sym[sym].sl_price, prod.tick_size)
            close_side = OrderSide.SELL if direction == "long" else OrderSide.BUY
            coid = make_client_order_id("recsl")
            await exchange.place_order(
                OrderRequest(
                    product_id=prod.product_id,
                    product_symbol=sym,
                    side=close_side,
                    size=abs_size,
                    order_type=OrderType.MARKET,
                    stop_price=sl_px,
                    stop_order_type=StopOrderType.STOP_LOSS,
                    reduce_only=True,
                    client_order_id=coid,
                )
            )
            emergency_sls += 1
            logger.warning("Placed missing protective SL for recovered position %s @ %s", sym, sl_px)

    # 2. Mark local trades closed if no longer open on exchange.
    now = datetime.now(timezone.utc)
    for sym, tr in local_by_sym.items():
        if sym not in live_by_sym:
            tr.status = "closed"
            tr.remaining_size = 0
            tr.closed_at = now
            db.save_trade(tr)
            closed_offline += 1
            db.log_audit("reconcile_closed_offline", f"Marked {sym} closed (not open on exchange)", symbol=sym)

    # 3. Sync open orders into DB.
    synced_orders = 0
    live_ids = {o.order_id for o in live_orders}
    for lo in db.list_open_orders():
        if lo.exchange_order_id is not None and lo.exchange_order_id not in live_ids:
            lo.state = "closed"
            db.save_order(lo)

    for eo in live_orders:
        coid = eo.client_order_id or f"ex_{eo.order_id}"
        db.save_order(
            OrderRow(
                client_order_id=coid,
                exchange_order_id=eo.order_id,
                symbol=eo.product_symbol,
                product_id=eo.product_id,
                side=eo.side,
                size=eo.size,
                unfilled_size=eo.unfilled_size,
                order_type=eo.order_type,
                role="reconciled",
                state=eo.state,
                limit_price=eo.limit_price,
                stop_price=eo.stop_price,
                avg_fill_price=eo.avg_fill_price,
                reduce_only=eo.reduce_only,
            )
        )
        synced_orders += 1

    return ReconciliationSummary(
        recovered_positions=recovered,
        closed_offline_trades=closed_offline,
        synced_orders=synced_orders,
        emergency_sls_placed=emergency_sls,
    )
