"""AlgoDhruva — Institutional 4H Supply & Demand Dashboard with Right-Side 2FA Admin Panel."""

from __future__ import annotations

import asyncio
import base64
import os
import time
from datetime import datetime, timezone

import pandas as pd
import plotly.graph_objects as go
import requests
import streamlit as st

from delta_autopilot.config import load_config
from delta_autopilot.data import CandleStore, Database
from delta_autopilot.data.models import ZoneRow
from delta_autopilot.exchange import ENVIRONMENT_URLS, DeltaRestClient
from delta_autopilot.strategy.indicators import ema
from delta_autopilot.strategy.setup_board import ASSET_LABELS, build_possible_setups

APP_NAME = "AlgoDhruva"
API_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

CUSTOM_CSS = """
<style>
  .stApp { background-color: #0b1120; color: #f1f5f9; }
  header[data-testid="stHeader"] { background: rgba(11, 17, 32, 0.9); }
  .block-container { padding-top: 1.4rem; padding-bottom: 2rem; max-width: 1520px; }
  .ad-header {
    display: flex; align-items: center; justify-content: space-between;
    background: linear-gradient(135deg, #111827 0%, #172033 100%);
    border: 1px solid #243044; border-radius: 12px;
    padding: 14px 20px; margin-bottom: 14px;
  }
  .ad-brand { font-size: 22px; font-weight: 800; letter-spacing: 0.4px; color: #f8fafc; }
  .ad-sub { font-size: 12px; color: #94a3b8; margin-top: 2px; }
  .ad-pill {
    display: inline-block; padding: 5px 12px; border-radius: 999px;
    font-size: 12px; font-weight: 700; letter-spacing: 0.4px;
  }
  .ad-pill-ok { background: rgba(16, 185, 129, 0.16); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.4); }
  .ad-pill-warn { background: rgba(245, 158, 11, 0.16); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4); }
  .ad-pill-kill { background: rgba(239, 68, 68, 0.18); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.45); }
  .ad-kpi-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 10px; margin-bottom: 14px; }
  .ad-kpi {
    background: #111827; border: 1px solid #243044; border-radius: 10px;
    padding: 11px 14px;
  }
  .ad-kpi-lbl { font-size: 11px; text-transform: uppercase; color: #94a3b8; letter-spacing: 0.5px; }
  .ad-kpi-val { font-size: 19px; font-weight: 700; color: #f8fafc; margin-top: 3px; }
  .ad-setup-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 10px; margin-bottom: 14px; }
  .ad-setup-card {
    background: #111827; border: 1px solid #243044; border-radius: 10px; padding: 12px 14px;
  }
  .ad-setup-card-ready { border-color: rgba(16, 185, 129, 0.65); background: linear-gradient(180deg, rgba(16, 185, 129, 0.09), #111827); }
  .ad-setup-card-watch { border-color: rgba(56, 189, 248, 0.45); }
  .ad-panel-box {
    background: #111827; border: 1px solid #243044; border-radius: 12px;
    padding: 14px 16px; margin-bottom: 12px;
  }
  .ad-panel-title { font-size: 16px; font-weight: 700; color: #f8fafc; margin-bottom: 3px; }
  .ad-panel-sub { font-size: 12px; color: #94a3b8; }
</style>
"""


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


async def _refresh_market_data(cfg, db: Database, store: CandleStore) -> None:
    rest_url = ENVIRONMENT_URLS[cfg.exchange.environment]["rest"]
    end_ts = int(time.time())
    start_4h = end_ts - 90 * 86400
    start_1d = end_ts - 150 * 86400
    async with DeltaRestClient(base_url=rest_url) as ex:
        store.exchange = ex
        for sym in cfg.trading.symbols:
            try:
                await store.sync_candles(sym, "4h", start_4h, end_ts)
                await store.sync_candles(sym, "1d", start_1d, end_ts)
            except Exception:
                pass


