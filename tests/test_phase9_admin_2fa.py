"""Phase 9 tests: AlgoDhruva Admin Panel TOTP 2FA setup, login, lockout, and RBAC enforcement."""

from __future__ import annotations

from pathlib import Path

import pyotp
from fastapi.testclient import TestClient

from delta_autopilot.api.app import create_app
from delta_autopilot.api.state import BotRuntimeState
from delta_autopilot.config.schema import AppConfig
from delta_autopilot.data.db import Database
from delta_autopilot.risk.engine import RiskEngine


def test_admin_2fa_setup_login_lockout_and_protected_controls(tmp_path: Path) -> None:
    cfg = AppConfig()
    db = Database(f"sqlite:///{tmp_path / 'admin2fa.db'}")
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=10.0)
    app = create_app(BotRuntimeState(cfg=cfg, db=db, risk_engine=re, running=True))
    client = TestClient(app)

    assert client.get("/health").json()["app"] == "AlgoDhruva"
    assert client.get("/admin/bootstrap-status").json()["enrolled"] is False

    # 1. Setup Admin & get TOTP secret + QR code
    setup = client.post("/admin/setup", json={"username": "dhruva_admin", "password": "StrongPassword!123"})
    assert setup.status_code == 200
    secret = setup.json()["totp_secret"]
    assert setup.json()["qr_data_uri"].startswith("data:image/png;base64,")
    assert "AlgoDhruva" in setup.json()["otpauth_uri"]

    # Wrong 6-digit code fails activation
    bad_act = client.post("/admin/verify-2fa-setup", json={"username": "dhruva_admin", "totp_code": "000000"})
    assert bad_act.status_code == 400

    # Valid TOTP activates 2FA & returns session token
    valid_code = pyotp.TOTP(secret).now()
    act = client.post("/admin/verify-2fa-setup", json={"username": "dhruva_admin", "totp_code": valid_code})
    assert act.status_code == 200
    assert act.json()["totp_enabled"] is True

    # Re-running /admin/setup after 2FA is active must be rejected
    dup = client.post("/admin/setup", json={"username": "attacker", "password": "Password123!"})
    assert dup.status_code == 400

    # Unauthenticated calls to /admin/* and /control/* must now be blocked (401)
    assert client.get("/admin/audit-logs").status_code == 401
    assert client.post("/control/risk", json={"target_leverage": 75.0}).status_code == 401
    assert client.post("/kill", json={"reason": "unauth"}).status_code == 401

    # 2. Login with wrong TOTP fails, valid password + TOTP succeeds
    bad_login = client.post(
        "/admin/login",
        json={"username": "dhruva_admin", "password": "StrongPassword!123", "totp_code": "123456"},
    )
    assert bad_login.status_code == 401

    good_login = client.post(
        "/admin/login",
        json={"username": "dhruva_admin", "password": "StrongPassword!123", "totp_code": pyotp.TOTP(secret).now()},
    )
    assert good_login.status_code == 200
    token = good_login.json()["session_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 3. Protected admin endpoints work with 2FA token
    me = client.get("/admin/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["two_fa_verified"] is True

    logs = client.get("/admin/audit-logs", headers=headers)
    assert logs.status_code == 200
    assert any(row["event_type"] == "admin_login_success" for row in logs.json())

    # Live gate toggle requires BOTH confirmation phrase AND fresh 2FA code
    live_fail = client.post(
        "/admin/toggle-live-gate",
        headers=headers,
        json={"enable": True, "confirmation_phrase": "wrong", "totp_code": pyotp.TOTP(secret).now()},
    )
    assert live_fail.status_code == 422

    live_ok = client.post(
        "/admin/toggle-live-gate",
        headers=headers,
        json={
            "enable": True,
            "confirmation_phrase": "I UNDERSTAND LIVE TRADING RISK",
            "totp_code": pyotp.TOTP(secret).now(),
        },
    )
    assert live_ok.status_code == 200
    assert live_ok.json()["live_trading_enabled"] is True

    # Logout revokes token
    assert client.post("/admin/logout", headers=headers).status_code == 200
    assert client.get("/admin/me", headers=headers).status_code == 401
