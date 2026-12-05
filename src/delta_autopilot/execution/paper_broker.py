"""Paper trading broker implementing ExchangeClient over live Delta market data."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from delta_autopilot.config.schema import BacktestConfig
from delta_autopilot.exchange.base import (
    Balance,
    Candle,
    ExchangeClient,
    OrderRecord,
    OrderRequest,
    OrderSide,
    OrderType,
    PositionRecord,
    ProductSpec,
    StopOrderType,
    TickerSnapshot,
)
from delta_autopilot.exchange.rest_client import make_client_order_id

logger = logging.getLogger("delta_autopilot.execution.paper")


class PaperBroker(ExchangeClient):
    """Simulated execution venue backed by live market prices from a read-only market client."""

    def __init__(
        self,
        market_client: ExchangeClient,
        initial_equity: float = 10.0,
        bt_cfg: BacktestConfig | None = None,
    ) -> None:
        self._market = market_client
        self._bt_cfg = bt_cfg or BacktestConfig()
        self._balance = initial_equity
        self._products: dict[str, ProductSpec] = {}
        self._leverage: dict[int, float] = {}
        self._orders: dict[int, OrderRecord] = {}
        self._positions: dict[int, PositionRecord] = {}
        self._next_order_id = 100_000
        self._last_prices: dict[str, float] = {}

    async def fetch_products(
        self, contract_types: str = "perpetual_futures", states: str = "live"
    ) -> dict[str, ProductSpec]:
        self._products = await self._market.fetch_products(contract_types=contract_types, states=states)
        return self._products

    async def fetch_ticker(self, symbol: str) -> TickerSnapshot:
        snap = await self._market.fetch_ticker(symbol)
        self._last_prices[symbol] = snap.last_price
        await self.process_price_update(symbol, snap.last_price, snap.last_price, snap.last_price)
        return snap

    async def fetch_candles(self, symbol: str, resolution: str, start: int, end: int) -> list[Candle]:
        return await self._market.fetch_candles(symbol, resolution, start, end)

    async def fetch_balances(self) -> list[Balance]:
        used_margin = sum(abs(p.margin) for p in self._positions.values() if p.size != 0)
        unrealized = sum(p.unrealized_pnl for p in self._positions.values() if p.size != 0)
        equity = self._balance + unrealized
        return [
            Balance(
                asset_symbol="USD",
                balance=round(equity, 4),
                available_balance=round(max(0.0, equity - used_margin), 4),
                order_margin=0.0,
                position_margin=round(used_margin, 4),
            )
        ]

    async def fetch_positions(self, product_ids: list[int] | None = None) -> list[PositionRecord]:
        out = [p for p in self._positions.values() if p.size != 0]
        if product_ids is not None:
            out = [p for p in out if p.product_id in product_ids]
        return out

    async def fetch_open_orders(self, product_id: int | None = None) -> list[OrderRecord]:
        out = [o for o in self._orders.values() if o.state in {"open", "pending"}]
        if product_id is not None:
            out = [o for o in out if o.product_id == product_id]
        return out

    async def set_leverage(self, product_id: int, leverage: float) -> None:
        self._leverage[product_id] = float(leverage)

    def _get_product(self, symbol: str) -> ProductSpec:
        if symbol in self._products:
            return self._products[symbol]
        return ProductSpec(
            product_id=0,
            symbol=symbol,
            tick_size=0.01,
            contract_value=0.001 if symbol == "BTCUSD" else 0.01,
            contract_unit_currency="",
            quoting_asset="USD",
            settling_asset="USD",
            contract_type="perpetual_futures",
            state="live",
        )

    async def place_order(self, order: OrderRequest) -> OrderRecord:
        oid = self._next_order_id
        self._next_order_id += 1
        coid = order.client_order_id or make_client_order_id("pap")
        limit_px = float(order.limit_price) if order.limit_price is not None else None
        stop_px = float(order.stop_price) if order.stop_price is not None else None

        rec = OrderRecord(
            order_id=oid,
            client_order_id=coid,
            product_id=order.product_id,
            product_symbol=order.product_symbol,
            side=order.side.value,
            size=order.size,
            unfilled_size=order.size,
            order_type=order.order_type.value,
            state="pending" if stop_px is not None else "open",
            limit_price=limit_px,
            stop_price=stop_px,
            avg_fill_price=None,
            reduce_only=order.reduce_only,
            post_only=order.post_only,
            stop_order_type=order.stop_order_type.value if order.stop_order_type else None,
            created_at=datetime.now(timezone.utc),
        )
        self._orders[oid] = rec

        # Immediate fill for non-stop market orders
        if order.order_type == OrderType.MARKET and stop_px is None:
            px = self._last_prices.get(order.product_symbol) or limit_px or 1.0
            slip = px * (self._bt_cfg.slippage_bps / 10_000.0)
            fill_px = px + slip if order.side == OrderSide.BUY else max(1e-9, px - slip)
            self._fill_order(rec, fill_px, is_maker=False)
        return rec

    async def edit_order(
        self,
        order_id: int,
        product_id: int,
        size: int | None = None,
        limit_price: str | None = None,
        stop_price: str | None = None,
    ) -> OrderRecord:
        rec = self._orders[order_id]
        if size is not None:
            rec.size = int(size)
            rec.unfilled_size = int(size)
        if limit_price is not None:
            rec.limit_price = float(limit_price)
        if stop_price is not None:
            rec.stop_price = float(stop_price)
        return rec

    async def cancel_order(self, order_id: int, product_id: int) -> bool:
        rec = self._orders.get(order_id)
        if rec and rec.state in {"open", "pending"}:
            rec.state = "cancelled"
            return True
        return False

    async def cancel_all_orders(self, product_id: int | None = None) -> int:
        cnt = 0
        for rec in self._orders.values():
            if rec.state in {"open", "pending"} and (product_id is None or rec.product_id == product_id):
                rec.state = "cancelled"
                cnt += 1
        return cnt

    async def process_price_update(self, symbol: str, last_price: float, high: float, low: float) -> list[OrderRecord]:
        """Match open/stop paper orders against incoming live price bars or ticks."""
        self._last_prices[symbol] = last_price
        filled: list[OrderRecord] = []

        for rec in list(self._orders.values()):
            if rec.product_symbol != symbol or rec.state not in {"open", "pending"}:
                continue

            if rec.stop_price is not None:
                is_sl = rec.stop_order_type == StopOrderType.STOP_LOSS.value
                # For buy stop (closing short SL), triggers when high >= stop_price
                # For sell stop (closing long SL), triggers when low <= stop_price
                trig = (high >= rec.stop_price) if rec.side == "buy" else (low <= rec.stop_price)
                if not is_sl:
                    trig = (low <= rec.stop_price) if rec.side == "buy" else (high >= rec.stop_price)
                if trig:
                    self._fill_order(rec, rec.stop_price, is_maker=False)
                    filled.append(rec)
                continue

            if rec.order_type == OrderType.LIMIT.value and rec.limit_price is not None:
                hit = (low <= rec.limit_price) if rec.side == "buy" else (high >= rec.limit_price)
                if hit:
                    self._fill_order(rec, rec.limit_price, is_maker=True)
                    filled.append(rec)

        # Mark-to-market open positions
        for pos in self._positions.values():
            if pos.product_symbol == symbol and pos.size != 0:
                spec = self._get_product(symbol)
                pos.mark_price = last_price
                pos.unrealized_pnl = (last_price - pos.entry_price) * pos.size * spec.contract_value

        return filled

    def _fill_order(self, rec: OrderRecord, fill_price: float, is_maker: bool) -> None:
        spec = self._get_product(rec.product_symbol)
        fee_rate = self._bt_cfg.maker_fee_rate if is_maker else self._bt_cfg.taker_fee_rate
        qty = rec.unfilled_size
        fee = abs(fill_price * qty * spec.contract_value) * fee_rate
        self._balance -= fee

        rec.avg_fill_price = fill_price
        rec.unfilled_size = 0
        rec.state = "filled"

        signed_delta = qty if rec.side == "buy" else -qty
        existing = self._positions.get(rec.product_id)
        lev = self._leverage.get(rec.product_id, 50.0)

        if existing is None or existing.size == 0:
            if rec.reduce_only:
                return
            notional = abs(signed_delta) * fill_price * spec.contract_value
            self._positions[rec.product_id] = PositionRecord(
                product_id=rec.product_id,
                product_symbol=rec.product_symbol,
                size=signed_delta,
                entry_price=fill_price,
                mark_price=fill_price,
                unrealized_pnl=0.0,
                realized_pnl=-fee,
                margin=notional / lev,
                leverage=lev,
            )
            return

        # Closing / reducing / adding
        if (existing.size > 0 and signed_delta < 0) or (existing.size < 0 and signed_delta > 0):
            close_qty = min(abs(existing.size), abs(signed_delta))
            pos_dir = 1 if existing.size > 0 else -1
            pnl = (fill_price - existing.entry_price) * close_qty * pos_dir * spec.contract_value
            self._balance += pnl
            existing.realized_pnl += pnl - fee
            new_size = existing.size + signed_delta
            if rec.reduce_only and ((existing.size > 0 and new_size < 0) or (existing.size < 0 and new_size > 0)):
                new_size = 0
            existing.size = new_size
            existing.margin = (abs(new_size) * existing.entry_price * spec.contract_value) / max(existing.leverage, 1.0)
            if existing.size == 0:
                existing.unrealized_pnl = 0.0
                # Cancel remaining reduce-only orders (e.g. SL/TP) once flat.
                for o in self._orders.values():
                    if o.product_id == rec.product_id and o.reduce_only and o.state in {"open", "pending"}:
                        o.state = "cancelled"
        else:
            total_abs = abs(existing.size) + abs(signed_delta)
            existing.entry_price = (
                existing.entry_price * abs(existing.size) + fill_price * abs(signed_delta)
            ) / total_abs
            existing.size += signed_delta
            existing.margin = (total_abs * existing.entry_price * spec.contract_value) / max(existing.leverage, 1.0)
