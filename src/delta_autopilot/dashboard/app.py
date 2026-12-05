"""AlgoDhruva — Streamlit live monitoring & 2FA-protected Admin dashboard."""

from __future__ import annotations

import base64
import os
from datetime import datetime, timezone

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

from delta_autopilot.config import load_config
from delta_autopilot.data import CandleStore, Database

APP_NAME = "AlgoDhruva"
API_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")


def _headers() -> dict[str, str]:
    tok = st.session_state.get("admin_token")
    if tok:
        return {"Authorization": f"Bearer {tok}"}
    api_tok = os.getenv("API_AUTH_TOKEN", "").strip()
    if api_tok and api_tok != "change_me_in_production":
        return {"Authorization": f"Bearer {api_tok}"}
    return {}


def _api_get(path: str, fallback: object = None, use_auth: bool = False) -> object:
    try:
        r = requests.get(f"{API_URL}{path}", headers=_headers() if use_auth else {}, timeout=3.0)
        if r.status_code == 200:
            return r.json()
    except Exception:
        pass
    return fallback


def _api_post(path: str, payload: dict | None = None, use_auth: bool = True) -> tuple[bool, object]:
    try:
        r = requests.post(
            f"{API_URL}{path}",
            json=payload or {},
            headers=_headers() if use_auth else {},
            timeout=5.0,
        )
        data = r.json() if r.content else {}
        if r.status_code == 200:
            return True, data
        return False, data.get("detail", data)
    except Exception as exc:
        return False, str(exc)