def _render_right_admin_panel(cfg, status: dict) -> None:
    """Right-side Admin Panel with Google Authenticator 2FA Login & Logout."""
    st.markdown(
        '<div class="ad-panel-box">'
        '<div class="ad-panel-title">Admin Panel • Google Authenticator 2FA</div>'
        '<div class="ad-panel-sub">Protected trading governance, risk limits &amp; kill switch</div>'
        "</div>",
        unsafe_allow_html=True,
    )

    boot = _api_get("/admin/bootstrap-status")
    if boot is None:
        st.error("API backend offline (`http://127.0.0.1:8000`). Start via `python -m delta_autopilot.main api`.")
        return

    # 1. One-time Google Authenticator Enrollment
    if not boot.get("enrolled") or not boot.get("totp_enabled"):
        st.info("First-time setup: Create your Admin password and link **Google Authenticator**.")
        with st.form("admin_setup_form"):
            new_user = st.text_input("Admin Username", value="admin")
            new_pw = st.text_input("Password (min 8 chars)", type="password")
            new_pw2 = st.text_input("Confirm Password", type="password")
            if st.form_submit_button("Generate Google Authenticator QR", type="primary", use_container_width=True):
                if new_pw != new_pw2:
                    st.error("Passwords do not match.")
                else:
                    ok, res = _api_post("/admin/setup", {"username": new_user, "password": new_pw}, use_auth=False)
                    if ok:
                        st.session_state["pending_2fa_setup"] = res
                    else:
                        st.error(f"Setup error: {res}")

        pending = st.session_state.get("pending_2fa_setup")
        if pending:
            st.markdown("**1. Open Google Authenticator → `+` → Scan QR code**")
            qr_uri = pending["qr_data_uri"]
            qr_bytes = base64.b64decode(qr_uri.split(",", 1)[1])
            st.image(qr_bytes, width=190)
            st.caption("Or enter setup key manually:")
            st.code(pending["totp_secret"], language="text")
            with st.form("verify_2fa_setup_form"):
                otp = st.text_input("2. Enter 6-digit Google Authenticator code", max_chars=6, placeholder="123456")
                if st.form_submit_button("Verify & Activate 2FA", type="primary", use_container_width=True):
                    ok, res = _api_post(
                        "/admin/verify-2fa-setup",
                        {"username": pending["username"], "totp_code": otp},
                        use_auth=False,
                    )
                    if ok:
                        st.session_state["admin_token"] = res["session_token"]
                        st.session_state["admin_user"] = pending["username"]
                        st.session_state.pop("pending_2fa_setup", None)
                        st.success("Google Authenticator 2FA activated!")
                        st.rerun()
                    else:
                        st.error(f"Invalid code: {res}")
        return

    # 2. Check active session -> Login form
    me = _api_get("/admin/me", use_auth=True) if st.session_state.get("admin_token") else None
    if me is None:
        st.session_state.pop("admin_token", None)
        with st.container(border=True):
            st.markdown("#### Sign In with Google Authenticator")
            with st.form("admin_login_form"):
                u = st.text_input("Username", value=str(boot.get("username") or "admin"))
                p = st.text_input("Password", type="password")
                otp = st.text_input("Google Authenticator (6 digits)", max_chars=6, placeholder="000000")
                if st.form_submit_button("Login with 2FA", type="primary", use_container_width=True):
                    ok, res = _api_post(
                        "/admin/login",
                        {"username": u, "password": p, "totp_code": otp},
                        use_auth=False,
                    )
                    if ok:
                        st.session_state["admin_token"] = res["session_token"]
                        st.session_state["admin_user"] = res["username"]
                        st.rerun()
                    else:
                        st.error(f"Login failed: {res}")
        st.caption("Controls, risk edits, live gate, and audit logs unlock after 2FA login.")
        return

    # 3. Authenticated Admin Session + Logout
    with st.container(border=True):
        c_u, c_out = st.columns([2.2, 1.0])
        c_u.markdown(f"**{me['username']}**  \n`2FA Verified`")
        if c_out.button("Logout", key="admin_logout_btn", use_container_width=True):
            _api_post("/admin/logout", use_auth=True)
            st.session_state.pop("admin_token", None)
            st.session_state.pop("admin_user", None)
            st.rerun()

    # Bot Controls & Emergency Kill Switch
    with st.container(border=True):
        st.markdown("**Autopilot Controls**")
        b1, b2 = st.columns(2)
        if b1.button("Pause Bot", use_container_width=True):
            ok, msg = _api_post("/control/pause")
            st.toast("Paused" if ok else f"Error: {msg}")
            st.rerun()
        if b2.button("Resume Bot", use_container_width=True):
            ok, msg = _api_post("/control/resume")
            st.toast("Resumed" if ok else f"Error: {msg}")
            st.rerun()

        flatten = st.checkbox("Flatten positions at market on kill", value=cfg.risk.kill_switch_flatten_positions)
        if st.button("EMERGENCY KILL SWITCH", type="primary", use_container_width=True):
            ok, res = _api_post("/kill", {"reason": "admin_panel_kill", "flatten": flatten})
            st.error(f"Kill Switch executed: {res}" if ok else f"Error: {res}")
            st.rerun()
        if status.get("kill_switch_active"):
            if st.button("Reset Kill Switch", use_container_width=True):
                ok, res = _api_post("/control/reset-kill-switch")
                st.success("Kill switch cleared") if ok else st.error(str(res))
                st.rerun()

    t_risk, t_live, t_sec = st.tabs(["Risk & Pairs", "Live Gate", "Security"])

    with t_risk:
        with st.form("admin_symbols_form"):
            symbols_txt = st.text_input("Pairs", value=",".join(status["symbols"]))
            if st.form_submit_button("Update Pairs", use_container_width=True):
                syms = [s.strip().upper() for s in symbols_txt.split(",") if s.strip()]
                ok, res = _api_post("/control/symbols", {"symbols": syms})
                st.success("Pairs saved") if ok else st.error(str(res))

        with st.form("admin_risk_form"):
            sizing_mode = st.selectbox(
                "Sizing Mode",
                ["fixed_lots", "risk_pct"],
                index=0 if cfg.risk.sizing_mode == "fixed_lots" else 1,
            )
            btc_lots = st.number_input("BTCUSD Lots", min_value=1, max_value=1000, value=int(cfg.risk.fixed_lots_per_symbol.get("BTCUSD", 5)))
            t_lev = st.number_input("Target Leverage (x)", min_value=1.0, max_value=200.0, value=float(cfg.risk.target_leverage), step=5.0)
            m_lev = st.number_input("Max Leverage (x)", min_value=1.0, max_value=200.0, value=float(cfg.risk.max_leverage), step=5.0)
            r_pct = st.number_input("Risk / Trade (%)", min_value=0.1, max_value=100.0, value=float(cfg.risk.risk_per_trade_pct), step=0.25)
            d_lim = st.number_input("Daily Loss Limit (%)", min_value=0.5, max_value=100.0, value=float(cfg.risk.daily_loss_limit_pct), step=1.0)
            if st.form_submit_button("Save Risk Policy", use_container_width=True):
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
                st.success("Risk policy updated") if ok else st.error(f"Rejected: {res}")

    with t_live:
        live_on = bool(status.get("live_trading_enabled", False))
        st.write(f"Live Gate: **{'ENABLED' if live_on else 'LOCKED'}**")
        with st.form("live_gate_form"):
            target_live = st.checkbox("Enable LIVE trading gate", value=live_on)
            phrase = st.text_input("Confirmation Phrase", placeholder="I UNDERSTAND LIVE TRADING RISK")
            fresh_otp = st.text_input("Fresh Google Auth 6-digit Code", max_chars=6)
            if st.form_submit_button("Apply Live Gate", use_container_width=True):
                ok, res = _api_post(
                    "/admin/toggle-live-gate",
                    {"enable": target_live, "confirmation_phrase": phrase, "totp_code": fresh_otp},
                )
                st.success(f"Updated: {res}") if ok else st.error(f"Rejected: {res}")

    with t_sec:
        with st.form("change_pw_form"):
            cur_pw = st.text_input("Current Password", type="password")
            new_pw = st.text_input("New Password (min 8)", type="password")
            otp_pw = st.text_input("Google Auth 6-digit Code", max_chars=6)
            if st.form_submit_button("Update Password", use_container_width=True):
                ok, res = _api_post(
                    "/admin/change-password",
                    {"current_password": cur_pw, "new_password": new_pw, "totp_code": otp_pw},
                )
                if ok:
                    st.session_state.pop("admin_token", None)
                    st.success("Password changed. Please sign in again.")
                    st.rerun()
                else:
                    st.error(f"Failed: {res}")

        st.markdown("**Link WhatsApp Number (BTC • ETH • Gold)**")
        st.caption(f"Watching: {', '.join(cfg.whatsapp.alert_symbols)}")
        st.link_button(
            "1. Activate CallMeBot on WhatsApp",
            "https://wa.me/34644718199?text=I%20allow%20callmebot%20to%20send%20me%20messages",
            use_container_width=True,
        )
        with st.form("wa_link_form"):
            wa_prov = st.selectbox("WhatsApp Gateway", ["callmebot", "waha", "meta", "twilio"])
            wa_num = st.text_input("Your WhatsApp Number", value=os.getenv("WHATSAPP_TO_NUMBER", "+919766400584"))
            wa_key = st.text_input("CallMeBot API Key (from WhatsApp reply)", type="password", placeholder="Leave blank if using WAHA")
            wa_waha = st.text_input("WAHA Server URL (for phone-only mode)", value=os.getenv("WAHA_BASE_URL", ""), placeholder="http://localhost:3000")
            if st.form_submit_button("2. Link & Send Test Alert", use_container_width=True):
                ok, res = _api_post(
                    "/admin/whatsapp-link",
                    {
                        "provider": wa_prov,
                        "to_number": wa_num,
                        "callmebot_apikey": wa_key,
                        "waha_base_url": wa_waha,
                        "send_test": True,
                    },
                )
                st.success(f"Linked! {res}") if ok else st.error(f"Failed: {res}")

        st.markdown("**Recent Security & Audit Logs**")
        logs = _api_get("/admin/audit-logs?limit=15", use_auth=True) or []
        if logs:
            df_logs = pd.DataFrame(logs)[["ts", "event_type", "message"]]
            st.dataframe(df_logs, use_container_width=True, height=220)
        else:
            st.info("No audit logs yet.")


