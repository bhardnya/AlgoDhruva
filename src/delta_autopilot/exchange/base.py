"""Abstract exchange interface and normalized domain data structures."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any


class OrderSide(str, Enum):
    BUY = "buy"
    SELL = "sell"


class OrderType(str, Enum):
    LIMIT = "limit_order"
    MARKET = "market_order"


class StopOrderType(str, Enum):
    STOP_LOSS = "stop_loss_order"
    TAKE_PROFIT = "take_profit_order"


@dataclass(frozen=True)
class ProductSpec:
    """Normalized Delta Exchange perpetual contract specification."""

    product_id: int
    symbol: str
    tick_size: float
    contract_value: float
    contract_unit_currency: str
    quoting_asset: str
    settling_asset: str
    contract_type: str
    state: str
    min_size: int = 1
    default_leverage: float = 100.0
    maker_fee_rate: float = 0.0002
    taker_fee_rate: float = 0.0005
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass(frozen=True)
class Candle:
    """OHLCV candlestick bar."""

    symbol: str
    resolution: str
    timestamp: int  # Unix epoch seconds (bar open time)
    open: float
    high: float
    low: float
    close: float
    volume: float


@dataclass(frozen=True)
class TickerSnapshot:
    """Real-time ticker, funding rate, and open interest snapshot."""

    symbol: str
    product_id: int
    last_price: float
    mark_price: float
    spot_price: float
    best_bid: float | None
    best_ask: float | None
    funding_rate: float
    open_interest: float
    volume: float
    timestamp: int


@dataclass(frozen=True)
class Balance:
    """Wallet asset balance."""

    asset_symbol: str
    balance: float
    available_balance: float
    order_margin: float
    position_margin: float


@dataclass(frozen=True)
class OrderRequest:
    """Unified order placement request."""

    product_id: int
    product_symbol: str
    side: OrderSide
    size: int
    order_type: OrderType = OrderType.LIMIT
    limit_price: str | None = None
    stop_price: str | None = None
    stop_order_type: StopOrderType | None = None
    trail_amount: str | None = None
    time_in_force: str = "gtc"
    post_only: bool = False
    reduce_only: bool = False
    client_order_id: str | None = None
    stop_trigger_method: str = "mark_price"
    bracket_stop_loss_price: str | None = None
    bracket_stop_loss_limit_price: str | None = None
    bracket_take_profit_price: str | None = None
    bracket_take_profit_limit_price: str | None = None
    bracket_stop_trigger_method: str = "mark_price"


@dataclass
class OrderRecord:
    """Normalized order state."""

    order_id: int
    client_order_id: str | None
    product_id: int
    product_symbol: str
    side: str
    size: int
    unfilled_size: int
    order_type: str
    state: str
    limit_price: float | None
    stop_price: float | None
    avg_fill_price: float | None
    reduce_only: bool
    post_only: bool
    stop_order_type: str | None = None
    created_at: datetime | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


@dataclass
class PositionRecord:
    """Normalized open futures position."""

    product_id: int
    product_symbol: str
    size: int  # Signed (+ long, - short)
    entry_price: float
    mark_price: float
    unrealized_pnl: float
    realized_pnl: float
    margin: float
    leverage: float
    liquidation_price: float | None = None
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


class ExchangeClient(ABC):
    """Swappable exchange abstraction implemented by Live, Paper, and Sim brokers."""

    @abstractmethod
    async def fetch_products(self, contract_types: str = "perpetual_futures", states: str = "live") -> dict[str, ProductSpec]:
        ...

    @abstractmethod
    async def fetch_ticker(self, symbol: str) -> TickerSnapshot:
        ...

    @abstractmethod
    async def fetch_candles(
        self,
        symbol: str,
        resolution: str,
        start: int,
        end: int,
    ) -> list[Candle]:
        ...

    @abstractmethod
    async def fetch_balances(self) -> list[Balance]:
        ...

    @abstractmethod
    async def fetch_positions(self, product_ids: list[int] | None = None) -> list[PositionRecord]:
        ...

    @abstractmethod
    async def fetch_open_orders(self, product_id: int | None = None) -> list[OrderRecord]:
        ...

    @abstractmethod
    async def set_leverage(self, product_id: int, leverage: float) -> None:
        ...

    @abstractmethod
    async def place_order(self, order: OrderRequest) -> OrderRecord:
        ...

    @abstractmethod
    async def edit_order(
        self,
        order_id: int,
        product_id: int,
        size: int | None = None,
        limit_price: str | None = None,
        stop_price: str | None = None,
    ) -> OrderRecord:
        ...

    @abstractmethod
    async def cancel_order(self, order_id: int, product_id: int) -> bool:
        ...

    @abstractmethod
    async def cancel_all_orders(self, product_id: int | None = None) -> int:
        ...