def _render_admin_panel(cfg, db: Database, status: dict) -> None:
    st.subheader(f"{APP_NAME} Admin Panel (2FA Protected)")

    boot = _api_get("/admin/bootstrap-status")
    if boot is None:
        st.error("FastAPI backend is offline. Start it via `python -m delta_autopilot.main api` (or `paper`).")
        return

    # Case 1: First-time Admin & TOTP 2FA setup
    if not boot.get("enrolled") or not boot.get("totp_enabled"):
        st.info("No 2FA-enabled Admin account is enrolled yet. Complete one-time Admin + Authenticator 2FA setup below.")
        with st.form("admin_setup_form"):
            new_user = st.text_input("Admin Username", value="admin")
            new_pw = st.text_input("Admin Password (min 8 chars)", type="password")
            new_pw2 = st.text_input("Confirm Password", type="password")
            submitted = st.form_submit_button("Generate 2FA QR Code")
            if submitted:
                if new_pw != new_pw2:
                    st.error("Passwords do not match.")
                else:
                    ok, res = _api_post("/admin/setup", {"username": new_user, "password": new_pw}, use_auth=False)
                    if ok:
                        st.session_state["pending_2fa_setup"] = res
                    else:
                        st.error(f"Setup failed: {res}")

        pending = st.session_state.get("pending_2fa_setup")
        if pending:
            st.markdown("### Scan QR Code in Google Authenticator / Authy")
            qr_uri = pending["qr_data_uri"]
            qr_bytes = base64.b64decode(qr_uri.split(",", 1)[1])
            st.image(qr_bytes, width=220)
            st.code(f"Manual Secret Key: {pending['totp_secret']}", language="text")
            with st.form("verify_2fa_setup_form"):
                otp = st.text_input("Enter 6-digit Authenticator Code to Activate 2FA", max_chars=6)
                if st.form_submit_button("Verify & Enable 2FA"):
                    ok, res = _api_post(
                        "/admin/verify-2fa-setup",
                        {"username": pending["username"], "totp_code": otp},
                        use_auth=False,
                    )
                    if ok:
                        st.session_state["admin_token"] = res["session_token"]
                        st.session_state["admin_user"] = pending["username"]
                        st.session_state.pop("pending_2fa_setup", None)
                        st.success("2FA activated! Logged into Admin Panel.")
                        st.rerun()
                    else:
                        st.error(f"Verification failed: {res}")
        return

    # Check existing session
    me = _api_get("/admin/me", use_auth=True) if st.session_state.get("admin_token") else None
    if me is None:
        st.session_state.pop("admin_token", None)
        st.warning("Admin authentication with 2FA is required to access governance controls and audit logs.")
        with st.form("admin_login_form"):
            u = st.text_input("Username", value=str(boot.get("username") or "admin"))
            p = st.text_input("Password", type="password")
            otp = st.text_input("6-Digit 2FA Code", max_chars=6)
            if st.form_submit_button("Login with 2FA", type="primary"):
                ok, res = _api_post(
                    "/admin/login",
                    {"username": u, "password": p, "totp_code": otp},
                    use_auth=False,
                )
                if ok:
                    st.session_state["admin_token"] = res["session_token"]
                    st.session_state["admin_user"] = res["username"]
                    st.success("2FA Login successful.")
                    st.rerun()
                else:
                    st.error(f"Login rejected: {res}")
        return

    # Authenticated 2FA Admin Console
    col_h1, col_h2 = st.columns([4, 1])
    col_h1.success(f"Authenticated as **{me['username']}** (2FA Verified)")
    if col_h2.button("Logout", use_container_width=True):
        _api_post("/admin/logout", use_auth=True)
        st.session_state.pop("admin_token", None)
        st.session_state.pop("admin_user", None)
        st.rerun()

    adm_t1, adm_t2, adm_t3 = st.tabs(["Risk & Live Gate", "Security & Audit Logs", "Admin Security"])

    with adm_t1:
        c_left, c_right = st.columns(2)
        with c_left:
            st.markdown("#### Live Trading Safety Gate")
            live_on = bool(status.get("live_trading_enabled", False))
            st.write(f"Current `live_trading_enabled`: **{live_on}** | Mode: **{status['mode'].upper()}**")
            with st.form("live_gate_form"):
                target_live = st.checkbox("Enable LIVE trading gate", value=live_on)
                phrase = st.text_input("Confirmation Phrase (required to enable)", placeholder="I UNDERSTAND LIVE TRADING RISK")
                fresh_otp = st.text_input("Fresh 6-digit 2FA Code", max_chars=6)
                if st.form_submit_button("Apply Live Gate"):
                    ok, res = _api_post(
                        "/admin/toggle-live-gate",
                        {"enable": target_live, "confirmation_phrase": phrase, "totp_code": fresh_otp},
                    )
                    st.success(f"Updated: {res}") if ok else st.error(f"Rejected: {res}")

        with c_right:
            st.markdown("#### Sizing & Leverage Governance")
            with st.form("admin_risk_form"):
                sizing_mode = st.selectbox("Sizing Mode", ["fixed_lots", "risk_pct"], index=0 if cfg.risk.sizing_mode == "fixed_lots" else 1)
                btc_lots = st.number_input("BTCUSD Fixed Lots", min_value=1, max_value=1000, value=int(cfg.risk.fixed_lots_per_symbol.get("BTCUSD", 5)))
                t_lev = st.number_input("Target Leverage (x)", min_value=1.0, max_value=200.0, value=float(cfg.risk.target_leverage))
                m_lev = st.number_input("Max Leverage Cap (x)", min_value=1.0, max_value=200.0, value=float(cfg.risk.max_leverage))
                r_pct = st.number_input("Risk per Trade (%)", min_value=0.1, max_value=100.0, value=float(cfg.risk.risk_per_trade_pct))
                d_lim = st.number_input("Daily Loss Limit (%)", min_value=0.5, max_value=100.0, value=float(cfg.risk.daily_loss_limit_pct))
                if st.form_submit_button("Save Admin Risk Policy"):
                    ok, res = _api_post(
                        "/control/risk",
                        {
                            "sizing_mode": sizing_mode,
                            "fixed_lots_per_symbol": {**cfg.risk.fixed_lots_per_symbol, "BTCUSD": int(btc_lots)},
                            "target_leverage": t_lev,
                            "max_leverage": m_lev,
                            "risk_per_trade_pct": r_pct,
                            "daily_loss_limit_pct": d_lim,
                        },
                    )
                    st.success("Risk policy updated.") if ok else st.error(f"Validation error: {res}")

    with adm_t2:
        logs = _api_get("/admin/audit-logs?limit=100", use_auth=True) or []
        if logs:
            st.dataframe(pd.DataFrame(logs), use_container_width=True)
        else:
            st.info("No audit log entries recorded yet.")

    with adm_t3:
        st.markdown("#### Change Admin Password (Requires Fresh 2FA)")
        with st.form("change_pw_form"):
            cur_pw = st.text_input("Current Password", type="password")
            new_pw = st.text_input("New Password (min 8 chars)", type="password")
            otp_pw = st.text_input("Fresh 6-digit 2FA Code", max_chars=6)
            if st.form_submit_button("Update Password"):
                ok, res = _api_post(
                    "/admin/change-password",
                    {"current_password": cur_pw, "new_password": new_pw, "totp_code": otp_pw},
                )
                if ok:
                    st.session_state.pop("admin_token", None)
                    st.success("Password updated. Please log in again.")
                    st.rerun()
                else:
                    st.error(f"Failed: {res}")


