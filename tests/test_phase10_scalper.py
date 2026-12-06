"""Phase 10 tests: 15m Quick Scalping engine & instant scalp trade API endpoint."""

from __future__ import annotations

from pathlib import Path

import pandas as pd
from fastapi.testclient import TestClient

from delta_autopilot.api.app import create_app
from delta_autopilot.api.state import BotRuntimeState
from delta_autopilot.config.schema import AppConfig
from delta_autopilot.data.db import Database
from delta_autopilot.execution.order_manager import OrderManager
from delta_autopilot.execution.paper_broker import PaperBroker
from delta_autopilot.risk.engine import RiskEngine
from delta_autopilot.strategy.scalper import scan_15m_scalps
from tests.test_phase6_execution import StubMarketFeed


def _make_15m_bullish_df() -> pd.DataFrame:
    t0 = 1_700_000_000
    rows = []
    px = 42000.0
    for i in range(45):
        if i == 43:
            # Bearish pullback bar
            o, h, l, c, v = px, px + 20, px - 90, px - 60, 120.0
        elif i == 44:
            # Bullish engulfing bounce above EMA9/21
            o, h, l, c, v = px - 65, px + 80, px - 70, px + 70, 260.0
        else:
            o = px
            c = px + (25.0 if i % 2 == 0 else -10.0)
            h = max(o, c) + 20.0
            l = min(o, c) - 20.0
            v = 100.0
        px = c
        rows.append({"timestamp": t0 + i * 900, "open": o, "high": h, "low": l, "close": c, "volume": v})
    return pd.DataFrame(rows)


def test_15m_scalper_detects_long_setup_with_1_to_2_rr() -> None:
    cfg = AppConfig()
    cfg.trading.symbols = ["BTCUSD"]
    df_15m = _make_15m_bullish_df()
    scalps = scan_15m_scalps({"BTCUSD": df_15m}, cfg)
    assert len(scalps) == 1
    sc = scalps[0]
    assert sc.signal == "SCALP_LONG"
    assert sc.rr_ratio == 2.0
    assert sc.stop_loss < sc.entry_price < sc.tp1_price < sc.tp2_price


def test_instant_scalp_trade_endpoint_executes_paper_order_with_risk_guard(tmp_path: Path) -> None:
    cfg = AppConfig()
    db = Database(f"sqlite:///{tmp_path / 'scalp.db'}")
    feed = StubMarketFeed()
    paper = PaperBroker(feed, initial_equity=10.0)
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=10.0)
    om = OrderManager(paper, db, re, cfg)
    app = create_app(BotRuntimeState(cfg=cfg, db=db, risk_engine=re, order_manager=om, running=True))
    client = TestClient(app)

    # Tight SL safe for 5 lots @ 50x on $10 -> approved and filled immediately
    ok_resp = client.post(
        "/scalp/instant-trade",
        json={
            "symbol": "BTCUSD",
            "direction": "long",
            "entry_price": 42000.0,
            "stop_loss": 41700.0,
            "tp1_price": 42300.0,
            "tp2_price": 42600.0,
            "lots": 5,
            "order_type": "market_order",
        },
    )
    assert ok_resp.status_code == 200
    data = ok_resp.json()
    assert data["submitted"] is True
    assert data["size"] == 5

    # Duplicate trade on same symbol or wide SL must be vetoed by RiskEngine
    bad_resp = client.post(
        "/scalp/instant-trade",
        json={
            "symbol": "BTCUSD",
            "direction": "long",
            "entry_price": 42000.0,
            "stop_loss": 41000.0,
            "tp1_price": 43000.0,
            "tp2_price": 44000.0,
            "lots": 5,
            "order_type": "market_order",
        },
    )
    assert bad_resp.status_code == 400
    assert "RiskEngine veto" in bad_resp.json()["detail"]
