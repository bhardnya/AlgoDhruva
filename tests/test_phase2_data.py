"""Phase 2 tests: SQLite persistence, paginated candle store, and closed-candle gatekeeper."""

from __future__ import annotations

from pathlib import Path

import pytest

from delta_autopilot.data.candle_store import RESOLUTION_SECONDS, CandleStore
from delta_autopilot.data.db import Database
from delta_autopilot.data.feed import ClosedCandleGatekeeper, filter_closed_candles, is_candle_closed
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


class MockPaginatedExchange(ExchangeClient):
    """Generates deterministic 4h candles across multiple 1900-bar chunks."""

    def __init__(self) -> None:
        self.candle_calls: list[tuple[str, str, int, int]] = []

    async def fetch_products(self, contract_types: str = "perpetual_futures", states: str = "live") -> dict[str, ProductSpec]:
        return {}

    async def fetch_ticker(self, symbol: str) -> TickerSnapshot:
        raise NotImplementedError

    async def fetch_candles(self, symbol: str, resolution: str, start: int, end: int) -> list[Candle]:
        self.candle_calls.append((symbol, resolution, start, end))
        step = RESOLUTION_SECONDS[resolution]
        first = start - (start % step)
        if first < start:
            first += step
        out: list[Candle] = []
        ts = first
        while ts <= end and len(out) < 2000:
            out.append(
                Candle(
                    symbol=symbol,
                    resolution=resolution,
                    timestamp=ts,
                    open=40000.0,
                    high=40100.0,
                    low=39900.0,
                    close=40050.0,
                    volume=100.0,
                )
            )
            ts += step
        return out

    async def fetch_balances(self) -> list[Balance]:
        return []

    async def fetch_positions(self, product_ids: list[int] | None = None) -> list[PositionRecord]:
        return []

    async def fetch_open_orders(self, product_id: int | None = None) -> list[OrderRecord]:
        return []

    async def set_leverage(self, product_id: int, leverage: float) -> None:
        return None

    async def place_order(self, order: OrderRequest) -> OrderRecord:
        raise NotImplementedError

    async def edit_order(self, order_id: int, product_id: int, size: int | None = None, limit_price: str | None = None, stop_price: str | None = None) -> OrderRecord:
        raise NotImplementedError

    async def cancel_order(self, order_id: int, product_id: int) -> bool:
        return True

    async def cancel_all_orders(self, product_id: int | None = None) -> int:
        return 0


@pytest.mark.asyncio
async def test_candle_store_pagination_dedup_and_parquet(tmp_path: Path) -> None:
    db = Database(f"sqlite:///{tmp_path / 'test.db'}")
    ex = MockPaginatedExchange()
    store = CandleStore(db=db, exchange=ex, cache_dir=tmp_path / "cache")

    step = RESOLUTION_SECONDS["4h"]
    start = 1_700_000_000 - (1_700_000_000 % step)
    # Span 2,500 bars -> requires 2 paginated API chunks (> 1900 limit).
    end = start + 2500 * step
    candles = await store.sync_candles("BTCUSD", "4h", start, end)

    assert len(ex.candle_calls) == 2
    assert len(candles) == 2501
    timestamps = [c.timestamp for c in candles]
    assert timestamps == sorted(set(timestamps))

    df = store.load_dataframe("BTCUSD", "4h")
    assert len(df) == 2501
    assert (
        (tmp_path / "cache" / "BTCUSD_4h.parquet").exists()
        or (tmp_path / "cache" / "BTCUSD_4h.csv").exists()
    )


def test_closed_candle_gatekeeper_never_emits_forming_bar() -> None:
    step = RESOLUTION_SECONDS["4h"]
    t0 = 1_700_000_000 - (1_700_000_000 % step)
    t1 = t0 + step
    t2 = t1 + step  # Currently forming if now = t2 + 600

    candles = [
        Candle("BTCUSD", "4h", t0, 100, 105, 99, 104, 10),
        Candle("BTCUSD", "4h", t1, 104, 108, 102, 107, 12),
        Candle("BTCUSD", "4h", t2, 107, 110, 106, 109, 5),
    ]
    now = t2 + 600
    assert is_candle_closed(t0, "4h", now)
    assert is_candle_closed(t1, "4h", now)
    assert not is_candle_closed(t2, "4h", now)

    closed = filter_closed_candles(candles, "4h", now_ts=now)
    assert [c.timestamp for c in closed] == [t0, t1]

    gatekeeper = ClosedCandleGatekeeper()
    from delta_autopilot.data.candle_store import candles_to_dataframe

    df = candles_to_dataframe(candles)
    assert gatekeeper.has_new_closed_bar("BTCUSD", "4h", df, now_ts=now) == t1
    # Calling again at same time returns None (idempotent).
    assert gatekeeper.has_new_closed_bar("BTCUSD", "4h", df, now_ts=now) is None
    # Once t2 closes, it emits t2.
    assert gatekeeper.has_new_closed_bar("BTCUSD", "4h", df, now_ts=t2 + step) == t2