def render_dashboard() -> None:
    st.set_page_config(page_title=f"{APP_NAME} — 4H S&D Autopilot", layout="wide")
    st.title(f"{APP_NAME} — Delta Exchange 4H Supply & Demand Autopilot")

    cfg = load_config(os.getenv("CONFIG_PATH", "config/config.yaml"))
    db = Database(cfg.storage.database_url)
    store = CandleStore(db=db, cache_dir=cfg.storage.candle_cache_dir)

    status = _api_get("/status") or {
        "mode": cfg.trading.mode,
        "environment": cfg.exchange.environment,
        "live_trading_enabled": cfg.trading.live_trading_enabled,
        "paused": False,
        "kill_switch_active": False,
        "equity_usd": cfg.trading.initial_equity_usd,
        "available_margin_usd": cfg.trading.initial_equity_usd,
        "symbols": cfg.trading.symbols,
        "open_positions_count": len(db.list_open_trades()),
        "open_orders_count": len(db.list_open_orders()),
    }
    pnl = _api_get("/pnl") or {"total_realized_pnl": 0.0, "daily_realized_pnl": 0.0, "weekly_realized_pnl": 0.0, "by_asset": {}}

    # Sidebar navigation & Controls
    with st.sidebar:
        st.header(f"{APP_NAME} Navigation")
        view = st.radio("View", ["Trading Dashboard", "Admin Panel (2FA)"], label_visibility="collapsed")
        st.divider()

        st.header("Bot Controls")
        col_a, col_b = st.columns(2)
        if col_a.button("Pause Bot", use_container_width=True):
            ok, msg = _api_post("/control/pause")
            st.toast(f"Pause: {msg}" if ok else f"Auth/API error: {msg}")
        if col_b.button("Resume Bot", use_container_width=True):
            ok, msg = _api_post("/control/resume")
            st.toast(f"Resume: {msg}" if ok else f"Auth/API error: {msg}")

        st.divider()
        st.subheader("Emergency Kill Switch")
        flatten = st.checkbox("Flatten all positions at market", value=cfg.risk.kill_switch_flatten_positions)
        if st.button("TRIGGER KILL SWITCH", type="primary", use_container_width=True):
            ok, res = _api_post("/kill", {"reason": "dashboard_kill_switch", "flatten": flatten})
            st.error(f"Kill Switch triggered: {res}" if ok else f"Error: {res}")

        st.divider()
        st.subheader("Pairs & Quick Risk")
        symbols_txt = st.text_input("Active Symbols (comma-separated)", value=",".join(status["symbols"]))
        if st.button("Update Symbols"):
            syms = [s.strip().upper() for s in symbols_txt.split(",") if s.strip()]
            ok, res = _api_post("/control/symbols", {"symbols": syms})
            st.success("Symbols updated") if ok else st.error(str(res))

        new_risk_pct = st.number_input("Risk per Trade (%)", min_value=0.1, max_value=100.0, value=float(cfg.risk.risk_per_trade_pct), step=0.25)
        new_lev = st.number_input("Target Leverage (x)", min_value=1.0, max_value=float(cfg.risk.max_leverage), value=float(cfg.risk.target_leverage), step=5.0)
        new_daily = st.number_input("Daily Loss Limit (%)", min_value=0.5, max_value=100.0, value=float(cfg.risk.daily_loss_limit_pct), step=1.0)
        if st.button("Save Risk Settings"):
            ok, res = _api_post(
                "/control/risk",
                {"risk_per_trade_pct": new_risk_pct, "target_leverage": new_lev, "daily_loss_limit_pct": new_daily},
            )
            st.success("Risk parameters validated & applied") if ok else st.error(f"Rejected: {res}")

    # KPI Row (visible across views)
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Mode / Env", f"{status['mode'].upper()} ({status['environment']})")
    c2.metric("Equity (USD)", f"${status['equity_usd']:,.2f}")
    c3.metric("Avail Margin", f"${status['available_margin_usd']:,.2f}")
    c4.metric("Daily / Weekly PnL", f"${pnl['daily_realized_pnl']:+.2f} / ${pnl['weekly_realized_pnl']:+.2f}")
    c5.metric("Open Pos / Orders", f"{status['open_positions_count']} / {status['open_orders_count']}")
    c6.metric("Safety State", "KILLED" if status["kill_switch_active"] else ("PAUSED" if status["paused"] else "ACTIVE"))

    if view == "Admin Panel (2FA)":
        _render_admin_panel(cfg, db, status)
        return

    # Main Candlestick + S&D Zones Chart
    st.subheader("4H Candlesticks & Active Supply/Demand Zones")
    chart_sym = st.selectbox("Symbol", options=status["symbols"])
    df_4h = store.load_dataframe(chart_sym, "4h").tail(180)
    zones = _api_get(f"/zones?symbol={chart_sym}") or [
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
        for z in db.list_zones(symbol=chart_sym)
    ]

    if not df_4h.empty:
        xs = [datetime.fromtimestamp(int(t), tz=timezone.utc) for t in df_4h["timestamp"]]
        fig = go.Figure(
            data=[
                go.Candlestick(
                    x=xs,
                    open=df_4h["open"],
                    high=df_4h["high"],
                    low=df_4h["low"],
                    close=df_4h["close"],
                    name=chart_sym,
                )
            ]
        )
        for z in zones:
            if z["state"] not in {"fresh", "tested"}:
                continue
            color = "rgba(0, 212, 170, 0.22)" if z["direction"] == "demand" else "rgba(255, 91, 91, 0.22)"
            line_col = "#00d4aa" if z["direction"] == "demand" else "#ff5b5b"
            fig.add_hrect(
                y0=min(z["proximal"], z["distal"]),
                y1=max(z["proximal"], z["distal"]),
                fillcolor=color,
                line_color=line_col,
                line_width=1,
                annotation_text=f"{z['pattern']} ({z['score']})",
            )
        fig.update_layout(template="plotly_dark", xaxis_rangeslider_visible=False, height=520)
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info(f"No 4H candle data cached yet for {chart_sym}.")

    # Bottom Tabs
    tab_zones, tab_pos, tab_ord, tab_trd, tab_pnl = st.tabs(
        ["Active S&D Zones", "Open Positions", "Pending Orders", "Trade History", "PnL Breakdown"]
    )
    with tab_zones:
        if zones:
            st.dataframe(pd.DataFrame(zones), use_container_width=True)
        else:
            st.info(f"No Supply & Demand zones stored yet for {chart_sym}.")
    with tab_pos:
        pos_data = _api_get("/positions") or []
        if pos_data:
            st.dataframe(pd.DataFrame(pos_data), use_container_width=True)
        else:
            st.info("No open positions.")
    with tab_ord:
        ord_data = _api_get("/orders") or []
        if ord_data:
            st.dataframe(pd.DataFrame(ord_data), use_container_width=True)
        else:
            st.info("No pending orders.")
    with tab_trd:
        tr_data = _api_get("/trades") or []
        if tr_data:
            st.dataframe(pd.DataFrame(tr_data), use_container_width=True)
        else:
            st.info("No recorded trades yet.")
    with tab_pnl:
        st.json(pnl)


if __name__ == "__main__":
    render_dashboard()
