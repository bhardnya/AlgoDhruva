"""Delta Exchange REST, WebSocket, authentication, and rate limiting."""

from delta_autopilot.exchange.auth import build_rest_auth_headers, build_ws_auth_payload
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
from delta_autopilot.exchange.rate_limiter import WeightedRateLimiter
from delta_autopilot.exchange.rest_client import (
    ENVIRONMENT_URLS,
    DeltaAPIError,
    DeltaRestClient,
    make_client_order_id,
    round_to_tick,
)
from delta_autopilot.exchange.ws_client import DeltaWebSocketClient

__all__ = [
    "Balance",
    "Candle",
    "DeltaAPIError",
    "DeltaRestClient",
    "DeltaWebSocketClient",
    "ENVIRONMENT_URLS",
    "ExchangeClient",
    "OrderRecord",
    "OrderRequest",
    "OrderSide",
    "OrderType",
    "PositionRecord",
    "ProductSpec",
    "StopOrderType",
    "TickerSnapshot",
    "WeightedRateLimiter",
    "build_rest_auth_headers",
    "build_ws_auth_payload",
    "make_client_order_id",
    "round_to_tick",
]
