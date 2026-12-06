"""Phase 8-10 tests: FastAPI endpoints, risk config validation, kill switch, Telegram auth, Live safety gate."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from delta_autopilot.api.app import create_app
from delta_autopilot.api.state import BotRuntimeState
from delta_autopilot.config.schema import AppConfig, load_config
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
async def test_whatsapp_multi_member_broadcast_and_max_3_limit(tmp_path: Path) -> None:
    import httpx
    import json
    import pyotp

    cfg = load_config("config/config.yaml")
    assert cfg.whatsapp.enabled is True
    assert cfg.whatsapp.provider == "waha"
    assert cfg.whatsapp.max_members == 3
    assert cfg.whatsapp.alert_symbols == ["BTCUSD", "ETHUSD", "PAXGUSD"]

    captured: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((str(req.url), json.loads(req.content.decode())))
        return httpx.Response(200, json={"id": "msg_1"})

    # Test broadcasting to 3 member numbers via WAHA
    wa = WhatsAppNotifier(
        provider="waha",
        to_numbers=["+919766400584", "+919800000001", "+919800000002"],
        waha_base_url="http://localhost:3000",
        transport=httpx.MockTransport(handler),
    )
    res = await wa.send_text_detailed("BTCUSD 1:2 setup ready!")
    assert len(res) == 3
    assert all(res.values())
    assert [c[1]["chatId"] for c in captured] == [
        "919766400584@c.us",
        "919800000001@c.us",
        "919800000002@c.us",
    ]

    # Test /admin/whatsapp-link saves up to 3 numbers and rejects >3
    db = Database(f"sqlite:///{tmp_path / 'wa_members.db'}")
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=10.0)
    app = create_app(BotRuntimeState(cfg=cfg, db=db, risk_engine=re, running=True))
    client = TestClient(app)
    setup = client.post("/admin/setup", json={"username": "admin", "password": "StrongPassword!123"})
    sec = setup.json()["totp_secret"]
    act = client.post("/admin/verify-2fa-setup", json={"username": "admin", "totp_code": pyotp.TOTP(sec).now()})
    headers = {"Authorization": f"Bearer {act.json()['session_token']}"}

    too_many = client.post(
        "/admin/whatsapp-link",
        headers=headers,
        json={"provider": "waha", "member_numbers": ["+911111111111", "+912222222222", "+913333333333", "+914444444444"], "send_test": False},
    )
    assert too_many.status_code == 422

    ok_link = client.post(
        "/admin/whatsapp-link",
        headers=headers,
        json={"provider": "waha", "member_numbers": ["+919766400584", "+919800000001", "+919800000002"], "send_test": False},
    )
    assert ok_link.status_code == 200
    assert len(ok_link.json()["member_numbers"]) == 3
    assert len(client.get("/admin/whatsapp-status").json()["member_numbers"]) == 3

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
async def test_whatsapp_multi_member_broadcast_and_max_3_limit(tmp_path: Path) -> None:
    import httpx
    import json
    import pyotp

    cfg = load_config("config/config.yaml")
    assert cfg.whatsapp.enabled is True
    assert cfg.whatsapp.provider == "waha"
    assert cfg.whatsapp.max_members == 3
    assert cfg.whatsapp.alert_symbols == ["BTCUSD", "ETHUSD", "PAXGUSD"]

    captured: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((str(req.url), json.loads(req.content.decode())))
        return httpx.Response(200, json={"id": "msg_1"})

    # Test broadcasting to 3 member numbers via WAHA
    wa = WhatsAppNotifier(
        provider="waha",
        to_numbers=["+919766400584", "+919800000001", "+919800000002"],
        waha_base_url="http://localhost:3000",
        transport=httpx.MockTransport(handler),
    )
    res = await wa.send_text_detailed("BTCUSD 1:2 setup ready!")
    assert len(res) == 3
    assert all(res.values())
    assert [c[1]["chatId"] for c in captured] == [
        "919766400584@c.us",
        "919800000001@c.us",
        "919800000002@c.us",
    ]

    # Test /admin/whatsapp-link saves up to 3 numbers and rejects >3
    db = Database(f"sqlite:///{tmp_path / 'wa_members.db'}")
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=10.0)
    app = create_app(BotRuntimeState(cfg=cfg, db=db, risk_engine=re, running=True))
    client = TestClient(app)
    setup = client.post("/admin/setup", json={"username": "admin", "password": "StrongPassword!123"})
    sec = setup.json()["totp_secret"]
    act = client.post("/admin/verify-2fa-setup", json={"username": "admin", "totp_code": pyotp.TOTP(sec).now()})
    headers = {"Authorization": f"Bearer {act.json()['session_token']}"}

    too_many = client.post(
        "/admin/whatsapp-link",
        headers=headers,
        json={"provider": "waha", "member_numbers": ["+911111111111", "+912222222222", "+913333333333", "+914444444444"], "send_test": False},
    )
    assert too_many.status_code == 422

    ok_link = client.post(
        "/admin/whatsapp-link",
        headers=headers,
        json={"provider": "waha", "member_numbers": ["+919766400584", "+919800000001", "+919800000002"], "send_test": False},
    )
    assert ok_link.status_code == 200
    assert len(ok_link.json()["member_numbers"]) == 3
    assert len(client.get("/admin/whatsapp-status").json()["member_numbers"]) == 3
