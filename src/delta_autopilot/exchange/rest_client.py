"""Async Delta Exchange v2 REST API client.

Verified against official docs.delta.exchange endpoints:
- GET  /v2/products
- GET  /v2/tickers, GET /v2/tickers/{symbol}
- GET  /v2/history/candles (max 2000 candles per call)
- GET  /v2/wallet/balances
- GET  /v2/positions/margined
- GET  /v2/orders
- POST /v2/orders
- PUT  /v2/orders
- DELETE /v2/orders, DELETE /v2/orders/all
- POST /v2/orders/bracket, PUT /v2/orders/bracket
- POST /v2/products/{product_id}/orders/leverage
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timezone
from decimal import Decimal, ROUND_DOWN
from typing import Any

import httpx

from delta_autopilot.exchange.auth import (
    build_rest_auth_headers,
    serialize_payload,
    serialize_query_params,
)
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
from delta_autopilot.exchange.rate_limiter import WeightedRateLimiter, compute_backoff

logger = logging.getLogger("delta_autopilot.exchange.rest")

ENVIRONMENT_URLS: dict[str, dict[str, str]] = {
    "india_live": {
        "rest": "https://api.india.delta.exchange",
        "ws_public": "wss://public-socket.india.delta.exchange",
        "ws_private": "wss://socket.india.delta.exchange",
    },
    "india_testnet": {
        "rest": "https://cdn-ind.testnet.deltaex.org",
        "ws_public": "wss://socket-ind-pub.testnet.deltaex.org",
        "ws_private": "wss://socket-ind.testnet.deltaex.org",
    },
    "global_live": {
        "rest": "https://api.delta.exchange",
        "ws_public": "wss://socket.delta.exchange",
        "ws_private": "wss://socket.delta.exchange",
    },
    "global_testnet": {
        "rest": "https://testnet-api.delta.exchange",
        "ws_public": "wss://socket.testnet.deltaex.org",
        "ws_private": "wss://socket.testnet.deltaex.org",
    },
}


class DeltaAPIError(RuntimeError):
    """Raised when Delta Exchange returns an error response or exhausted retries."""

    def __init__(self, status_code: int, message: str, code: str | None = None) -> None:
        super().__init__(f"DeltaAPIError({status_code}, code={code}): {message}")
        self.status_code = status_code
        self.code = code


def round_to_tick(price: float, tick_size: float) -> str:
    """Format a price rounded down cleanly to the product's tick_size."""
    tick = Decimal(str(tick_size))
    p = Decimal(str(price))
    quantized = (p / tick).to_integral_value(rounding=ROUND_DOWN) * tick
    return format(quantized.normalize(), "f")


def make_client_order_id(prefix: str = "ap") -> str:
    """Generate a short deterministic-length idempotent client_order_id (<= 32 chars)."""
    return f"{prefix}_{uuid.uuid4().hex[:20]}"


