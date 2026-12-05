"""Phase 8-10 tests: FastAPI endpoints, risk config validation, kill switch, Telegram auth, Live safety gate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from delta_autopilot.api.app import create_app
from delta_autopilot.api.state import BotRuntimeState
from delta_autopilot.config.schema import AppConfig
from delta_autopilot.data.db import Database
from delta_autopilot.data.models import TradeRow, ZoneRow
from delta_autopilot.main import enforce_live_safety_gate
from delta_autopilot.notifications.telegram_bot import TelegramNotifier
from delta_autopilot.notifications.whatsapp_notifier import WhatsAppNotifier
from delta_autopilot.risk.engine import RiskEngine


def _test_state(tmp_path: Path) -> BotRuntimeState:
    cfg = AppConfig()
    db = Database(f"sqlite:///{tmp_path / 'api.db'}")
    db.upsert_zone(
        ZoneRow(
            zone_id="z1",
            symbol="BTCUSD",
            timeframe="4h",
            pattern="DBR",
            direction="demand",
            proximal=42000.0,
            distal=41600.0,
            created_ts=1_700_000_000,
            score=82.5,
            touches=0,
            state="fresh",
        )
    )
    db.save_trade(
        TradeRow(
            trade_id="t1",
            symbol="BTCUSD",
            direction="long",
            entry_price=42000.0,
            size=5,
            remaining_size=5,
            leverage=50.0,
            sl_price=41550.0,
            tp1_price=42450.0,
            tp2_price=42900.0,
            realized_pnl=2.5,
            status="closed",
        )
    )
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=10.0)
    return BotRuntimeState(cfg=cfg, db=db, risk_engine=re, running=True)


def test_fastapi_endpoints_validation_and_kill_switch(tmp_path: Path) -> None:
    rt = _test_state(tmp_path)
    app = create_app(rt)
    client = TestClient(app)

    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/status").json()["equity_usd"] == 10.0
    assert len(client.get("/zones").json()) == 1
    assert client.get("/pnl").json()["total_realized_pnl"] == 2.5

    # Invalid risk config (target_leverage > max_leverage) must return 422
    bad_risk = client.post("/control/risk", json={"target_leverage": 150.0, "max_leverage": 100.0})
    assert bad_risk.status_code == 422

    # Valid risk update
    ok_risk = client.post("/control/risk", json={"target_leverage": 75.0})
    assert ok_risk.status_code == 200
    assert ok_risk.json()["target_leverage"] == 75.0

    # Pause & resume
    assert client.post("/control/pause").json()["paused"] is True
    assert client.post("/control/resume").json()["paused"] is False

    # Kill switch
    ks = client.post("/kill", json={"reason": "test_ui_kill"})
    assert ks.status_code == 200
    assert ks.json()["kill_switch_active"] is True
    assert rt.risk_engine.state.kill_switch_active is True


@pytest.mark.asyncio
async def test_telegram_authorization_and_commands(tmp_path: Path) -> None:
    rt = _test_state(tmp_path)
    tg = TelegramNotifier(bot_token="123:ABC", chat_id="99999", state=rt)

    # Unauthorized chat ID must be ignored
    unauth_msg = AsyncMock()
    unauth_update = SimpleNamespace(effective_chat=SimpleNamespace(id=11111), message=unauth_msg)
    await tg._cmd_pause(unauth_update, None)  # type: ignore[arg-type]
    assert rt.risk_engine.state.manual_pause is False
    unauth_msg.reply_text.assert_not_awaited()

    # Authorized chat ID executes /pause and /kill
    auth_msg = AsyncMock()
    auth_update = SimpleNamespace(effective_chat=SimpleNamespace(id=99999), message=auth_msg)
    await tg._cmd_pause(auth_update, None)  # type: ignore[arg-type]
    assert rt.risk_engine.state.manual_pause is True
    await tg._cmd_kill(auth_update, None)  # type: ignore[arg-type]
    assert rt.risk_engine.state.kill_switch_active is True


def test_live_mode_safety_gate() -> None:
    cfg = AppConfig()
    with pytest.raises(RuntimeError, match="live_trading_enabled"):
        enforce_live_safety_gate(cfg, "I UNDERSTAND LIVE TRADING RISK")


@pytest.mark.asyncio
async def test_whatsapp_setup_and_retest_confirmed_alerts() -> None:
    import httpx
    import json

    sent_bodies: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        sent_bodies.append(body["text"]["body"])
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    wa = WhatsAppNotifier(
        provider="meta",
        to_number="+919999999999",
        meta_phone_number_id="12345",
        meta_access_token="tok_test",
        transport=httpx.MockTransport(handler),
    )
    ok1 = await wa.notify_trade_setup(
        zone_id="z_btc_1",
        symbol="BTCUSD",
        direction="long",
        pattern="DBR",
        score=86.0,
        proximal=42000.0,
        distal=41600.0,
        entry=42000.0,
        sl=41550.0,
        tp1=42450.0,
        tp2=42900.0,
        rr_ratio=2.0,
        lots=5,
        leverage=50.0,
    )
    # Duplicate zone setup alert must be deduplicated
    ok1_dup = await wa.notify_trade_setup(
        zone_id="z_btc_1",
        symbol="BTCUSD",
        direction="long",
        pattern="DBR",
        score=86.0,
        proximal=42000.0,
        distal=41600.0,
        entry=42000.0,
        sl=41550.0,
        tp1=42450.0,
        tp2=42900.0,
        rr_ratio=2.0,
        lots=5,
        leverage=50.0,
    )
    ok2 = await wa.notify_retest_confirmed(
        trade_key="trd_1",
        symbol="BTCUSD",
        direction="long",
        pattern="DBR",
        confirm_reason="bullish_engulfing",
        entry=42000.0,
        sl=41550.0,
        tp1=42450.0,
        tp2=42900.0,
        rr_ratio=2.0,
        lots=5,
        leverage=50.0,
        risk_usd=2.25,
    )
    assert ok1 is True
    assert ok1_dup is False
    assert ok2 is True
    assert len(sent_bodies) == 2
    assert "4H S&D TRADE SETUP" in sent_bodies[0]
    assert "1:2.0 RR" in sent_bodies[0]
    assert "RETEST CONFIRMED" in sent_bodies[1]
    assert "Stop Loss: *41550.0*" in sent_bodies[1]


@pytest.mark.asyncio
async def test_whatsapp_callmebot_and_btc_eth_gold_alert_symbols() -> None:
    import httpx
    from delta_autopilot.config import load_config

    cfg = load_config("config/config.yaml")
    assert cfg.whatsapp.enabled is True
    assert cfg.whatsapp.alert_symbols == ["BTCUSD", "ETHUSD", "PAXGUSD"]

    called_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        return httpx.Response(200, text="Message queued")

    wa = WhatsAppNotifier(
        provider="callmebot",
        to_number="+919999999999",
        callmebot_apikey="cb_key_123",
        transport=httpx.MockTransport(handler),
    )
    ok = await wa.notify_trade_setup(
        zone_id="z_gold_1",
        symbol="PAXGUSD",
        direction="long",
        pattern="DBR",
        score=95.9,
        proximal=3638.7,
        distal=3609.0,
        entry=3638.7,
        sl=3604.98,
        tp1=3672.42,
        tp2=3706.14,
        rr_ratio=2.0,
        lots=1,
        leverage=50.0,
    )
    assert ok is True
    assert len(called_urls) == 1
    assert "api.callmebot.com/whatsapp.php" in called_urls[0]
    assert "PAXGUSD" in called_urls[0]


@pytest.mark.asyncio
async def test_whatsapp_waha_phone_only_delivery() -> None:
    import httpx
    import json

    captured = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((str(req.url), json.loads(req.content.decode())))
        return httpx.Response(200, json={"id": "msg_1"})

    wa = WhatsAppNotifier(
        provider="waha",
        to_number="+919766400584",
        waha_base_url="http://localhost:3000",
        transport=httpx.MockTransport(handler),
    )
    ok = await wa.send_text("BTCUSD 1:2 setup ready!")
    assert ok is True
    assert captured[0][0] == "http://localhost:3000/api/sendText"
    assert captured[0][1]["chatId"] == "919766400584@c.us"

    cfg.trading.live_trading_enabled = True
    with pytest.raises(RuntimeError, match="Confirmation phrase mismatch"):
        enforce_live_safety_gate(cfg, "wrong phrase")

    enforce_live_safety_gate(cfg, "I UNDERSTAND LIVE TRADING RISK")


@pytest.mark.asyncio
async def test_whatsapp_setup_and_retest_confirmed_alerts() -> None:
    import httpx
    import json

    sent_bodies: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        sent_bodies.append(body["text"]["body"])
        return httpx.Response(200, json={"messages": [{"id": "wamid.1"}]})

    wa = WhatsAppNotifier(
        provider="meta",
        to_number="+919999999999",
        meta_phone_number_id="12345",
        meta_access_token="tok_test",
        transport=httpx.MockTransport(handler),
    )
    ok1 = await wa.notify_trade_setup(
        zone_id="z_btc_1",
        symbol="BTCUSD",
        direction="long",
        pattern="DBR",
        score=86.0,
        proximal=42000.0,
        distal=41600.0,
        entry=42000.0,
        sl=41550.0,
        tp1=42450.0,
        tp2=42900.0,
        rr_ratio=2.0,
        lots=5,
        leverage=50.0,
    )
    # Duplicate zone setup alert must be deduplicated
    ok1_dup = await wa.notify_trade_setup(
        zone_id="z_btc_1",
        symbol="BTCUSD",
        direction="long",
        pattern="DBR",
        score=86.0,
        proximal=42000.0,
        distal=41600.0,
        entry=42000.0,
        sl=41550.0,
        tp1=42450.0,
        tp2=42900.0,
        rr_ratio=2.0,
        lots=5,
        leverage=50.0,
    )
    ok2 = await wa.notify_retest_confirmed(
        trade_key="trd_1",
        symbol="BTCUSD",
        direction="long",
        pattern="DBR",
        confirm_reason="bullish_engulfing",
        entry=42000.0,
        sl=41550.0,
        tp1=42450.0,
        tp2=42900.0,
        rr_ratio=2.0,
        lots=5,
        leverage=50.0,
        risk_usd=2.25,
    )
    assert ok1 is True
    assert ok1_dup is False
    assert ok2 is True
    assert len(sent_bodies) == 2
    assert "4H S&D TRADE SETUP" in sent_bodies[0]
    assert "1:2.0 RR" in sent_bodies[0]
    assert "RETEST CONFIRMED" in sent_bodies[1]
    assert "Stop Loss: *41550.0*" in sent_bodies[1]


@pytest.mark.asyncio
async def test_whatsapp_callmebot_and_btc_eth_gold_alert_symbols() -> None:
    import httpx
    from delta_autopilot.config import load_config

    cfg = load_config("config/config.yaml")
    assert cfg.whatsapp.enabled is True
    assert cfg.whatsapp.alert_symbols == ["BTCUSD", "ETHUSD", "PAXGUSD"]

    called_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        called_urls.append(str(req.url))
        return httpx.Response(200, text="Message queued")

    wa = WhatsAppNotifier(
        provider="callmebot",
        to_number="+919999999999",
        callmebot_apikey="cb_key_123",
        transport=httpx.MockTransport(handler),
    )
    ok = await wa.notify_trade_setup(
        zone_id="z_gold_1",
        symbol="PAXGUSD",
        direction="long",
        pattern="DBR",
        score=95.9,
        proximal=3638.7,
        distal=3609.0,
        entry=3638.7,
        sl=3604.98,
        tp1=3672.42,
        tp2=3706.14,
        rr_ratio=2.0,
        lots=1,
        leverage=50.0,
    )
    assert ok is True
    assert len(called_urls) == 1
    assert "api.callmebot.com/whatsapp.php" in called_urls[0]
    assert "PAXGUSD" in called_urls[0]


@pytest.mark.asyncio
async def test_whatsapp_waha_phone_only_delivery() -> None:
    import httpx
    import json

    captured = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((str(req.url), json.loads(req.content.decode())))
        return httpx.Response(200, json={"id": "msg_1"})

    wa = WhatsAppNotifier(
        provider="waha",
        to_number="+919766400584",
        waha_base_url="http://localhost:3000",
        transport=httpx.MockTransport(handler),
    )
    ok = await wa.send_text("BTCUSD 1:2 setup ready!")
    assert ok is True
    assert captured[0][0] == "http://localhost:3000/api/sendText"
    assert captured[0][1]["chatId"] == "919766400584@c.us"
