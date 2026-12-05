"""Paginated historical candle downloader and local SQLite/Parquet cache."""

from __future__ import annotations

import logging
import time
from pathlib import Path

import pandas as pd

from delta_autopilot.data.db import Database
from delta_autopilot.exchange.base import Candle, ExchangeClient

logger = logging.getLogger("delta_autopilot.data.candle_store")

RESOLUTION_SECONDS: dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "2h": 7200,
    "4h": 14400,
    "6h": 21600,
    "1d": 86400,
    "1w": 604800,
}

# Delta /v2/history/candles caps responses at 2000 candles per call.
MAX_BARS_PER_REQUEST = 1900


def candles_to_dataframe(candles: list[Candle]) -> pd.DataFrame:
    """Convert a list of Candle objects to a chronologically sorted DataFrame."""
    if not candles:
        return pd.DataFrame(columns=["timestamp", "datetime", "open", "high", "low", "close", "volume"])
    df = pd.DataFrame(
        [
            {
                "timestamp": int(c.timestamp),
                "open": float(c.open),
                "high": float(c.high),
                "low": float(c.low),
                "close": float(c.close),
                "volume": float(c.volume),
            }
            for c in candles
        ]
    )
    df = df.drop_duplicates(subset=["timestamp"]).sort_values("timestamp").reset_index(drop=True)
    df["datetime"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)
    return df


class CandleStore:
    """Fetches, paginates, caches, and serves historical candles."""

    def __init__(
        self,
        db: Database,
        exchange: ExchangeClient | None = None,
        cache_dir: str | Path = "data_cache",
    ) -> None:
        self.db = db
        self.exchange = exchange
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    async def sync_candles(
        self,
        symbol: str,
        resolution: str,
        start_ts: int,
        end_ts: int | None = None,
    ) -> list[Candle]:
        """Download historical candles in paginated chunks <= 1900 bars and store in SQLite."""
        if self.exchange is None:
            raise RuntimeError("CandleStore.sync_candles requires an ExchangeClient")
        if resolution not in RESOLUTION_SECONDS:
            raise ValueError(f"Unsupported resolution: {resolution}")

        step_sec = RESOLUTION_SECONDS[resolution]
        end_ts = int(end_ts or time.time())
        start_ts = int(start_ts)
        if start_ts >= end_ts:
            return self.db.get_candles(symbol, resolution, start_ts=start_ts, end_ts=end_ts)

        # Resume incrementally if we already have cached bars inside [start_ts, end_ts].
        existing = self.db.get_candles(symbol, resolution, start_ts=start_ts, end_ts=end_ts)
        if existing:
            first_ts = existing[0].timestamp
            last_ts = existing[-1].timestamp
            ranges_to_fetch: list[tuple[int, int]] = []
            if start_ts + step_sec < first_ts:
                ranges_to_fetch.append((start_ts, first_ts))
            if last_ts + step_sec < end_ts:
                ranges_to_fetch.append((last_ts, end_ts))
        else:
            ranges_to_fetch = [(start_ts, end_ts)]

        chunk_span = MAX_BARS_PER_REQUEST * step_sec
        for range_start, range_end in ranges_to_fetch:
            cursor = range_start
            while cursor < range_end:
                window_end = min(range_end, cursor + chunk_span)
                batch = await self.exchange.fetch_candles(
                    symbol=symbol,
                    resolution=resolution,
                    start=cursor,
                    end=window_end,
                )
                if batch:
                    self.db.upsert_candles(batch)
                    logger.debug(
                        "Synced %d candles for %s %s (%d -> %d)",
                        len(batch),
                        symbol,
                        resolution,
                        batch[0].timestamp,
                        batch[-1].timestamp,
                    )
                cursor = window_end + step_sec

        all_candles = self.db.get_candles(symbol, resolution, start_ts=start_ts, end_ts=end_ts)
        self._save_parquet_cache(symbol, resolution, all_candles)
        return all_candles

    def _cache_file(self, symbol: str, resolution: str, ext: str = "parquet") -> Path:
        safe_sym = symbol.replace(":", "_")
        return self.cache_dir / f"{safe_sym}_{resolution}.{ext}"

    def _save_parquet_cache(self, symbol: str, resolution: str, candles: list[Candle]) -> None:
        if not candles:
            return
        df = candles_to_dataframe(candles)
        try:
            df.to_parquet(self._cache_file(symbol, resolution, "parquet"), index=False)
        except Exception as exc:
            logger.debug("Parquet cache unavailable (%s); falling back to CSV cache", exc)
            df.to_csv(self._cache_file(symbol, resolution, "csv"), index=False)

    def load_dataframe(
        self,
        symbol: str,
        resolution: str,
        start_ts: int | None = None,
        end_ts: int | None = None,
    ) -> pd.DataFrame:
        """Load candles from SQLite (fallback to Parquet/CSV cache) as a sorted DataFrame."""
        candles = self.db.get_candles(symbol, resolution, start_ts=start_ts, end_ts=end_ts)
        if candles:
            return candles_to_dataframe(candles)

        parquet_file = self._cache_file(symbol, resolution, "parquet")
        csv_file = self._cache_file(symbol, resolution, "csv")
        df: pd.DataFrame | None = None
        if parquet_file.exists():
            try:
                df = pd.read_parquet(parquet_file)
            except Exception:
                df = None
        if df is None and csv_file.exists():
            df = pd.read_csv(csv_file)
            df["datetime"] = pd.to_datetime(df["timestamp"], unit="s", utc=True)

        if df is not None:
            if start_ts is not None:
                df = df[df["timestamp"] >= start_ts]
            if end_ts is not None:
                df = df[df["timestamp"] <= end_ts]
            return df.sort_values("timestamp").reset_index(drop=True)

        return candles_to_dataframe([])