def _safe_float(val: Any, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    return float(val)


def _safe_opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    return float(val)


def _parse_dt(val: Any) -> datetime | None:
    if not val:
        return None
    if isinstance(val, datetime):
        return val
    try:
        return datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except ValueError:
        return None


class DeltaRestClient(ExchangeClient):
    """Production async REST client for Delta Exchange v2."""

    def __init__(
        self,
        base_url: str = "https://api.india.delta.exchange",
        api_key: str = "",
        api_secret: str = "",
        timeout_seconds: float = 15.0,
        max_retries: int = 4,
        rate_limiter: WeightedRateLimiter | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._api_secret = api_secret
        self._max_retries = max_retries
        self._rate_limiter = rate_limiter or WeightedRateLimiter()
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            timeout=httpx.Timeout(timeout_seconds),
            transport=transport,
        )
        self._products_cache: dict[str, ProductSpec] = {}
        self._products_by_id: dict[int, ProductSpec] = {}

    async def close(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> DeltaRestClient:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.close()

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        body: dict[str, Any] | None = None,
        auth: bool = False,
        weight: int = 1,
    ) -> Any:
        query_str = serialize_query_params(params)
        payload_str = serialize_payload(body)
        url_path = f"{path}{query_str}"

        last_exc: Exception | None = None
        for attempt in range(self._max_retries + 1):
            await self._rate_limiter.acquire(weight=weight)
            headers: dict[str, str] = {"Accept": "application/json"}
            if auth:
                if not self._api_key or not self._api_secret:
                    raise DeltaAPIError(401, "Missing DELTA_API_KEY or DELTA_API_SECRET", "missing_credentials")
                headers.update(
                    build_rest_auth_headers(
                        api_key=self._api_key,
                        api_secret=self._api_secret,
                        method=method,
                        path=path,
                        query_string=query_str,
                        payload=payload_str,
                    )
                )
            elif body is not None:
                headers["Content-Type"] = "application/json"

            try:
                resp = await self._client.request(
                    method=method.upper(),
                    url=url_path,
                    headers=headers,
                    content=payload_str.encode("utf-8") if payload_str else None,
                )
                await self._rate_limiter.update_from_headers(dict(resp.headers))

                if resp.status_code == 429:
                    retry_after = _safe_opt_float(resp.headers.get("Retry-After"))
                    await self._rate_limiter.penalyze_429(retry_after)
                    wait = retry_after if retry_after else compute_backoff(attempt, base=1.0)
                    logger.warning("Delta REST 429 rate limited on %s %s; backing off %.2fs", method, path, wait)
                    if attempt < self._max_retries:
                        await asyncio.sleep(wait)
                        continue

                if resp.status_code >= 500:
                    wait = compute_backoff(attempt)
                    logger.warning("Delta REST %d on %s %s; retry in %.2fs", resp.status_code, method, path, wait)
                    if attempt < self._max_retries:
                        await asyncio.sleep(wait)
                        continue

                data = resp.json()
                if resp.status_code >= 400 or (isinstance(data, dict) and data.get("success") is False):
                    err = data.get("error", {}) if isinstance(data, dict) else {}
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = (err.get("message") if isinstance(err, dict) else None) or str(data)
                    raise DeltaAPIError(resp.status_code, msg, code=code)

                return data.get("result", data) if isinstance(data, dict) else data

            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_exc = exc
                if attempt < self._max_retries:
                    wait = compute_backoff(attempt)
                    logger.warning("Delta REST transport error (%s) on %s %s; retry in %.2fs", exc, method, path, wait)
                    await asyncio.sleep(wait)
                    continue
                raise DeltaAPIError(503, f"Transport failure after retries: {exc}", "transport_error") from exc

        raise DeltaAPIError(503, f"Request failed: {last_exc}", "max_retries_exceeded")

    async def fetch_products(
        self,
        contract_types: str = "perpetual_futures",
        states: str = "live",
    ) -> dict[str, ProductSpec]:
        result = await self._request(
            "GET",
            "/v2/products",
            params={"contract_types": contract_types, "states": states},
            weight=1,
        )
        specs: dict[str, ProductSpec] = {}
        by_id: dict[int, ProductSpec] = {}
        for item in result or []:
            quoting = item.get("quoting_asset") or {}
            settling = item.get("settling_asset") or {}
            spec = ProductSpec(
                product_id=int(item["id"]),
                symbol=str(item["symbol"]),
                tick_size=_safe_float(item.get("tick_size"), 0.01),
                contract_value=_safe_float(item.get("contract_value"), 1.0),
                contract_unit_currency=str(item.get("contract_unit_currency") or ""),
                quoting_asset=str(quoting.get("symbol") or "USD"),
                settling_asset=str(settling.get("symbol") or "USD"),
                contract_type=str(item.get("contract_type") or contract_types),
                state=str(item.get("state") or states),
                min_size=int(_safe_float(item.get("min_size"), 1)),
                default_leverage=_safe_float(item.get("default_leverage"), 100.0),
                maker_fee_rate=_safe_float(item.get("maker_commission_rate"), 0.0002),
                taker_fee_rate=_safe_float(item.get("taker_commission_rate"), 0.0005),
                raw=item,
            )
            specs[spec.symbol] = spec
            by_id[spec.product_id] = spec
        self._products_cache = specs
        self._products_by_id = by_id
        return specs

    def get_cached_product(self, symbol: str) -> ProductSpec | None:
        return self._products_cache.get(symbol)

    async def resolve_product(self, symbol: str) -> ProductSpec:
        if symbol not in self._products_cache:
            await self.fetch_products()
        if symbol not in self._products_cache:
            raise KeyError(f"Unknown Delta product symbol: {symbol}")
        return self._products_cache[symbol]

    async def fetch_ticker(self, symbol: str) -> TickerSnapshot:
        item = await self._request("GET", f"/v2/tickers/{symbol}", weight=1)
        quotes = item.get("quotes") or {}
        ts_raw = item.get("timestamp")
        ts_sec = int(int(ts_raw) / 1_000_000) if ts_raw and int(ts_raw) > 10_000_000_000 else int(ts_raw or datetime.now(timezone.utc).timestamp())
        return TickerSnapshot(
            symbol=str(item.get("symbol") or symbol),
            product_id=int(item["product_id"]),
            last_price=_safe_float(item.get("close") or item.get("spot_price")),
            mark_price=_safe_float(item.get("mark_price") or item.get("close")),
            spot_price=_safe_float(item.get("spot_price") or item.get("close")),
            best_bid=_safe_opt_float(quotes.get("best_bid")),
            best_ask=_safe_opt_float(quotes.get("best_ask")),
            funding_rate=_safe_float(item.get("funding_rate")),
            open_interest=_safe_float(item.get("open_interest")),
            volume=_safe_float(item.get("volume")),
            timestamp=ts_sec,
        )

    async def fetch_candles(
        self,
        symbol: str,
        resolution: str,
        start: int,
        end: int,
    ) -> list[Candle]:
        """Fetch historical candles (single call, max 2000 bars, sorted oldest-first)."""
        result = await self._request(
            "GET",
            "/v2/history/candles",
            params={
                "resolution": resolution,
                "symbol": symbol,
                "start": int(start),
                "end": int(end),
            },
            weight=3,
        )
        candles = [
            Candle(
                symbol=symbol,
                resolution=resolution,
                timestamp=int(row["time"]),
                open=float(row["open"]),
                high=float(row["high"]),
                low=float(row["low"]),
                close=float(row["close"]),
                volume=float(row.get("volume") or 0.0),
            )
            for row in (result or [])
        ]
        # Delta returns reverse chronological order; sort ascending.
        candles.sort(key=lambda c: c.timestamp)
        return candles

    async def fetch_balances(self) -> list[Balance]:
        result = await self._request("GET", "/v2/wallet/balances", auth=True, weight=3)
        return [
            Balance(
                asset_symbol=str(item.get("asset_symbol") or "USD"),
                balance=_safe_float(item.get("balance")),
                available_balance=_safe_float(item.get("available_balance")),
                order_margin=_safe_float(item.get("order_margin")),
                position_margin=_safe_float(item.get("position_margin")),
            )
            for item in (result or [])
        ]

    async def fetch_positions(self, product_ids: list[int] | None = None) -> list[PositionRecord]:
        """Fetch open margined positions (chunks product_ids into batches of <=10 per Delta limits)."""
        all_items: list[dict[str, Any]] = []
        if product_ids:
            for i in range(0, len(product_ids), 10):
                batch = product_ids[i : i + 10]
                res = await self._request(
                    "GET",
                    "/v2/positions/margined",
                    params={"product_ids": ",".join(str(p) for p in batch)},
                    auth=True,
                    weight=3,
                )
                all_items.extend(res or [])
        else:
            res = await self._request("GET", "/v2/positions/margined", auth=True, weight=3)
            all_items.extend(res or [])

        positions: list[PositionRecord] = []
        for item in all_items:
            size = int(_safe_float(item.get("size"), 0))
            if size == 0:
                continue
            pid = int(item["product_id"])
            sym = str(item.get("product_symbol") or (self._products_by_id[pid].symbol if pid in self._products_by_id else str(pid)))
            positions.append(
                PositionRecord(
                    product_id=pid,
                    product_symbol=sym,
                    size=size,
                    entry_price=_safe_float(item.get("entry_price")),
                    mark_price=_safe_float(item.get("mark_price")),
                    unrealized_pnl=_safe_float(item.get("unrealized_pnl")),
                    realized_pnl=_safe_float(item.get("realized_pnl")),
                    margin=_safe_float(item.get("margin")),
                    leverage=_safe_float(item.get("leverage"), 1.0),
                    liquidation_price=_safe_opt_float(item.get("liquidation_price")),
                    raw=item,
                )
            )
        return positions

    def _parse_order(self, item: dict[str, Any]) -> OrderRecord:
        pid = int(item["product_id"])
        sym = str(
            item.get("product_symbol")
            or (item.get("product") or {}).get("symbol")
            or (self._products_by_id[pid].symbol if pid in self._products_by_id else str(pid))
        )
        return OrderRecord(
            order_id=int(item["id"]),
            client_order_id=item.get("client_order_id"),
            product_id=pid,
            product_symbol=sym,
            side=str(item["side"]),
            size=int(item["size"]),
            unfilled_size=int(item.get("unfilled_size", item["size"])),
            order_type=str(item.get("order_type") or "limit_order"),
            state=str(item.get("state") or "open"),
            limit_price=_safe_opt_float(item.get("limit_price")),
            stop_price=_safe_opt_float(item.get("stop_price")),
            avg_fill_price=_safe_opt_float(item.get("average_fill_price")),
            reduce_only=bool(item.get("reduce_only", False)),
            post_only=bool(item.get("post_only", False)),
            stop_order_type=item.get("stop_order_type"),
            created_at=_parse_dt(item.get("created_at")),
            raw=item,
        )

    async def fetch_open_orders(self, product_id: int | None = None) -> list[OrderRecord]:
        params: dict[str, Any] = {"states": "open,pending"}
        if product_id is not None:
            params["product_id"] = product_id
        result = await self._request("GET", "/v2/orders", params=params, auth=True, weight=3)
        return [self._parse_order(item) for item in (result or [])]

    async def set_leverage(self, product_id: int, leverage: float) -> None:
        await self._request(
            "POST",
            f"/v2/products/{product_id}/orders/leverage",
            body={"leverage": str(int(leverage)) if float(leverage).is_integer() else str(leverage)},
            auth=True,
            weight=3,
        )

    async def place_order(self, order: OrderRequest) -> OrderRecord:
        body: dict[str, Any] = {
            "product_id": order.product_id,
            "product_symbol": order.product_symbol,
            "size": int(order.size),
            "side": order.side.value,
            "order_type": order.order_type.value,
            "time_in_force": order.time_in_force,
            "client_order_id": order.client_order_id or make_client_order_id(),
        }
        if order.limit_price is not None:
            body["limit_price"] = order.limit_price
        if order.stop_price is not None:
            body["stop_price"] = order.stop_price
            body["stop_trigger_method"] = order.stop_trigger_method
        if order.stop_order_type is not None:
            body["stop_order_type"] = order.stop_order_type.value
        if order.trail_amount is not None:
            body["trail_amount"] = order.trail_amount
        if order.post_only:
            body["post_only"] = True
        if order.reduce_only:
            body["reduce_only"] = True
        if order.bracket_stop_loss_price is not None:
            body["bracket_stop_loss_price"] = order.bracket_stop_loss_price
            body["bracket_stop_trigger_method"] = order.bracket_stop_trigger_method
        if order.bracket_stop_loss_limit_price is not None:
            body["bracket_stop_loss_limit_price"] = order.bracket_stop_loss_limit_price
        if order.bracket_take_profit_price is not None:
            body["bracket_take_profit_price"] = order.bracket_take_profit_price
        if order.bracket_take_profit_limit_price is not None:
            body["bracket_take_profit_limit_price"] = order.bracket_take_profit_limit_price

        result = await self._request("POST", "/v2/orders", body=body, auth=True, weight=5)
        return self._parse_order(result)

    async def place_bracket_order(
        self,
        product_id: int,
        product_symbol: str,
        stop_loss_price: str | None = None,
        take_profit_price: str | None = None,
        take_profit_limit_price: str | None = None,
        trigger_method: str = "mark_price",
    ) -> dict[str, Any]:
        """Attach standalone bracket SL/TP legs to an open position via POST /v2/orders/bracket."""
        body: dict[str, Any] = {
            "product_id": product_id,
            "product_symbol": product_symbol,
            "bracket_stop_trigger_method": trigger_method,
        }
        if stop_loss_price is not None:
            body["stop_loss_order"] = {
                "order_type": "market_order",
                "stop_price": stop_loss_price,
            }
        if take_profit_price is not None:
            tp: dict[str, Any] = {
                "order_type": "limit_order" if take_profit_limit_price else "market_order",
                "stop_price": take_profit_price,
            }
            if take_profit_limit_price:
                tp["limit_price"] = take_profit_limit_price
            body["take_profit_order"] = tp
        return await self._request("POST", "/v2/orders/bracket", body=body, auth=True, weight=5)

    async def edit_order(
        self,
        order_id: int,
        product_id: int,
        size: int | None = None,
        limit_price: str | None = None,
        stop_price: str | None = None,
    ) -> OrderRecord:
        body: dict[str, Any] = {"id": order_id, "product_id": product_id}
        if size is not None:
            body["size"] = int(size)
        if limit_price is not None:
            body["limit_price"] = limit_price
        if stop_price is not None:
            body["stop_price"] = stop_price
        result = await self._request("PUT", "/v2/orders", body=body, auth=True, weight=5)
        return self._parse_order(result)

    async def cancel_order(self, order_id: int, product_id: int) -> bool:
        await self._request(
            "DELETE",
            "/v2/orders",
            body={"id": order_id, "product_id": product_id},
            auth=True,
            weight=5,
        )
        return True

    async def cancel_all_orders(self, product_id: int | None = None) -> int:
        body: dict[str, Any] = {}
        if product_id is not None:
            body["product_id"] = product_id
        else:
            body["contract_types"] = "perpetual_futures"
        res = await self._request("DELETE", "/v2/orders/all", body=body, auth=True, weight=5)
        if isinstance(res, list):
            return len(res)
        return 0
