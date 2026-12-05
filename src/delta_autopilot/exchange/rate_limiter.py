"""Async weighted rate limiter and backoff controller for Delta Exchange API.

Delta Exchange assigns 20,000 weight units per 5-minute window (300 seconds),
exposing `X-Rate-Limit-Remaining` and `X-RATE-LIMIT-RESET` headers.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass


@dataclass
class RateLimitState:
    """Tracks local + server-reported rate-limit budget."""

    capacity: int = 20_000
    window_seconds: float = 300.0
    remaining: int = 20_000
    reset_at: float = 0.0
    blocked_until: float = 0.0


class WeightedRateLimiter:
    """Async weighted rate-limit queue with server-header synchronization."""

    def __init__(
        self,
        capacity: int = 20_000,
        window_seconds: float = 300.0,
        safety_reserve: int = 200,
    ) -> None:
        self._lock = asyncio.Lock()
        self._capacity = capacity
        self._window_seconds = window_seconds
        self._safety_reserve = safety_reserve
        now = time.monotonic()
        self._state = RateLimitState(
            capacity=capacity,
            window_seconds=window_seconds,
            remaining=capacity,
            reset_at=now + window_seconds,
            blocked_until=0.0,
        )

    @property
    def remaining(self) -> int:
        return self._state.remaining

    async def acquire(self, weight: int = 1) -> None:
        """Wait until `weight` units are available within the current window."""
        if weight <= 0:
            return
        while True:
            async with self._lock:
                now = time.monotonic()
                if now < self._state.blocked_until:
                    sleep_for = max(0.01, self._state.blocked_until - now)
                else:
                    if now >= self._state.reset_at:
                        self._state.remaining = self._capacity
                        self._state.reset_at = now + self._window_seconds

                    effective_remaining = self._state.remaining - self._safety_reserve
                    if effective_remaining >= weight:
                        self._state.remaining -= weight
                        return

                    sleep_for = max(0.05, self._state.reset_at - now)
            await asyncio.sleep(min(sleep_for, 5.0))

    async def update_from_headers(self, headers: dict[str, str]) -> None:
        """Synchronize local budget with Delta response headers."""
        normalized = {k.lower(): v for k, v in headers.items()}
        rem_raw = normalized.get("x-rate-limit-remaining")
        reset_raw = normalized.get("x-rate-limit-reset")

        async with self._lock:
            if rem_raw is not None:
                try:
                    self._state.remaining = max(0, int(float(rem_raw)))
                except ValueError:
                    pass
            if reset_raw is not None:
                try:
                    reset_val = float(reset_raw)
                    # Header may be ms/s until reset or epoch timestamp.
                    now_wall = time.time()
                    if reset_val > now_wall + 10:
                        delta = max(0.1, reset_val - now_wall)
                    elif reset_val > 1_000_000_000_000:
                        delta = max(0.1, (reset_val / 1000.0) - now_wall)
                    elif reset_val > 10_000:
                        delta = max(0.1, reset_val / 1000.0)
                    else:
                        delta = max(0.1, reset_val)
                    self._state.reset_at = time.monotonic() + min(delta, self._window_seconds)
                except ValueError:
                    pass

    async def penalyze_429(self, retry_after: float | None = None) -> None:
        """Pause outgoing requests briefly after HTTP 429 without deadlocking the window."""
        async with self._lock:
            wait = retry_after if retry_after and retry_after > 0 else 5.0
            self._state.blocked_until = max(self._state.blocked_until, time.monotonic() + wait)
            if retry_after is not None:
                self._state.reset_at = min(self._state.reset_at, time.monotonic() + wait)


def compute_backoff(attempt: int, base: float = 0.5, cap: float = 30.0) -> float:
    """Exponential backoff with full jitter."""
    exp = min(cap, base * (2 ** max(0, attempt)))
    return random.uniform(exp * 0.5, exp)
