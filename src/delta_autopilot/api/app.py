"""FastAPI control, monitoring, and 2FA-protected Admin backend for AlgoDhruva."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

from delta_autopilot.api.admin_auth import AdminAuthManager
from delta_autopilot.api.state import BotRuntimeState
from delta_autopilot.config.schema import RiskConfig
from delta_autopilot.exchange.base import ProductSpec
from delta_autopilot.exchange.rest_client import ENVIRONMENT_URLS, DeltaAPIError, DeltaRestClient
from delta_autopilot.notifications.whatsapp_notifier import WhatsAppNotifier, parse_phone_numbers
from delta_autopilot.strategy.entry import TradeSignal


class SymbolsUpdateRequest(BaseModel):
    symbols: list[str] = Field(..., min_length=1)


class KillSwitchRequest(BaseModel):
    reason: str = "api_kill_switch"
    flatten: bool | None = None


class AdminSetupRequest(BaseModel):
    username: str = Field(..., min_length=3, max_length=64)
    password: str = Field(..., min_length=8, max_length=128)


class AdminVerify2FARequest(BaseModel):
    username: str
    totp_code: str


class AdminLoginRequest(BaseModel):
    username: str
    password: str
    totp_code: str


class AdminChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8, max_length=128)
    totp_code: str


class ToggleLiveGateRequest(BaseModel):
    enable: bool
    confirmation_phrase: str = ""
    totp_code: str


class WhatsAppLinkRequest(BaseModel):
    provider: str = "waha"
    member_numbers: list[str] = Field(default_factory=list)
    to_number: str = ""
    waha_base_url: str = ""
    send_test: bool = True


class InstantScalpTradeRequest(BaseModel):
    symbol: str
    direction: str = Field(..., pattern="^(long|short)$")
    entry_price: float = Field(..., gt=0)
    stop_loss: float = Field(..., gt=0)
    tp1_price: float = Field(..., gt=0)
    tp2_price: float = Field(..., gt=0)
    lots: int | None = Field(default=None, ge=1)
    order_type: str = Field(default="market_order", pattern="^(market_order|limit_order)$")
    trigger_reason: str = "15m_quick_scalp"


class DeltaLinkRequest(BaseModel):
    environment: str = Field(..., pattern="^(india_testnet|india_live|global_testnet|global_live)$")
    api_key: str = Field(..., min_length=6)
    api_secret: str = Field(..., min_length=6)
    save_to_env: bool = True
    auto_detect_environment: bool = True


def _mask_key(key: str) -> str:
    k = key.strip()
    if len(k) <= 8:
        return "****"
    return f"{k[:4]}****{k[-4:]}"


def _update_dotenv_vars(updates: dict[str, str], env_path: str = ".env") -> None:
    """Safely update or append key=value pairs in local .env without logging secrets."""
    from pathlib import Path

    p = Path(env_path)
    lines = p.read_text(encoding="utf-8").splitlines() if p.exists() else []
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            k = stripped.split("=", 1)[0].strip()
            if k in updates:
                new_lines.append(f"{k}={updates[k]}")
                seen.add(k)
                continue
        new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    p.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def _extract_bearer(authorization: str | None) -> str:
    if not authorization:
        return ""
    if authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return authorization.strip()


def create_app(state: BotRuntimeState) -> FastAPI:
    app = FastAPI(title="AlgoDhruva — 4H Supply & Demand Autopilot API", version="0.1.0")
    app.state.runtime = state
    auth_mgr = AdminAuthManager(state.db)
    app.state.admin_auth = auth_mgr

    def require_admin_session(
        request: Request,
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
    ) -> dict[str, Any]:
        token = x_admin_token or _extract_bearer(authorization)
        try:
            return auth_mgr.verify_session_token(token)
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    def verify_control_auth(
        request: Request,
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
    ) -> None:
        token = x_admin_token or _extract_bearer(authorization)
        status = auth_mgr.bootstrap_status()
        # Allow static API_AUTH_TOKEN when configured for headless automation
        static_token = os.getenv("API_AUTH_TOKEN", "").strip()
        if static_token and static_token != "change_me_in_production" and token == static_token:
            return
        # If Admin 2FA is enrolled, require valid 2FA-verified Admin session token
        if status["enrolled"] and status["totp_enabled"]:
            try:
                auth_mgr.verify_session_token(token)
                return
            except PermissionError as exc:
                raise HTTPException(status_code=401, detail=f"2FA Admin session required: {exc}") from exc

    @app.get("/health")
    def health() -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        return {
            "app": "AlgoDhruva",
            "status": "ok",
            "mode": rt.cfg.trading.mode,
            "running": rt.running,
            "paused": rt.risk_engine.state.manual_pause,
            "kill_switch": rt.risk_engine.state.kill_switch_active,
            "last_scan_ts": rt.last_scan_ts,
        }

    @app.get("/status")
    def status() -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        rs = rt.risk_engine.state
        return {
            "app": "AlgoDhruva",
            "mode": rt.cfg.trading.mode,
            "environment": rt.cfg.exchange.environment,
            "live_trading_enabled": rt.cfg.trading.live_trading_enabled,
            "running": rt.running,
            "paused": rs.manual_pause,
            "kill_switch_active": rs.kill_switch_active,
            "kill_switch_reason": rs.kill_switch_reason,
            "halted_reason": rs.halted_reason,
            "equity_usd": round(rs.equity, 4),
            "available_margin_usd": round(rs.available_margin, 4),
            "peak_equity_usd": rs.peak_equity,
            "consecutive_losses": rs.consecutive_losses,
            "symbols": rt.cfg.trading.symbols,
            "open_positions_count": len([p for p in rs.open_positions if p.size != 0]),
            "open_orders_count": len(rt.db.list_open_orders()),
        }

    # --- Admin & 2FA Endpoints ---
    @app.get("/admin/bootstrap-status")
    def admin_bootstrap_status() -> dict[str, Any]:
        return auth_mgr.bootstrap_status()

    @app.post("/admin/setup")
    def admin_setup(req: AdminSetupRequest) -> dict[str, str]:
        try:
            return auth_mgr.setup_admin(req.username, req.password)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/admin/verify-2fa-setup")
    def admin_verify_2fa_setup(req: AdminVerify2FARequest) -> dict[str, Any]:
        try:
            token = auth_mgr.activate_2fa(req.username, req.totp_code)
            return {"totp_enabled": True, "session_token": token}
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/admin/login")
    def admin_login(req: AdminLoginRequest) -> dict[str, Any]:
        try:
            token = auth_mgr.login(req.username, req.password, req.totp_code)
            return {"authenticated": True, "username": req.username.strip(), "session_token": token}
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc

    @app.post("/admin/logout")
    def admin_logout(
        authorization: str | None = Header(default=None),
        x_admin_token: str | None = Header(default=None),
    ) -> dict[str, bool]:
        token = x_admin_token or _extract_bearer(authorization)
        auth_mgr.revoke_token(token)
        return {"logged_out": True}

    @app.get("/admin/me")
    def admin_me(payload: dict[str, Any] = Depends(require_admin_session)) -> dict[str, Any]:
        return {"username": payload["sub"], "two_fa_verified": True, "exp": payload["exp"]}

    @app.get("/admin/audit-logs")
    def admin_audit_logs(
        limit: int = 100,
        _: dict[str, Any] = Depends(require_admin_session),
    ) -> list[dict[str, Any]]:
        rt: BotRuntimeState = app.state.runtime
        return [
            {
                "id": row.id,
                "ts": row.ts.isoformat() if row.ts else None,
                "event_type": row.event_type,
                "symbol": row.symbol,
                "message": row.message,
                "details_json": row.details_json,
            }
            for row in rt.db.list_audit_logs(limit=limit)
        ]

    @app.post("/admin/change-password")
    def admin_change_password(
        req: AdminChangePasswordRequest,
        payload: dict[str, Any] = Depends(require_admin_session),
    ) -> dict[str, bool]:
        try:
            auth_mgr.change_password(str(payload["sub"]), req.current_password, req.new_password, req.totp_code)
            return {"password_changed": True}
        except (PermissionError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/admin/toggle-live-gate")
    def admin_toggle_live_gate(
        req: ToggleLiveGateRequest,
        payload: dict[str, Any] = Depends(require_admin_session),
    ) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        if not auth_mgr.verify_fresh_totp(str(payload["sub"]), req.totp_code):
            raise HTTPException(status_code=401, detail="Invalid fresh 2FA code")
        if req.enable and req.confirmation_phrase.strip() != rt.cfg.trading.confirmation_phrase_required:
            raise HTTPException(
                status_code=422,
                detail=f"Confirmation phrase must equal '{rt.cfg.trading.confirmation_phrase_required}'",
            )
        rt.cfg.trading.live_trading_enabled = req.enable
        rt.db.log_audit(
            "admin_live_gate_toggled",
            f"Admin '{payload['sub']}' set live_trading_enabled={req.enable}",
        )
        return {"live_trading_enabled": rt.cfg.trading.live_trading_enabled}

    def _build_wa_from_state() -> WhatsAppNotifier:
        rt: BotRuntimeState = app.state.runtime
        saved = rt.db.get_setting("whatsapp", {}) or {}
        provider = str(saved.get("provider") or os.getenv("WHATSAPP_PROVIDER", rt.cfg.whatsapp.provider))
        members = saved.get("member_numbers") or rt.cfg.whatsapp.member_numbers or parse_phone_numbers(
            os.getenv("WHATSAPP_TO_NUMBERS") or os.getenv("WHATSAPP_TO_NUMBER", "")
        )
        waha_url = str(saved.get("waha_base_url") or os.getenv("WAHA_BASE_URL", "http://localhost:3000"))
        return WhatsAppNotifier(
            provider=provider,
            to_numbers=members,
            waha_base_url=waha_url,
            waha_api_key=os.getenv("WAHA_API_KEY", ""),
            meta_phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
            meta_access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
            twilio_account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
            twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
            twilio_from_number=os.getenv("TWILIO_WHATSAPP_FROM", ""),
        )

    @app.get("/admin/whatsapp-status")
    def admin_whatsapp_status() -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        saved = rt.db.get_setting("whatsapp", {}) or {}
        members = saved.get("member_numbers") or rt.cfg.whatsapp.member_numbers or parse_phone_numbers(
            os.getenv("WHATSAPP_TO_NUMBERS") or os.getenv("WHATSAPP_TO_NUMBER", "")
        )
        return {
            "enabled": rt.cfg.whatsapp.enabled,
            "provider": saved.get("provider") or os.getenv("WHATSAPP_PROVIDER", rt.cfg.whatsapp.provider),
            "member_numbers": members,
            "max_members": rt.cfg.whatsapp.max_members,
            "alert_symbols": rt.cfg.whatsapp.alert_symbols,
            "waha_base_url": saved.get("waha_base_url") or os.getenv("WAHA_BASE_URL", "http://localhost:3000"),
        }

    @app.post("/admin/test-whatsapp")
    async def admin_test_whatsapp(
        payload: dict[str, Any] = Depends(require_admin_session),
    ) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        wa = _build_wa_from_state()
        if not wa.enabled:
            raise HTTPException(status_code=400, detail="Add 1-3 member numbers and configure WhatsApp gateway first")
        results = await wa.send_text_detailed(
            "✅ AlgoDhruva Test Alert: Watching BTC, ETH & Gold 4H S&D setups (1:2+ RR)."
        )
        if not any(results.values()):
            raise HTTPException(status_code=502, detail=f"WhatsApp gateway failed for members: {results}")
        rt.db.log_audit("admin_test_whatsapp", f"Test WhatsApp alert sent by '{payload['sub']}' -> {list(results.keys())}")
        return {"sent": True, "delivery": results, "symbols": rt.cfg.whatsapp.alert_symbols}

    @app.post("/admin/whatsapp-link")
    async def admin_whatsapp_link(
        req: WhatsAppLinkRequest,
        payload: dict[str, Any] = Depends(require_admin_session),
    ) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        provider = req.provider.lower().strip()
        if provider not in {"waha", "meta", "twilio"}:
            raise HTTPException(status_code=422, detail="Supported providers: waha, meta, twilio")

        raw_list = list(req.member_numbers)
        if req.to_number:
            raw_list.extend(parse_phone_numbers(req.to_number))
        members = parse_phone_numbers(raw_list)
        if not members:
            raise HTTPException(status_code=422, detail="Enter at least 1 valid phone number with country code (e.g. +919766400584)")
        if len(members) > rt.cfg.whatsapp.max_members:
            raise HTTPException(status_code=422, detail=f"Maximum {rt.cfg.whatsapp.max_members} member numbers allowed")

        waha_url = req.waha_base_url.strip() or os.getenv("WAHA_BASE_URL", "http://localhost:3000")
        rt.cfg.whatsapp.enabled = True
        rt.cfg.whatsapp.provider = provider  # type: ignore[assignment]
        rt.cfg.whatsapp.member_numbers = members
        rt.db.set_setting(
            "whatsapp",
            {"provider": provider, "member_numbers": members, "waha_base_url": waha_url},
        )
        os.environ["WHATSAPP_PROVIDER"] = provider
        os.environ["WHATSAPP_TO_NUMBERS"] = ",".join(members)
        if waha_url:
            os.environ["WAHA_BASE_URL"] = waha_url
        _update_dotenv_vars(
            {
                "WHATSAPP_PROVIDER": provider,
                "WHATSAPP_TO_NUMBERS": ",".join(members),
                "WAHA_BASE_URL": waha_url,
            }
        )

        rt.db.log_audit("admin_whatsapp_linked", f"Admin '{payload['sub']}' linked {len(members)} WhatsApp member(s) via {provider}")
        delivery: dict[str, bool] = {}
        if req.send_test:
            wa = _build_wa_from_state()
            if wa.enabled:
                delivery = await wa.send_text_detailed(
                    "✅ AlgoDhruva linked! You will receive BTC, ETH & Gold 4H S&D alerts (1:2+ RR)."
                )
        return {"linked": True, "provider": provider, "member_numbers": members, "delivery": delivery}

    @app.get("/admin/delta-status")
    def admin_delta_status(
        _: dict[str, Any] = Depends(require_admin_session),
    ) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        key = os.getenv("DELTA_API_KEY", "").strip()
        secret = os.getenv("DELTA_API_SECRET", "").strip()
        configured = bool(key and secret and key != "your_api_key_here" and secret != "your_api_secret_here")
        env_name = rt.cfg.exchange.environment
        return {
            "configured": configured,
            "environment": env_name,
            "rest_base_url": ENVIRONMENT_URLS[env_name]["rest"],
            "masked_api_key": _mask_key(key) if configured else None,
            "mode": rt.cfg.trading.mode,
            "live_trading_enabled": rt.cfg.trading.live_trading_enabled,
        }

    @app.post("/admin/delta-link")
    async def admin_delta_link(
        req: DeltaLinkRequest,
        payload: dict[str, Any] = Depends(require_admin_session),
    ) -> dict[str, Any]:
        """Verify Delta Exchange API credentials live and link account securely."""
        rt: BotRuntimeState = app.state.runtime
        clean_key = req.api_key.strip().strip('"').strip("'")
        clean_secret = req.api_secret.strip().strip('"').strip("'")

        envs_to_try = [req.environment]
        if req.auto_detect_environment:
            for alt in ("india_live", "india_testnet", "global_live", "global_testnet"):
                if alt not in envs_to_try:
                    envs_to_try.append(alt)

        chosen_env = req.environment
        balances = []
        positions = []
        last_err: DeltaAPIError | None = None

        for env_candidate in envs_to_try:
            rest_url = ENVIRONMENT_URLS[env_candidate]["rest"]
            client = DeltaRestClient(base_url=rest_url, api_key=clean_key, api_secret=clean_secret, max_retries=1)
            try:
                balances = await client.fetch_balances()
                positions = await client.fetch_positions()
                chosen_env = env_candidate
                last_err = None
                break
            except DeltaAPIError as exc:
                last_err = exc
                # Stop probing other environments if key was recognized (e.g. bad signature or IP block)
                if exc.code != "invalid_api_key":
                    chosen_env = env_candidate
                    break
            finally:
                await client.close()

        if last_err is not None:
            hint = ""
            if last_err.code == "invalid_api_key":
                hint = (
                    " (Key was rejected as invalid_api_key across checked Delta environments. "
                    "Verify you pasted the exact API Key—not API Secret—and created it on Delta Exchange India or Testnet.)"
                )
            elif last_err.code == "expired_signature":
                hint = " (Check system clock NTP sync; Delta requires timestamp within 5 seconds of UTC.)"
            rt.db.log_audit("delta_link_failed", f"Delta verification failed ({chosen_env}): {last_err}")
            raise HTTPException(status_code=400, detail=f"Delta verification failed on {chosen_env}: {last_err}{hint}")

        rest_url = ENVIRONMENT_URLS[chosen_env]["rest"]
        rt.cfg.exchange.environment = chosen_env  # type: ignore[assignment]
        os.environ["DELTA_ENVIRONMENT"] = chosen_env
        os.environ["DELTA_API_KEY"] = clean_key
        os.environ["DELTA_API_SECRET"] = clean_secret
        if req.save_to_env:
            _update_dotenv_vars(
                {
                    "DELTA_ENVIRONMENT": chosen_env,
                    "DELTA_API_KEY": clean_key,
                    "DELTA_API_SECRET": clean_secret,
                }
            )

        usd_bal = next((b for b in balances if b.asset_symbol.upper() in {"USD", "USDT", "USDC"}), None)
        if usd_bal is not None:
            rt.risk_engine.state.equity = usd_bal.balance
            rt.risk_engine.state.available_margin = usd_bal.available_balance

        masked = _mask_key(clean_key)
        rt.db.log_audit(
            "delta_account_linked",
            f"Admin '{payload['sub']}' linked Delta Exchange ({chosen_env}, key={masked})",
        )
        return {
            "connected": True,
            "environment": chosen_env,
            "rest_base_url": rest_url,
            "masked_api_key": masked,
            "balances": [
                {"asset": b.asset_symbol, "balance": b.balance, "available": b.available_balance}
                for b in balances
            ],
            "open_positions_count": len(positions),
        }

    # --- Market & Portfolio Views ---
    @app.get("/positions")
    def positions() -> list[dict[str, Any]]:
        rt: BotRuntimeState = app.state.runtime
        return [
            {
                "product_id": p.product_id,
                "symbol": p.product_symbol,
                "size": p.size,
                "side": "long" if p.size > 0 else "short",
                "entry_price": p.entry_price,
                "mark_price": p.mark_price,
                "unrealized_pnl": round(p.unrealized_pnl, 4),
                "margin": round(p.margin, 4),
                "leverage": p.leverage,
            }
            for p in rt.risk_engine.state.open_positions
            if p.size != 0
        ]

    @app.get("/orders")
    def orders() -> list[dict[str, Any]]:
        rt: BotRuntimeState = app.state.runtime
        return [
            {
                "client_order_id": o.client_order_id,
                "exchange_order_id": o.exchange_order_id,
                "symbol": o.symbol,
                "side": o.side,
                "size": o.size,
                "unfilled_size": o.unfilled_size,
                "order_type": o.order_type,
                "role": o.role,
                "state": o.state,
                "limit_price": o.limit_price,
                "stop_price": o.stop_price,
                "reduce_only": o.reduce_only,
            }
            for o in rt.db.list_open_orders()
        ]

    @app.get("/zones")
    def zones(symbol: str | None = None, state_filter: str | None = None) -> list[dict[str, Any]]:
        rt: BotRuntimeState = app.state.runtime
        rows = rt.db.list_zones(symbol=symbol, state=state_filter)
        return [
            {
                "zone_id": z.zone_id,
                "symbol": z.symbol,
                "timeframe": z.timeframe,
                "pattern": z.pattern,
                "direction": z.direction,
                "proximal": z.proximal,
                "distal": z.distal,
                "score": z.score,
                "touches": z.touches,
                "state": z.state,
                "created_ts": z.created_ts,
            }
            for z in rows
        ]

    @app.get("/trades")
    def trades(limit: int = 100) -> list[dict[str, Any]]:
        rt: BotRuntimeState = app.state.runtime
        return [
            {
                "trade_id": t.trade_id,
                "symbol": t.symbol,
                "direction": t.direction,
                "entry_price": t.entry_price,
                "exit_price": t.exit_price,
                "size": t.size,
                "remaining_size": t.remaining_size,
                "leverage": t.leverage,
                "sl_price": t.sl_price,
                "tp1_price": t.tp1_price,
                "tp2_price": t.tp2_price,
                "realized_pnl": round(t.realized_pnl, 4),
                "fees_paid": round(t.fees_paid, 4),
                "r_multiple": t.r_multiple,
                "status": t.status,
                "zone_pattern": t.zone_pattern,
                "opened_at": t.opened_at.isoformat() if t.opened_at else None,
                "closed_at": t.closed_at.isoformat() if t.closed_at else None,
            }
            for t in rt.db.list_trades(limit=limit)
        ]

    @app.get("/pnl")
    def pnl_summary() -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        all_trades = rt.db.list_trades(limit=1000)
        now = datetime.now(timezone.utc)
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        week_start = day_start - timedelta(days=now.weekday())

        daily = 0.0
        weekly = 0.0
        total = 0.0
        by_asset: dict[str, float] = {}
        for t in all_trades:
            total += t.realized_pnl
            by_asset[t.symbol] = round(by_asset.get(t.symbol, 0.0) + t.realized_pnl, 4)
            ts = t.closed_at or t.opened_at
            if ts is not None:
                if ts.tzinfo is None:
                    ts = ts.replace(tzinfo=timezone.utc)
                if ts >= day_start:
                    daily += t.realized_pnl
                if ts >= week_start:
                    weekly += t.realized_pnl

        return {
            "total_realized_pnl": round(total, 4),
            "daily_realized_pnl": round(daily, 4),
            "weekly_realized_pnl": round(weekly, 4),
            "by_asset": by_asset,
        }

    # --- Protected Control Endpoints ---
    @app.post("/control/pause", dependencies=[Depends(verify_control_auth)])
    def pause_bot() -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        rt.risk_engine.pause()
        rt.db.log_audit("control_pause", "Trading paused via API")
        return {"paused": True}

    @app.post("/control/resume", dependencies=[Depends(verify_control_auth)])
    def resume_bot() -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        rt.risk_engine.resume()
        rt.db.log_audit("control_resume", "Trading resumed via API")
        return {"paused": False}

    @app.post("/control/symbols", dependencies=[Depends(verify_control_auth)])
    def update_symbols(req: SymbolsUpdateRequest) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        cleaned = [s.strip().upper() for s in req.symbols if s.strip()]
        if not cleaned:
            raise HTTPException(status_code=422, detail="At least one symbol is required")
        rt.cfg.trading.symbols = cleaned
        rt.db.log_audit("control_symbols", f"Updated symbols: {cleaned}")
        return {"symbols": cleaned}

    @app.post("/control/risk", dependencies=[Depends(verify_control_auth)])
    def update_risk(payload: dict[str, Any]) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        merged = {**rt.cfg.risk.model_dump(), **payload}
        try:
            validated = RiskConfig.model_validate(merged)
        except Exception as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        rt.cfg.risk = validated
        rt.risk_engine.update_config(validated)
        rt.db.log_audit("control_risk", "Risk config updated via API", details=payload)
        return validated.model_dump()

    @app.post("/kill", dependencies=[Depends(verify_control_auth)])
    async def kill_switch(req: KillSwitchRequest | None = None) -> dict[str, Any]:
        rt: BotRuntimeState = app.state.runtime
        reason = req.reason if req else "api_kill_switch"
        flatten = req.flatten if req else None
        if rt.order_manager is not None:
            res = await rt.order_manager.execute_kill_switch(reason=reason, flatten=flatten)
        else:
            rt.risk_engine.trigger_kill_switch(reason)
            res = {"cancelled_orders": 0, "flattened_positions": 0}
        return {"kill_switch_active": True, "reason": reason, **res}

    @app.post("/control/reset-kill-switch", dependencies=[Depends(verify_control_auth)])
    def reset_kill_switch() -> dict[str, bool]:
        rt: BotRuntimeState = app.state.runtime
        rt.risk_engine.reset_kill_switch()
        rt.db.log_audit("kill_switch_reset", "Kill switch cleared by admin")
        return {"kill_switch_active": False}

    @app.post("/scalp/instant-trade", dependencies=[Depends(verify_control_auth)])
    async def instant_scalp_trade(req: InstantScalpTradeRequest) -> dict[str, Any]:
        """Execute a 15m quick scalp trade through RiskEngine & OrderManager."""
        rt: BotRuntimeState = app.state.runtime
        sym = req.symbol.strip().upper()
        risk_dist = abs(req.entry_price - req.stop_loss)
        if risk_dist <= 0:
            raise HTTPException(status_code=422, detail="Entry price and Stop-Loss cannot be equal")

        rr = abs(req.tp2_price - req.entry_price) / risk_dist
        now_ts = int(datetime.now(timezone.utc).timestamp())
        entry_mode = "confirmation" if req.order_type == "market_order" else "limit_proximal"
        sig = TradeSignal(
            signal_id=f"scalp_{sym}_{now_ts}",
            symbol=sym,
            direction=req.direction,
            entry_mode=entry_mode,
            entry_price=req.entry_price,
            stop_loss=req.stop_loss,
            tp1_price=req.tp1_price,
            tp2_price=req.tp2_price,
            risk_distance=risk_dist,
            rr_ratio=round(rr, 2),
            zone_id=f"scalp15m_{sym}_{now_ts}",
            zone_pattern="SCALP_15M",
            zone_score=80.0,
            atr=risk_dist,
            created_ts=now_ts,
            order_expiry_candles=4,
            metadata={"confirm_reason": req.trigger_reason},
        )

        # Resolve product spec (from exchange if attached, or safe Delta defaults)
        prod: ProductSpec | None = None
        if rt.order_manager is not None:
            try:
                prods = await rt.order_manager.exchange.fetch_products()
                prod = prods.get(sym)
            except Exception:
                prod = None
        if prod is None:
            cv_defaults = {"BTCUSD": 0.001, "ETHUSD": 0.01, "PAXGUSD": 0.001, "SLVONUSD": 0.1, "XRPUSD": 1.0, "SOLUSD": 1.0, "BNBUSD": 0.1}
            tick_defaults = {"BTCUSD": 0.5, "ETHUSD": 0.05, "PAXGUSD": 0.01, "SLVONUSD": 0.01, "XRPUSD": 0.0001, "SOLUSD": 0.0001, "BNBUSD": 0.001}
            prod = ProductSpec(
                product_id=27 if sym == "BTCUSD" else 0,
                symbol=sym,
                tick_size=tick_defaults.get(sym, 0.01),
                contract_value=cv_defaults.get(sym, 1.0),
                contract_unit_currency="",
                quoting_asset="USD",
                settling_asset="USD",
                contract_type="perpetual_futures",
                state="live",
                default_leverage=100.0,
            )

        # Optional lot override validated through RiskEngine
        orig_fixed = dict(rt.cfg.risk.fixed_lots_per_symbol)
        orig_mode = rt.cfg.risk.sizing_mode
        if req.lots is not None:
            rt.cfg.risk.sizing_mode = "fixed_lots"
            rt.cfg.risk.fixed_lots_per_symbol[sym] = req.lots
        try:
            decision = rt.risk_engine.evaluate_signal(sig, prod, now_ts=now_ts)
        finally:
            rt.cfg.risk.fixed_lots_per_symbol = orig_fixed
            rt.cfg.risk.sizing_mode = orig_mode

        if not decision.approved or decision.sizing is None:
            raise HTTPException(status_code=400, detail=f"RiskEngine veto: {decision.veto_reason}")

        if rt.order_manager is None:
            raise HTTPException(status_code=503, detail="Execution OrderManager not attached")

        trade = await rt.order_manager.submit_entry(sig, decision, prod)
        if trade is None:
            raise HTTPException(status_code=400, detail="Order submission rejected")

        # Refresh RiskEngine open positions from broker
        rt.risk_engine.state.open_positions = await rt.order_manager.exchange.fetch_positions()
        return {
            "submitted": True,
            "trade_id": trade.trade_id,
            "symbol": trade.symbol,
            "direction": trade.direction,
            "size": trade.size,
            "entry_price": trade.entry_price,
            "sl_price": trade.sl_price,
            "tp2_price": trade.tp2_price,
            "status": trade.status,
        }

    return app
