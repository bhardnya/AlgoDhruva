"""Delta Exchange HMAC-SHA256 authentication helpers.

Implements signing per official docs.delta.exchange:
- REST pre-hash: METHOD + timestamp + requestPath + queryString + bodyPayload
- timestamp: Unix epoch seconds as string (5-second validity window)
- WebSocket key-auth pre-hash: "GET" + timestamp + "/live"
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any
from urllib.parse import urlencode


def serialize_query_params(params: dict[str, Any] | None) -> str:
    """Serialize query parameters into '?k=v&...' or '' when empty."""
    if not params:
        return ""
    filtered = {k: v for k, v in params.items() if v is not None}
    if not filtered:
        return ""
    return "?" + urlencode(filtered, doseq=True)


def serialize_payload(payload: dict[str, Any] | str | None) -> str:
    """Serialize JSON request body compactly without spaces."""
    if payload is None or payload == "":
        return ""
    if isinstance(payload, str):
        return payload
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def sign_message(api_secret: str, message: str) -> str:
    """Compute hex-encoded HMAC-SHA256 digest."""
    return hmac.new(
        api_secret.encode("utf-8"),
        message.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def build_rest_auth_headers(
    api_key: str,
    api_secret: str,
    method: str,
    path: str,
    query_string: str = "",
    payload: str = "",
    timestamp: str | None = None,
) -> dict[str, str]:
    """Generate Delta Exchange REST authentication headers.

    Args:
        api_key: Delta Exchange API key.
        api_secret: Delta Exchange API secret.
        method: HTTP verb (GET, POST, PUT, DELETE).
        path: Endpoint path beginning with '/' (e.g. '/v2/orders').
        query_string: Query string including leading '?' or ''.
        payload: Compact JSON payload string or ''.
        timestamp: Optional epoch-seconds string override (for deterministic testing).
    """
    ts = timestamp if timestamp is not None else str(int(time.time()))
    method_upper = method.upper()
    if query_string and not query_string.startswith("?"):
        query_string = "?" + query_string
    prehash = f"{method_upper}{ts}{path}{query_string}{payload}"
    signature = sign_message(api_secret, prehash)
    return {
        "api-key": api_key,
        "timestamp": ts,
        "signature": signature,
        "Content-Type": "application/json",
    }


def build_ws_auth_payload(
    api_key: str,
    api_secret: str,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Generate Delta Exchange WebSocket `key-auth` frame payload."""
    ts = timestamp if timestamp is not None else str(int(time.time()))
    prehash = f"GET{ts}/live"
    signature = sign_message(api_secret, prehash)
    return {
        "type": "key-auth",
        "payload": {
            "api-key": api_key,
            "signature": signature,
            "timestamp": ts,
        },
    }
