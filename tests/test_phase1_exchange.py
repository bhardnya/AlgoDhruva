"""Phase 1 tests: config validation, secret redaction, HMAC signing, REST & WS clients."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from delta_autopilot.config.schema import AppConfig, load_config
from delta_autopilot.exchange.auth import (
    build_rest_auth_headers,
    build_ws_auth_payload,
    serialize_payload,
    serialize_query_params,
)
from delta_autopilot.exchange.base import OrderRequest, OrderSide, OrderType
from delta_autopilot.exchange.rate_limiter import WeightedRateLimiter
from delta_autopilot.exchange.rest_client import DeltaRestClient, round_to_tick
from delta_autopilot.exchange.ws_client import DeltaWebSocketClient
from delta_autopilot.notifications.logging_setup import setup_logging


def test_load_default_config() -> None:
    cfg = load_config(Path("config/config.yaml"))
    assert cfg.trading.initial_equity_usd == 10.0
    assert cfg.risk.sizing_mode == "fixed_usd"
    assert cfg.risk.fixed_trade_usd == 1.0
    assert cfg.risk.target_leverage == 50.0
    assert cfg.risk.max_leverage == 100.0
    assert cfg.zones.min_score_threshold == 65.0


def test_invalid_config_raises() -> None:
    with pytest.raises(ValidationError):
        AppConfig.model_validate(
            {
                "risk": {"target_leverage": 120.0, "max_leverage": 100.0},
            }
        )
    with pytest.raises(ValidationError):
        AppConfig.model_validate(
            {
                "zones": {"base_min_candles": 5, "base_max_candles": 2},
            }
        )


def test_secret_redaction_in_json_logs(tmp_path: Path) -> None:
    logger = setup_logging(
        log_dir=tmp_path,
        level="INFO",
        explicit_secrets=["my_super_secret_value_123"],
    )
    logger.info(
        "Auth header api-key=key_abc123 signature=sig_999 my_super_secret_value_123",
        extra={"extra_data": {"api_secret": "do_not_leak", "symbol": "BTCUSD"}},
    )
    for h in logger.handlers:
        h.flush()
    log_text = (tmp_path / "autopilot.jsonl").read_text(encoding="utf-8")
    assert "my_super_secret_value_123" not in log_text
    assert "do_not_leak" not in log_text
    assert "***REDACTED***" in log_text
    assert "BTCUSD" in log_text


def test_hmac_rest_signature_matches_delta_spec() -> None:
    api_key = "test_key"
    api_secret = "test_secret"
    ts = "1712746080"
    payload_dict = {"product_id": 27, "size": 5, "order_type": "limit_order", "side": "buy"}
    payload_str = serialize_payload(payload_dict)
    query_str = serialize_query_params({"states": "open"})

    headers = build_rest_auth_headers(
        api_key=api_key,
        api_secret=api_secret,
        method="post",
        path="/v2/orders",
        query_string=query_str,
        payload=payload_str,
        timestamp=ts,
    )
    expected_prehash = f"POST{ts}/v2/orders?states=open{payload_str}"
    expected_sig = hmac.new(api_secret.encode(), expected_prehash.encode(), hashlib.sha256).hexdigest()

    assert headers["api-key"] == api_key
    assert headers["timestamp"] == ts
    assert headers["signature"] == expected_sig
    assert headers["Content-Type"] == "application/json"


def test_hmac_ws_key_auth_matches_delta_spec() -> None:
    ts = "1712746080"
    frame = build_ws_auth_payload("k", "s", timestamp=ts)
    expected_sig = hmac.new(b"s", f"GET{ts}/live".encode(), hashlib.sha256).hexdigest()
    assert frame == {
        "type": "key-auth",
        "payload": {"api-key": "k", "signature": expected_sig, "timestamp": ts},
    }


def test_round_to_tick() -> None:
    assert round_to_tick(42871.89, 0.5) == "42871.5"
    assert round_to_tick(2.34567, 0.0001) == "2.3456"
    assert round_to_tick(3012.14, 0.05) == "3012.1"


@pytest.mark.asyncio
async def test_rest_client_products_candles_and_429_retry() -> None:
    calls = {"candles": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v2/products":
            return httpx.Response(
                200,
                headers={"X-Rate-Limit-Remaining": "19999"},
                json={
                    "success": True,
                    "result": [
                        {
                            "id": 27,
                            "symbol": "BTCUSD",
                            "tick_size": "0.5",
                            "contract_value": "0.001",
                            "contract_unit_currency": "BTC",
                            "quoting_asset": {"symbol": "USD"},
                            "settling_asset": {"symbol": "USD"},
                            "contract_type": "perpetual_futures",
                            "state": "live",
                            "default_leverage": "200",
                        }
                    ],
                },
            )
        if request.url.path == "/v2/history/candles":
            calls["candles"] += 1
            if calls["candles"] == 1:
                return httpx.Response(
                    429,
                    headers={"Retry-After": "0.05", "X-Rate-Limit-Remaining": "0"},
                    json={"success": False, "error": {"code": "rate_limit"}},
                )
            # Delta returns reverse chronological order; client must sort ascending.
            return httpx.Response(
                200,
                headers={"X-Rate-Limit-Remaining": "19990"},
                json={
                    "success": True,
                    "result": [
                        {"time": 1700014400, "open": 102, "high": 105, "low": 101, "close": 104, "volume": 50},
                        {"time": 1700000000, "open": 100, "high": 103, "low": 99, "close": 102, "volume": 40},
                    ],
                },
            )
        if request.url.path == "/v2/orders" and request.method == "POST":
            assert "api-key" in request.headers
            assert "signature" in request.headers
            body = json.loads(request.content.decode())
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "id": 999001,
                        "client_order_id": body["client_order_id"],
                        "product_id": body["product_id"],
                        "product_symbol": body["product_symbol"],
                        "side": body["side"],
                        "size": body["size"],
                        "unfilled_size": body["size"],
                        "order_type": body["order_type"],
                        "state": "open",
                        "limit_price": body["limit_price"],
                    },
                },
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    limiter = WeightedRateLimiter(capacity=20_000, window_seconds=300.0, safety_reserve=10)
    async with DeltaRestClient(
        base_url="https://api.india.delta.exchange",
        api_key="k",
        api_secret="s",
        rate_limiter=limiter,
        transport=httpx.MockTransport(handler),
    ) as client:
        products = await client.fetch_products()
        assert "BTCUSD" in products
        assert products["BTCUSD"].contract_value == 0.001

        candles = await client.fetch_candles("BTCUSD", "4h", 1700000000, 1700028800)
        assert [c.timestamp for c in candles] == [1700000000, 1700014400]
        assert calls["candles"] == 2

        order = await client.place_order(
            OrderRequest(
                product_id=27,
                product_symbol="BTCUSD",
                side=OrderSide.BUY,
                size=5,
                order_type=OrderType.LIMIT,
                limit_price="42500.0",
                bracket_stop_loss_price="42100.0",
            )
        )
        assert order.order_id == 999001
        assert order.size == 5


@pytest.mark.asyncio
async def test_ws_client_rest_fallback_triggers_when_disconnected() -> None:
    fallback_hits = 0

    async def fallback() -> None:
        nonlocal fallback_hits
        fallback_hits += 1

    ws = DeltaWebSocketClient(
        ws_url="ws://127.0.0.1:1/unreachable",
        rest_fallback_interval=0.05,
        on_rest_fallback=fallback,
    )
    await ws.start()
    for _ in range(20):
        if fallback_hits >= 2:
            break
        await asyncio.sleep(0.05)
    await ws.stop()
    assert fallback_hits >= 2
    assert not ws.is_connected
