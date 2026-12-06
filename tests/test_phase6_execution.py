"""Phase 6 & 7 tests: OrderManager, startup reconciliation, failure simulations, and PaperBroker."""

from __future__ import annotations

from pathlib import Path

import pytest

from delta_autopilot.config.schema import AppConfig
from delta_autopilot.data.db import Database
from delta_autopilot.exchange.base import (
    Balance,
    Candle,
    ExchangeClient,
    OrderRecord,
    OrderRequest,
    PositionRecord,
    ProductSpec,
    TickerSnapshot,
)
from delta_autopilot.execution.order_manager import OrderManager
from delta_autopilot.execution.paper_broker import PaperBroker
from delta_autopilot.execution.reconciler import reconcile_startup_state
from delta_autopilot.risk.engine import RiskEngine
from delta_autopilot.strategy.entry import TradeSignal


class StubMarketFeed(ExchangeClient):
    def __init__(self) -> None:
        self.spec = ProductSpec(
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
        self.balances = [Balance("USD", 10.0, 10.0, 0.0, 0.0)]
        self.positions: list[PositionRecord] = []
        self.orders: list[OrderRecord] = []

    async def fetch_products(self, contract_types: str = "perpetual_futures", states: str = "live") -> dict[str, ProductSpec]:
        return {"BTCUSD": self.spec}

    async def fetch_ticker(self, symbol: str) -> TickerSnapshot:
        return TickerSnapshot("BTCUSD", 27, 42000.0, 42000.0, 42000.0, 41999.0, 42001.0, 0.0001, 1000.0, 5000.0, 1_700_000_000)

    async def fetch_candles(self, symbol: str, resolution: str, start: int, end: int) -> list[Candle]:
        return []

    async def fetch_balances(self) -> list[Balance]:
        return self.balances

    async def fetch_positions(self, product_ids: list[int] | None = None) -> list[PositionRecord]:
        return self.positions

    async def fetch_open_orders(self, product_id: int | None = None) -> list[OrderRecord]:
        return self.orders

    async def set_leverage(self, product_id: int, leverage: float) -> None:
        return None

    async def place_order(self, order: OrderRequest) -> OrderRecord:
        rec = OrderRecord(
            order_id=len(self.orders) + 1,
            client_order_id=order.client_order_id,
            product_id=order.product_id,
            product_symbol=order.product_symbol,
            side=order.side.value,
            size=order.size,
            unfilled_size=order.size,
            order_type=order.order_type.value,
            state="open",
            limit_price=float(order.limit_price) if order.limit_price else None,
            stop_price=float(order.stop_price) if order.stop_price else None,
            avg_fill_price=None,
            reduce_only=order.reduce_only,
            post_only=order.post_only,
            stop_order_type=order.stop_order_type.value if order.stop_order_type else None,
        )
        self.orders.append(rec)
        return rec

    async def edit_order(self, order_id: int, product_id: int, size: int | None = None, limit_price: str | None = None, stop_price: str | None = None) -> OrderRecord:
        raise NotImplementedError

    async def cancel_order(self, order_id: int, product_id: int) -> bool:
        return True

    async def cancel_all_orders(self, product_id: int | None = None) -> int:
        n = len(self.orders)
        self.orders.clear()
        return n


@pytest.mark.asyncio
async def test_startup_reconciler_recovers_orphaned_position_and_places_sl(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'rec.db'}")
    stub = StubMarketFeed()
    # Simulate bot crash leaving an orphaned exchange position with NO stop-loss order!
    stub.positions = [
        PositionRecord(27, "BTCUSD", size=5, entry_price=42000.0, mark_price=42100.0, unrealized_pnl=0.5, realized_pnl=0.0, margin=4.2, leverage=50.0)
    ]
    cfg = AppConfig()
    re = RiskEngine(cfg.risk, cfg.entry_exit, 10.0)

    summary = await reconcile_startup_state(stub, db, re, {"BTCUSD": stub.spec})
    assert summary.recovered_positions == 1
    assert summary.emergency_sls_placed == 1
    assert len(db.list_open_trades()) == 1
    assert any(o.reduce_only and o.stop_order_type == "stop_loss_order" for o in stub.orders)


@pytest.mark.asyncio
async def test_paper_broker_full_trade_lifecycle_tp1_be_tp2_and_kill_switch(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'paper.db'}")
    feed = StubMarketFeed()
    paper = PaperBroker(feed, initial_equity=10.0)
    products = await paper.fetch_products()

    cfg = AppConfig()
    cfg.risk.sizing_mode = "fixed_lots"
    cfg.risk.fixed_lots_per_symbol = {"BTCUSD": 5}
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=10.0)
    om = OrderManager(paper, db, re, cfg)

    sig = TradeSignal(
        signal_id="sig_paper",
        symbol="BTCUSD",
        direction="long",
        entry_mode="limit_proximal",
        entry_price=42000.0,
        stop_loss=41600.0,
        tp1_price=42400.0,
        tp2_price=42800.0,
        risk_distance=400.0,
        rr_ratio=2.0,
        zone_id="z_paper",
        zone_pattern="DBR",
        zone_score=85.0,
        atr=300.0,
        created_ts=1_700_000_000,
        order_expiry_candles=6,
        metadata={},
    )
    dec = re.evaluate_signal(sig, products["BTCUSD"], now_ts=1_700_000_000)
    assert dec.approved and dec.sizing is not None and dec.sizing.size == 5

    trade = await om.submit_entry(sig, dec, products["BTCUSD"])
    assert trade is not None

    # Simulate price dipping to 42000 to fill limit entry
    filled = await paper.process_price_update("BTCUSD", 42050.0, 42080.0, 41990.0)
    assert len(filled) == 1
    positions = await paper.fetch_positions()
    assert len(positions) == 1 and positions[0].size == 5

    # Ensure mandatory protective SL + TP1(2) + TP2(2) placed
    await om.ensure_protective_orders(trade, products["BTCUSD"], dec.sizing.tp1_qty, dec.sizing.tp2_qty)
    open_orders = await paper.fetch_open_orders(27)
    assert any(o.reduce_only and o.stop_order_type == "stop_loss_order" for o in open_orders)

    # Simulate rally hitting TP1 (42400) -> 2 contracts closed, 3 remain, move SL to BE
    await paper.process_price_update("BTCUSD", 42420.0, 42450.0, 42100.0)
    positions_after_tp1 = await paper.fetch_positions()
    assert positions_after_tp1[0].size == 3

    await om.move_stop_loss(trade, products["BTCUSD"], 42042.0, new_size=3)

    # Trigger global kill switch -> cancels orders and flattens remaining 3 contracts
    ks = await om.execute_kill_switch("test_emergency")
    assert ks["flattened_positions"] == 1
    assert await paper.fetch_positions() == []
    assert await paper.fetch_open_orders() == []
