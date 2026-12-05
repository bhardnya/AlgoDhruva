"""Closed-candle gatekeeper ensuring strategy never sees forming/repainting bars."""

from __future__ import annotations

import time
from typing import Iterable

import pandas as pd

from delta_autopilot.data.candle_store import RESOLUTION_SECONDS
from delta_autopilot.exchange.base import Candle


def is_candle_closed(bar_open_ts: int, resolution: str, now_ts: int | None = None) -> bool:
    """Return True iff the candle starting at `bar_open_ts` has fully closed by `now_ts`."""
    if resolution not in RESOLUTION_SECONDS:
        raise ValueError(f"Unknown resolution: {resolution}")
    current = int(now_ts if now_ts is not None else time.time())
    return (int(bar_open_ts) + RESOLUTION_SECONDS[resolution]) <= current


def filter_closed_candles(
    candles: Iterable[Candle],
    resolution: str,
    now_ts: int | None = None,
) -> list[Candle]:
    """Return only closed candles sorted by timestamp ascending."""
    current = int(now_ts if now_ts is not None else time.time())
    closed = [c for c in candles if is_candle_closed(c.timestamp, resolution, current)]
    closed.sort(key=lambda c: c.timestamp)
    return closed


class ClosedCandleGatekeeper:
    """Tracks last processed closed bar per (symbol, resolution) to guarantee idempotency."""

    def __init__(self) -> None:
        self._last_closed_ts: dict[tuple[str, str], int] = {}

    def filter_closed_df(
        self,
        df: pd.DataFrame,
        resolution: str,
        now_ts: int | None = None,
    ) -> pd.DataFrame:
        if df.empty:
            return df
        current = int(now_ts if now_ts is not None else time.time())
        step = RESOLUTION_SECONDS[resolution]
        mask = (df["timestamp"] + step) <= current
        return df.loc[mask].sort_values("timestamp").reset_index(drop=True)

    def has_new_closed_bar(
        self,
        symbol: str,
        resolution: str,
        df: pd.DataFrame,
        now_ts: int | None = None,
    ) -> int | None:
        """Return newest closed bar timestamp if unseen, else None."""
        closed_df = self.filter_closed_df(df, resolution, now_ts=now_ts)
        if closed_df.empty:
            return None
        latest_ts = int(closed_df["timestamp"].iloc[-1])
        key = (symbol, resolution)
        if self._last_closed_ts.get(key) == latest_ts:
            return None
        self._last_closed_ts[key] = latest_ts
        return latest_ts