def render_dashboard() -> None:
    st.set_page_config(page_title=f"{APP_NAME} — 4H S&D Autopilot", layout="wide", initial_sidebar_state="collapsed")
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)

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

    if status["kill_switch_active"]:
        pill_cls, pill_txt = "ad-pill-kill", "KILL SWITCH ACTIVE"
    elif status["paused"]:
        pill_cls, pill_txt = "ad-pill-warn", "PAUSED"
    else:
        pill_cls, pill_txt = "ad-pill-ok", "ACTIVE"

    st.markdown(
        f"""
        <div class="ad-header">
          <div>
            <div class="ad-brand">{APP_NAME} — Delta Exchange Autopilot</div>
            <div class="ad-sub">4H Supply &amp; Demand Scanner (BTC • ETH • Gold • Silver • XRP) • 1:2+ RR • {status['mode'].upper()} ({status['environment']})</div>
          </div>
          <div><span class="ad-pill {pill_cls}">{pill_txt}</span></div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    # Main Split: Trading Dashboard & Trade Setup Scanner (Left) | 2FA Admin Panel (Right)
    col_main, col_admin = st.columns([2.55, 1.05], gap="large")

    with col_main:
        st.markdown(
            f"""
            <div class="ad-kpi-grid">
              <div class="ad-kpi"><div class="ad-kpi-lbl">Equity (USD)</div><div class="ad-kpi-val">${status['equity_usd']:,.2f}</div></div>
              <div class="ad-kpi"><div class="ad-kpi-lbl">Avail Margin</div><div class="ad-kpi-val">${status['available_margin_usd']:,.2f}</div></div>
              <div class="ad-kpi"><div class="ad-kpi-lbl">Daily PnL</div><div class="ad-kpi-val">${pnl['daily_realized_pnl']:+.2f}</div></div>
              <div class="ad-kpi"><div class="ad-kpi-lbl">Weekly PnL</div><div class="ad-kpi-val">${pnl['weekly_realized_pnl']:+.2f}</div></div>
              <div class="ad-kpi"><div class="ad-kpi-lbl">Positions / Orders</div><div class="ad-kpi-val">{status['open_positions_count']} / {status['open_orders_count']}</div></div>
            </div>
            """,
            unsafe_allow_html=True,
        )

        # Build Possible Trade Setups across BTC, Ethereum, Gold (PAXGUSD), Silver (SLVONUSD), XRP, SOL, BNB
        c_title, c_btn = st.columns([3.2, 1.0])
        c_title.markdown("### Possible 4H Supply & Demand Trade Setups (1:2+ RR)")
        if c_btn.button("Scan Live Delta Markets", use_container_width=True):
            with st.spinner("Syncing latest 4H/1D candles from Delta Exchange..."):
                asyncio.run(_refresh_market_data(cfg, db, store))
                st.rerun()

        symbols = status["symbols"]
        c4h_map = {s: store.load_dataframe(s, "4h").tail(260) for s in symbols}
        c1d_map = {s: store.load_dataframe(s, "1d").tail(120) for s in symbols}
        setups, zones_by_sym = build_possible_setups(c4h_map, c1d_map, cfg)

        # Persist newly scanned zones so DB stays fresh
        for sym, zlist in zones_by_sym.items():
            for z in zlist[-20:]:
                db.upsert_zone(
                    ZoneRow(
                        zone_id=z.zone_id, symbol=sym, timeframe=z.timeframe,
                        pattern=z.pattern, direction=z.direction,
                        proximal=z.proximal, distal=z.distal,
                        created_ts=z.created_ts, score=z.score, touches=z.touches, state=z.state,
                    )
                )

        # Top 4 Setup Highlight Cards
        top_cards = setups[:4]
        if top_cards:
            cards_html = ['<div class="ad-setup-grid">']
            for s in top_cards:
                cls = "ad-setup-card-ready" if s.status in {"READY_RETEST", "APPROACHING_ZONE"} else (
                    "ad-setup-card-watch" if s.status == "WATCHING_PULLBACK" else ""
                )
                dir_col = "#34d399" if s.direction == "long" else ("#f87171" if s.direction == "short" else "#94a3b8")
                entry_txt = f"{s.entry_price}" if s.entry_price is not None else "—"
                sl_txt = f"{s.stop_loss}" if s.stop_loss is not None else "—"
                tp2_txt = f"{s.tp2_price}" if s.tp2_price is not None else "—"
                dist_txt = f"{s.distance_pct:.2f}% away" if s.distance_pct is not None else "—"
                cards_html.append(
                    f'<div class="ad-setup-card {cls}">'
                    f'<div style="display:flex;justify-content:space-between;align-items:center;">'
                    f'<b>{s.asset_name}</b><span style="font-size:11px;color:{dir_col};font-weight:700;">{s.direction.upper()} • {s.pattern}</span></div>'
                    f'<div style="font-size:12px;color:#94a3b8;margin:4px 0;">Price: <b>{s.current_price}</b> | Score: <b>{s.zone_score:.0f}</b> | {dist_txt}</div>'
                    f'<div style="font-size:12px;color:#e2e8f0;">Entry: <b>{entry_txt}</b> | SL: <b>{sl_txt}</b></div>'
                    f'<div style="font-size:12px;color:#34d399;">Target (1:2): <b>{tp2_txt}</b> ({s.status})</div>'
                    f"</div>"
                )
            cards_html.append("</div>")
            st.markdown("".join(cards_html), unsafe_allow_html=True)

        # Full Scanner Table
        setup_rows = [
            {
                "Asset": s.asset_name,
                "Symbol": s.symbol,
                "Price": s.current_price,
                "4H / 1D Bias": f"{s.trend_4h} / {s.htf_bias_1d}",
                "Setup Status": s.status,
                "Dir": s.direction.upper() if s.direction != "-" else "-",
                "Zone": f"{s.pattern} ({s.zone_score:.0f})" if s.pattern != "-" else "-",
                "Dist %": s.distance_pct,
                "Entry": s.entry_price,
                "Stop Loss": s.stop_loss,
                "TP1 (1R)": s.tp1_price,
                "Target (1:2)": s.tp2_price,
                "RR": f"1:{s.rr_ratio}" if s.rr_ratio else "-",
                "Notes": s.filter_note,
            }
            for s in setups
        ]
        st.dataframe(pd.DataFrame(setup_rows), use_container_width=True, height=265)

        # Chart Section with Planned Entry / SL / TP Lines
        st.markdown("### 4H Candlestick Chart & Supply/Demand Setup Levels")
        c_sym, c_bars, c_ema = st.columns([1.5, 1.4, 1.0])
        chart_sym = c_sym.selectbox(
            "Inspect Pair on Chart",
            options=symbols,
            format_func=lambda sym: f"{ASSET_LABELS.get(sym, sym)} [{sym}]",
        )
        bar_count = c_bars.slider("4H Candles", min_value=60, max_value=300, value=160, step=20)
        show_emas = c_ema.checkbox("Show EMA 50/200", value=True)

        df_4h = c4h_map.get(chart_sym, pd.DataFrame()).tail(bar_count).copy()
        sym_zones = zones_by_sym.get(chart_sym, [])
        sym_setup = next((s for s in setups if s.symbol == chart_sym), None)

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
                        increasing_line_color="#10b981",
                        decreasing_line_color="#ef4444",
                    )
                ]
            )
            if show_emas and len(df_4h) >= 50:
                fig.add_trace(go.Scatter(x=xs, y=ema(df_4h["close"], 50), name="EMA 50", line={"color": "#38bdf8", "width": 1.4}))
            if show_emas and len(df_4h) >= 200:
                fig.add_trace(go.Scatter(x=xs, y=ema(df_4h["close"], 200), name="EMA 200", line={"color": "#f59e0b", "width": 1.5}))

            for z in sym_zones:
                if z.state not in {"fresh", "tested"}:
                    continue
                color = "rgba(16, 185, 129, 0.18)" if z.direction == "demand" else "rgba(239, 68, 68, 0.18)"
                line_col = "#10b981" if z.direction == "demand" else "#ef4444"
                fig.add_hrect(
                    y0=min(z.proximal, z.distal),
                    y1=max(z.proximal, z.distal),
                    fillcolor=color,
                    line_color=line_col,
                    line_width=1,
                    annotation_text=f"{z.pattern} ({z.score:.0f})",
                    annotation_font_color="#e2e8f0",
                )

            if sym_setup and sym_setup.entry_price and sym_setup.stop_loss and sym_setup.tp2_price:
                fig.add_hline(y=sym_setup.entry_price, line_dash="dash", line_color="#38bdf8", annotation_text=f"Entry {sym_setup.entry_price}", annotation_font_color="#38bdf8")
                fig.add_hline(y=sym_setup.stop_loss, line_dash="dash", line_color="#ef4444", annotation_text=f"SL {sym_setup.stop_loss}", annotation_font_color="#f87171")
                fig.add_hline(y=sym_setup.tp2_price, line_dash="dot", line_color="#10b981", annotation_text=f"1:{sym_setup.rr_ratio} TP {sym_setup.tp2_price}", annotation_font_color="#34d399")

            fig.update_layout(
                template="plotly_dark",
                paper_bgcolor="#111827",
                plot_bgcolor="#0f172a",
                font={"color": "#e2e8f0"},
                xaxis_rangeslider_visible=False,
                height=480,
                margin={"l": 12, "r": 12, "t": 30, "b": 16},
                legend={"orientation": "h", "y": 1.04, "font": {"color": "#f1f5f9"}},
            )
            st.plotly_chart(fig, use_container_width=True)
        else:
            st.info(f"No 4H candle data cached yet for {chart_sym}. Click 'Scan Live Delta Markets' above.")

        # Bottom Data Tabs
        tab_zones, tab_pos, tab_ord, tab_trd, tab_pnl = st.tabs(
            ["Active S&D Zones", "Open Positions", "Pending Orders", "Trade History", "PnL Breakdown"]
        )
        with tab_zones:
            z_rows = [
                {
                    "zone_id": z.zone_id, "pattern": z.pattern, "direction": z.direction,
                    "proximal": z.proximal, "distal": z.distal, "score": z.score,
                    "touches": z.touches, "state": z.state, "caused_bos": z.caused_bos, "fvg": z.has_fvg,
                }
                for z in sym_zones
            ]
            if z_rows:
                st.dataframe(pd.DataFrame(z_rows), use_container_width=True, height=230)
            else:
                st.info(f"No Supply & Demand zones detected yet for {chart_sym}.")
        with tab_pos:
            pos_data = _api_get("/positions") or []
            st.dataframe(pd.DataFrame(pos_data), use_container_width=True, height=230) if pos_data else st.info("No open positions.")
        with tab_ord:
            ord_data = _api_get("/orders") or []
            st.dataframe(pd.DataFrame(ord_data), use_container_width=True, height=230) if ord_data else st.info("No pending orders.")
        with tab_trd:
            tr_data = _api_get("/trades") or []
            st.dataframe(pd.DataFrame(tr_data), use_container_width=True, height=230) if tr_data else st.info("No recorded trades yet.")
        with tab_pnl:
            st.json(pnl)

    with col_admin:
        _render_right_admin_panel(cfg, status)


if __name__ == "__main__":
    render_dashboard()
