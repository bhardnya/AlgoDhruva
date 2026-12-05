"""Order execution manager: idempotent orders, mandatory exchange SL, TP1/TP2/runner lifecycle."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone

from delta_autopilot.config.schema import AppConfig
from delta_autopilot.data.db import Database
from delta_autopilot.data.models import OrderRow, TradeRow
from delta_autopilot.exchange.base import (
    ExchangeClient,
    OrderRecord,
    OrderRequest,
    OrderSide,
    OrderType,
    ProductSpec,
    StopOrderType,
)
from delta_autopilot.exchange.rest_client import make_client_order_id, round_to_tick
from delta_autopilot.risk.engine import RiskDecision, RiskEngine
from delta_autopilot.strategy.entry import TradeSignal

logger = logging.getLogger("delta_autopilot.execution.order_manager")


class OrderManager:
    """Executes risk-approved signals and manages SL, TP1/TP2, trailing stops, and kill switch."""

    def __init__(
        self,
        exchange: ExchangeClient,
        db: Database,
        risk_engine: RiskEngine,
        cfg: AppConfig,
    ) -> None:
        self.exchange = exchange
        self.db = db
        self.risk_engine = risk_engine
        self.cfg = cfg

    async def submit_entry(
        self,
        signal: TradeSignal,
        decision: RiskDecision,
        product: ProductSpec,
    ) -> TradeRow | None:
        """Place entry order with leverage setup and mandatory exchange-side stop-loss."""
        if not decision.approved or decision.sizing is None:
            logger.info("Signal %s vetoed by RiskEngine: %s", signal.signal_id, decision.veto_reason)
            return None
        if self.risk_engine.state.kill_switch_active:
            logger.warning("Refusing entry %s: kill switch is active", signal.signal_id)
            return None

        sizing = decision.sizing
        await self.exchange.set_leverage(product.product_id, sizing.leverage)

        side = OrderSide.BUY if signal.direction == "long" else OrderSide.SELL
        order_type = OrderType.LIMIT if signal.entry_mode == "limit_proximal" else OrderType.MARKET
        entry_px_str = round_to_tick(signal.entry_price, product.tick_size)
        sl_px_str = round_to_tick(signal.stop_loss, product.tick_size)
        tp1_px_str = round_to_tick(signal.tp1_price, product.tick_size)
        tp2_px_str = round_to_tick(signal.tp2_price, product.tick_size)

        coid = make_client_order_id("ent")
        req = OrderRequest(
            product_id=product.product_id,
            product_symbol=signal.symbol,
            side=side,
            size=sizing.size,
            order_type=order_type,
            limit_price=entry_px_str if order_type == OrderType.LIMIT else None,
            time_in_force="gtc" if order_type == OrderType.LIMIT else "ioc",
            post_only=self.cfg.entry_exit.post_only_limit_entry if order_type == OrderType.LIMIT else False,
            client_order_id=coid,
            bracket_stop_loss_price=sl_px_str,
            bracket_stop_trigger_method="mark_price",
        )

        rec = await self.exchange.place_order(req)
        trade_id = f"trd_{signal.symbol}_{uuid.uuid4().hex[:10]}"

        self.db.save_order(
            OrderRow(
                client_order_id=rec.client_order_id or coid,
                exchange_order_id=rec.order_id,
                trade_id=trade_id,
                symbol=signal.symbol,
                product_id=product.product_id,
                side=side.value,
                size=sizing.size,
                unfilled_size=rec.unfilled_size,
                order_type=order_type.value,
                role="entry",
                state=rec.state,
                limit_price=float(entry_px_str) if order_type == OrderType.LIMIT else None,
                avg_fill_price=rec.avg_fill_price,
                reduce_only=False,
            )
        )

        fill_px = rec.avg_fill_price or float(entry_px_str)
        trade = TradeRow(
            trade_id=trade_id,
            symbol=signal.symbol,
            direction=signal.direction,
            entry_price=fill_px,
            size=sizing.size,
            remaining_size=sizing.size,
            leverage=sizing.leverage,
            sl_price=float(sl_px_str),
            tp1_price=float(tp1_px_str),
            tp2_price=float(tp2_px_str),
            status="pending_entry" if rec.state in {"open", "pending"} and rec.unfilled_size > 0 else "open",
            zone_id=signal.zone_id,
            zone_pattern=signal.zone_pattern,
        )
        self.db.save_trade(trade)
        self.db.log_audit(
            "order_submitted",
            f"Submitted {signal.direction} {sizing.size} {signal.symbol} @ {entry_px_str} SL={sl_px_str}",
            symbol=signal.symbol,
            details={"trade_id": trade_id, "order_id": rec.order_id, "zone_score": signal.zone_score},
        )

        # If entry filled immediately (market or crossing limit), guarantee protective SL & TP orders exist.
        if rec.state in {"filled", "closed"} or rec.unfilled_size == 0:
            await self.ensure_protective_orders(trade, product, sizing.tp1_qty, sizing.tp2_qty)

        return trade

    async def ensure_protective_orders(
        self,
        trade: TradeRow,
        product: ProductSpec,
        tp1_qty: int,
        tp2_qty: int,
    ) -> list[OrderRecord]:
        """Ensure an active position has an exchange-side reduce-only SL + TP1/TP2 orders."""
        open_orders = await self.exchange.fetch_open_orders(product.product_id)
        close_side = OrderSide.SELL if trade.direction == "long" else OrderSide.BUY
        placed: list[OrderRecord] = []

        has_sl = any(
            o.reduce_only and o.stop_order_type == StopOrderType.STOP_LOSS.value
            for o in open_orders
        )
        if not has_sl and trade.remaining_size > 0:
            sl_str = round_to_tick(trade.sl_price, product.tick_size)
            coid = make_client_order_id("sl")
            sl_rec = await self.exchange.place_order(
                OrderRequest(
                    product_id=product.product_id,
                    product_symbol=trade.symbol,
                    side=close_side,
                    size=trade.remaining_size,
                    order_type=OrderType.MARKET,
                    stop_price=sl_str,
                    stop_order_type=StopOrderType.STOP_LOSS,
                    reduce_only=True,
                    client_order_id=coid,
                )
            )
            placed.append(sl_rec)
            self.db.save_order(
                OrderRow(
                    client_order_id=coid,
                    exchange_order_id=sl_rec.order_id,
                    trade_id=trade.trade_id,
                    symbol=trade.symbol,
                    product_id=product.product_id,
                    side=close_side.value,
                    size=trade.remaining_size,
                    unfilled_size=sl_rec.unfilled_size,
                    order_type=OrderType.MARKET.value,
                    role="sl",
                    state=sl_rec.state,
                    stop_price=float(sl_str),
                    reduce_only=True,
                )
            )

        # Place TP1 & TP2 reduce-only limit orders
        if tp1_qty > 0 and not trade.tp1_hit:
            tp1_str = round_to_tick(trade.tp1_price, product.tick_size)
            coid = make_client_order_id("tp1")
            tp1_rec = await self.exchange.place_order(
                OrderRequest(
                    product_id=product.product_id,
                    product_symbol=trade.symbol,
                    side=close_side,
                    size=tp1_qty,
                    order_type=OrderType.LIMIT,
                    limit_price=tp1_str,
                    reduce_only=True,
                    client_order_id=coid,
                )
            )
            placed.append(tp1_rec)
            self.db.save_order(
                OrderRow(
                    client_order_id=coid,
                    exchange_order_id=tp1_rec.order_id,
                    trade_id=trade.trade_id,
                    symbol=trade.symbol,
                    product_id=product.product_id,
                    side=close_side.value,
                    size=tp1_qty,
                    unfilled_size=tp1_rec.unfilled_size,
                    order_type=OrderType.LIMIT.value,
                    role="tp1",
                    state=tp1_rec.state,
                    limit_price=float(tp1_str),
                    reduce_only=True,
                )
            )

        if tp2_qty > 0 and not trade.tp2_hit:
            tp2_str = round_to_tick(trade.tp2_price, product.tick_size)
            coid = make_client_order_id("tp2")
            tp2_rec = await self.exchange.place_order(
                OrderRequest(
                    product_id=product.product_id,
                    product_symbol=trade.symbol,
                    side=close_side,
                    size=tp2_qty,
                    order_type=OrderType.LIMIT,
                    limit_price=tp2_str,
                    reduce_only=True,
                    client_order_id=coid,
                )
            )
            placed.append(tp2_rec)
            self.db.save_order(
                OrderRow(
                    client_order_id=coid,
                    exchange_order_id=tp2_rec.order_id,
                    trade_id=trade.trade_id,
                    symbol=trade.symbol,
                    product_id=product.product_id,
                    side=close_side.value,
                    size=tp2_qty,
                    unfilled_size=tp2_rec.unfilled_size,
                    order_type=OrderType.LIMIT.value,
                    role="tp2",
                    state=tp2_rec.state,
                    limit_price=float(tp2_str),
                    reduce_only=True,
                )
            )

        return placed

    async def move_stop_loss(
        self,
        trade: TradeRow,
        product: ProductSpec,
        new_sl_price: float,
        new_size: int | None = None,
    ) -> None:
        """Update exchange-side stop-loss price/size (e.g. breakeven after TP1 or runner trail)."""
        sl_str = round_to_tick(new_sl_price, product.tick_size)
        open_orders = await self.exchange.fetch_open_orders(product.product_id)
        sl_orders = [
            o for o in open_orders if o.reduce_only and o.stop_order_type == StopOrderType.STOP_LOSS.value
        ]
        target_size = new_size if new_size is not None else trade.remaining_size
        if sl_orders:
            await self.exchange.edit_order(
                order_id=sl_orders[0].order_id,
                product_id=product.product_id,
                size=target_size,
                stop_price=sl_str,
            )
        elif target_size > 0:
            close_side = OrderSide.SELL if trade.direction == "long" else OrderSide.BUY
            await self.exchange.place_order(
                OrderRequest(
                    product_id=product.product_id,
                    product_symbol=trade.symbol,
                    side=close_side,
                    size=target_size,
                    order_type=OrderType.MARKET,
                    stop_price=sl_str,
                    stop_order_type=StopOrderType.STOP_LOSS,
                    reduce_only=True,
                    client_order_id=make_client_order_id("sl"),
                )
            )
        trade.sl_price = float(sl_str)
        trade.remaining_size = target_size
        self.db.save_trade(trade)

    async def cancel_stale_entry(self, order_row: OrderRow, reason: str) -> bool:
        """Cancel pending entry order on zone break, EMA flip, or expiry."""
        if order_row.exchange_order_id is None:
            return False
        ok = await self.exchange.cancel_order(order_row.exchange_order_id, order_row.product_id)
        if ok:
            order_row.state = "cancelled"
            self.db.save_order(order_row)
            self.db.log_audit("order_cancelled", f"Cancelled {order_row.symbol}: {reason}", symbol=order_row.symbol)
        return ok

    async def execute_kill_switch(self, reason: str = "manual_kill_switch", flatten: bool | None = None) -> dict[str, int]:
        """Trigger global kill switch: cancel all orders and optionally flatten all positions."""
        self.risk_engine.trigger_kill_switch(reason)
        should_flatten = self.cfg.risk.kill_switch_flatten_positions if flatten is None else flatten

        cancelled = await self.exchange.cancel_all_orders()
        flattened = 0

        if should_flatten:
            positions = await self.exchange.fetch_positions()
            for pos in positions:
                if pos.size == 0:
                    continue
                close_side = OrderSide.SELL if pos.size > 0 else OrderSide.BUY
                await self.exchange.place_order(
                    OrderRequest(
                        product_id=pos.product_id,
                        product_symbol=pos.product_symbol,
                        side=close_side,
                        size=abs(pos.size),
                        order_type=OrderType.MARKET,
                        reduce_only=True,
                        client_order_id=make_client_order_id("kill"),
                    )
                )
                flattened += 1

        now = datetime.now(timezone.utc)
        for tr in self.db.list_open_trades():
            if should_flatten:
                tr.status = "closed"
                tr.closed_at = now
                self.db.save_trade(tr)

        self.db.log_audit(
            "kill_switch",
            f"Kill switch executed ({reason}): cancelled={cancelled}, flattened={flattened}",
            details={"cancelled": cancelled, "flattened": flattened, "flatten_enabled": should_flatten},
        )
        return {"cancelled_orders": cancelled, "flattened_positions": flattened}
