"""SQLite database engine, session management, and common queries."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Iterator

from sqlalchemy import create_engine, select
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session, sessionmaker

from delta_autopilot.data.models import (
    AdminUserRow,
    AppSettingRow,
    AuditLogRow,
    Base,
    CandleRow,
    OrderRow,
    SignalRow,
    TradeRow,
    ZoneRow,
)
from delta_autopilot.exchange.base import Candle


class Database:
    """Synchronous SQLAlchemy database manager backed by SQLite."""

    def __init__(self, database_url: str = "sqlite:///delta_autopilot.db") -> None:
        connect_args = {"check_same_thread": False} if database_url.startswith("sqlite") else {}
        self.engine = create_engine(database_url, connect_args=connect_args, future=True)
        self._session_factory = sessionmaker(bind=self.engine, expire_on_commit=False, class_=Session)
        Base.metadata.create_all(self.engine)

    @contextmanager
    def session(self) -> Iterator[Session]:
        sess = self._session_factory()
        try:
            yield sess
            sess.commit()
        except Exception:
            sess.rollback()
            raise
        finally:
            sess.close()

    def upsert_candles(self, candles: list[Candle]) -> int:
        """Bulk upsert candles idempotently on (symbol, resolution, timestamp)."""
        if not candles:
            return 0
        rows = [
            {
                "symbol": c.symbol,
                "resolution": c.resolution,
                "timestamp": int(c.timestamp),
                "open": float(c.open),
                "high": float(c.high),
                "low": float(c.low),
                "close": float(c.close),
                "volume": float(c.volume),
            }
            for c in candles
        ]
        # Chunk inserts to respect SQLite bind parameter limit.
        with self.session() as sess:
            for idx in range(0, len(rows), 500):
                batch = rows[idx : idx + 500]
                stmt = sqlite_insert(CandleRow).values(batch)
                stmt = stmt.on_conflict_do_update(
                    index_elements=["symbol", "resolution", "timestamp"],
                    set_={
                        "open": stmt.excluded.open,
                        "high": stmt.excluded.high,
                        "low": stmt.excluded.low,
                        "close": stmt.excluded.close,
                        "volume": stmt.excluded.volume,
                    },
                )
                sess.execute(stmt)
        return len(rows)

    def get_candles(
        self,
        symbol: str,
        resolution: str,
        start_ts: int | None = None,
        end_ts: int | None = None,
        limit: int | None = None,
    ) -> list[Candle]:
        with self.session() as sess:
            stmt = select(CandleRow).where(
                CandleRow.symbol == symbol,
                CandleRow.resolution == resolution,
            )
            if start_ts is not None:
                stmt = stmt.where(CandleRow.timestamp >= start_ts)
            if end_ts is not None:
                stmt = stmt.where(CandleRow.timestamp <= end_ts)
            stmt = stmt.order_by(CandleRow.timestamp.asc())
            rows = list(sess.scalars(stmt).all())
            if limit is not None and len(rows) > limit:
                rows = rows[-limit:]
            return [
                Candle(
                    symbol=r.symbol,
                    resolution=r.resolution,
                    timestamp=r.timestamp,
                    open=r.open,
                    high=r.high,
                    low=r.low,
                    close=r.close,
                    volume=r.volume,
                )
                for r in rows
            ]

    def get_latest_candle_ts(self, symbol: str, resolution: str) -> int | None:
        with self.session() as sess:
            stmt = (
                select(CandleRow.timestamp)
                .where(CandleRow.symbol == symbol, CandleRow.resolution == resolution)
                .order_by(CandleRow.timestamp.desc())
                .limit(1)
            )
            return sess.scalar(stmt)

    def log_audit(
        self,
        event_type: str,
        message: str,
        symbol: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        with self.session() as sess:
            sess.add(
                AuditLogRow(
                    event_type=event_type,
                    symbol=symbol,
                    message=message,
                    details_json=json.dumps(details or {}, default=str),
                )
            )

    def upsert_zone(self, row: ZoneRow) -> None:
        with self.session() as sess:
            sess.merge(row)

    def save_signal(self, row: SignalRow) -> None:
        with self.session() as sess:
            sess.merge(row)

    def save_order(self, row: OrderRow) -> None:
        with self.session() as sess:
            sess.merge(row)

    def save_trade(self, row: TradeRow) -> None:
        with self.session() as sess:
            sess.merge(row)

    def list_open_trades(self) -> list[TradeRow]:
        with self.session() as sess:
            return list(sess.scalars(select(TradeRow).where(TradeRow.status == "open")).all())

    def list_trades(self, limit: int = 200) -> list[TradeRow]:
        with self.session() as sess:
            stmt = select(TradeRow).order_by(TradeRow.opened_at.desc()).limit(limit)
            return list(sess.scalars(stmt).all())

    def list_open_orders(self) -> list[OrderRow]:
        with self.session() as sess:
            stmt = select(OrderRow).where(OrderRow.state.in_(["open", "pending"]))
            return list(sess.scalars(stmt).all())

    def list_zones(self, symbol: str | None = None, state: str | None = None) -> list[ZoneRow]:
        with self.session() as sess:
            stmt = select(ZoneRow)
            if symbol is not None:
                stmt = stmt.where(ZoneRow.symbol == symbol)
            if state is not None:
                stmt = stmt.where(ZoneRow.state == state)
            stmt = stmt.order_by(ZoneRow.created_ts.desc())
            return list(sess.scalars(stmt).all())

    def list_signals(self, limit: int = 100) -> list[SignalRow]:
        with self.session() as sess:
            stmt = select(SignalRow).order_by(SignalRow.created_ts.desc()).limit(limit)
            return list(sess.scalars(stmt).all())

    def list_audit_logs(self, limit: int = 100) -> list[AuditLogRow]:
        with self.session() as sess:
            stmt = select(AuditLogRow).order_by(AuditLogRow.ts.desc()).limit(limit)
            return list(sess.scalars(stmt).all())

    def get_admin_user(self, username: str | None = None) -> AdminUserRow | None:
        with self.session() as sess:
            stmt = select(AdminUserRow)
            if username is not None:
                stmt = stmt.where(AdminUserRow.username == username)
            return sess.scalar(stmt.limit(1))

    def save_admin_user(self, row: AdminUserRow) -> None:
        with self.session() as sess:
            sess.merge(row)

    def get_setting(self, key: str, default: Any = None) -> Any:
        with self.session() as sess:
            row = sess.get(AppSettingRow, key)
            if row is None:
                return default
            return json.loads(row.value_json)

    def set_setting(self, key: str, value: Any) -> None:
        with self.session() as sess:
            sess.merge(AppSettingRow(key=key, value_json=json.dumps(value, default=str)))
