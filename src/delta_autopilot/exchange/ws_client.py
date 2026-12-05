"""Async Delta Exchange WebSocket client with heartbeat, auto-reconnect, and REST fallback.

Verified against docs.delta.exchange:
- Enables server heartbeat via {"type": "enable_heartbeat"} (30s interval, 35s client timeout).
- Authenticates private channels via `key-auth` ("GET" + timestamp + "/live").
- Subscribes to `v2/ticker`, `candlestick_<resolution>`, `orders`, and `positions`.
- Falls back to periodic REST polling while WS is disconnected.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import websockets
from websockets.exceptions import WebSocketException

from delta_autopilot.exchange.auth import build_ws_auth_payload
from delta_autopilot.exchange.rate_limiter import compute_backoff

logger = logging.getLogger("delta_autopilot.exchange.ws")

MessageCallback = Callable[[dict[str, Any]], Awaitable[None] | None]
FallbackCallback = Callable[[], Awaitable[None] | None]


class DeltaWebSocketClient:
    """Manages resilient public + private Delta Exchange WebSocket streams."""

    def __init__(
        self,
        ws_url: str,
        api_key: str = "",
        api_secret: str = "",
        channels: list[dict[str, Any]] | None = None,
        authenticate: bool = False,
        heartbeat_timeout: float = 35.0,
        rest_fallback_interval: float = 10.0,
        on_message: MessageCallback | None = None,
        on_rest_fallback: FallbackCallback | None = None,
    ) -> None:
        self.ws_url = ws_url
        self._api_key = api_key
        self._api_secret = api_secret
        self._channels = channels or []
        self._authenticate = authenticate
        self._heartbeat_timeout = heartbeat_timeout
        self._rest_fallback_interval = rest_fallback_interval
        self._on_message = on_message
        self._on_rest_fallback = on_rest_fallback

        self._stop_event = asyncio.Event()
        self._connected = asyncio.Event()
        self._ws: Any = None
        self._run_task: asyncio.Task[None] | None = None
        self._fallback_task: asyncio.Task[None] | None = None
        self.reconnect_count = 0

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set()

    async def start(self) -> None:
        self._stop_event.clear()
        self._run_task = asyncio.create_task(self._connect_loop(), name=f"ws-{self.ws_url}")
        if self._on_rest_fallback is not None:
            self._fallback_task = asyncio.create_task(self._rest_fallback_loop(), name="ws-rest-fallback")

    async def stop(self) -> None:
        self._stop_event.set()
        self._connected.clear()
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
        for task in (self._run_task, self._fallback_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def _emit(self, payload: dict[str, Any]) -> None:
        if self._on_message is None:
            return
        res = self._on_message(payload)
        if asyncio.iscoroutine(res):
            await res

    async def _rest_fallback_loop(self) -> None:
        while not self._stop_event.is_set():
            if not self.is_connected and self._on_rest_fallback is not None:
                try:
                    res = self._on_rest_fallback()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception as exc:
                    logger.warning("REST fallback tick failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._rest_fallback_interval)
            except asyncio.TimeoutError:
                continue

    async def _connect_loop(self) -> None:
        attempt = 0
        while not self._stop_event.is_set():
            try:
                async with websockets.connect(
                    self.ws_url,
                    ping_interval=None,  # Managed explicitly via Delta heartbeat protocol.
                    close_timeout=5,
                ) as ws:
                    self._ws = ws
                    attempt = 0
                    logger.info("WebSocket connected: %s", self.ws_url)

                    await ws.send(json.dumps({"type": "enable_heartbeat"}))

                    if self._authenticate:
                        if not self._api_key or not self._api_secret:
                            raise RuntimeError("Private WS stream requires API key & secret")
                        auth_frame = build_ws_auth_payload(self._api_key, self._api_secret)
                        await ws.send(json.dumps(auth_frame))
                        # Wait briefly for key-auth ack before subscribing private channels.
                        auth_raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                        auth_msg = json.loads(auth_raw)
                        if auth_msg.get("type") == "key-auth" and not auth_msg.get("success", True):
                            raise RuntimeError(f"WebSocket key-auth rejected: {auth_msg}")

                    if self._channels:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "subscribe",
                                    "payload": {"channels": self._channels},
                                }
                            )
                        )

                    self._connected.set()
                    await self._read_loop(ws)

            except asyncio.CancelledError:
                raise
            except (WebSocketException, OSError, TimeoutError, asyncio.TimeoutError, RuntimeError) as exc:
                self._connected.clear()
                self._ws = None
                if self._stop_event.is_set():
                    break
                self.reconnect_count += 1
                wait = compute_backoff(attempt, base=1.0, cap=30.0)
                attempt += 1
                logger.warning("WebSocket disconnected (%s); reconnecting in %.2fs", exc, wait)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=wait)
                except asyncio.TimeoutError:
                    continue

    async def _read_loop(self, ws: Any) -> None:
        while not self._stop_event.is_set():
            raw = await asyncio.wait_for(ws.recv(), timeout=self._heartbeat_timeout)
            msg = json.loads(raw)
            msg_type = msg.get("type")
            if msg_type == "heartbeat":
                continue
            if msg_type == "ping":
                await ws.send(json.dumps({"type": "pong"}))
                continue
            await self._emit(msg)
