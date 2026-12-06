"""AlgoDhruva — Full-Width Live Market & Intraday/4H S&D Trade Dashboard."""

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
from delta_autopilot.strategy.scalper import scan_15m_scalps
from delta_autopilot.strategy.setup_board import ASSET_LABELS, PossibleTradeSetup, build_possible_setups

APP_NAME = "AlgoDhruva"
API_URL = os.getenv("API_BASE_URL", "http://127.0.0.1:8000").rstrip("/")

CUSTOM_CSS = """
<style>
  .stApp { background-color: #0b1120; color: #f1f5f9; }
  header[data-testid="stHeader"] { background: transparent; height: 2.5rem; }
  .block-container { padding-top: 2.8rem; padding-bottom: 2rem; max-width: 1520px; }
  .ad-topbar {
    display: flex; align-items: center; justify-content: space-between;
    background: linear-gradient(135deg, #111827 0%, #162033 100%);
    border: 1px solid #243044; border-radius: 12px;
    padding: 12px 20px; margin-bottom: 14px;
  }
  .ad-brand { font-size: 22px; font-weight: 800; color: #f8fafc; letter-spacing: 0.3px; }
  .ad-sub { font-size: 12px; color: #94a3b8; margin-top: 2px; }
  .ad-pill {
    display: inline-block; padding: 4px 11px; border-radius: 999px;
    font-size: 11px; font-weight: 700; letter-spacing: 0.4px;
  }
  .ad-pill-ok { background: rgba(16, 185, 129, 0.16); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.4); }
  .ad-pill-warn { background: rgba(245, 158, 11, 0.16); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.4); }
  .ad-pill-kill { background: rgba(239, 68, 68, 0.18); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.45); }

  .ad-ticker-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(195px, 1fr));
    gap: 10px;
    margin-bottom: 16px;
  }
  .ad-card {
    background: #111827; border: 1px solid #243044; border-radius: 12px;
    padding: 13px 14px; transition: border-color 0.2s;
  }
  .ad-card-ready {
    border-color: rgba(16, 185, 129, 0.75);
    background: linear-gradient(180deg, rgba(16, 185, 129, 0.11), #111827);
  }
  .ad-card-watch {
    border-color: rgba(56, 189, 248, 0.55);
    background: linear-gradient(180deg, rgba(56, 189, 248, 0.06), #111827);
  }
  .ad-card-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
  .ad-asset-name { font-size: 13px; font-weight: 700; color: #f8fafc; }
  .ad-dir-long { font-size: 11px; font-weight: 700; color: #34d399; background: rgba(16,185,129,0.14); padding: 2px 7px; border-radius: 6px; }
  .ad-dir-short { font-size: 11px; font-weight: 700; color: #f87171; background: rgba(239,68,68,0.14); padding: 2px 7px; border-radius: 6px; }
  .ad-dir-none { font-size: 11px; font-weight: 700; color: #94a3b8; background: rgba(148,163,184,0.12); padding: 2px 7px; border-radius: 6px; }
  .ad-price-row { display: flex; align-items: baseline; gap: 8px; margin: 4px 0 8px 0; }
  .ad-price { font-size: 20px; font-weight: 800; color: #ffffff; }
  .ad-chg-pos { font-size: 12px; font-weight: 700; color: #34d399; }
  .ad-chg-neg { font-size: 12px; font-weight: 700; color: #f87171; }
  .ad-levels { font-size: 12px; line-height: 1.55; color: #cbd5e1; border-top: 1px solid #1f2937; padding-top: 7px; }
  .ad-levels b { color: #f8fafc; }
  .ad-status { font-size: 11px; color: #94a3b8; margin-top: 6px; }
</style>
"""


def _fmt_px(val: float | None) -> str:
    if val is None or val == 0:
        return "—"
    if val >= 1000:
        return f"${val:,.1f}"
    if val >= 10:
        return f"${val:,.2f}"
    return f"${val:,.4f}"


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


@st.cache_data(ttl=15)
def _fetch_live_tickers(rest_url: str, symbols: tuple[str, ...]) -> tuple[dict[str, float], dict[str, float]]:
    """Fetch real-time Delta Exchange prices and 24h % changes."""
    prices: dict[str, float] = {}
    changes: dict[str, float] = {}
    try:
        resp = requests.get(
            f"{rest_url.rstrip('/')}/v2/tickers",
            params={"contract_types": "perpetual_futures"},
            timeout=5.0,
        )
        if resp.status_code == 200:
            sym_set = set(symbols)
            for item in resp.json().get("result") or []:
                sym = item.get("symbol")
                if sym not in sym_set:
                    continue
                close_px = float(item.get("close") or item.get("mark_price") or 0.0)
                open_px = float(item.get("open") or 0.0)
                if close_px > 0:
                    prices[sym] = close_px
                if close_px > 0 and open_px > 0:
                    changes[sym] = round((close_px - open_px) / open_px * 100.0, 2)
    except Exception:
        pass
    return prices, changes


async def _refresh_market_data(cfg, store: CandleStore, tf: str) -> None:
    rest_url = ENVIRONMENT_URLS[cfg.exchange.environment]["rest"]
    end_ts = int(time.time())
    lookback = 7 * 86400 if tf == "15m" else (30 * 86400 if tf == "1h" else 90 * 86400)
    async with DeltaRestClient(base_url=rest_url) as ex:
        store.exchange = ex
        for sym in cfg.trading.symbols:
            try:
                await store.sync_candles(sym, tf, end_ts - lookback, end_ts)
                if tf != "15m":
                    await store.sync_candles(sym, "1d", end_ts - 150 * 86400, end_ts)
            except Exception:
                pass


def _render_whatsapp_panel(cfg) -> None:
    st.markdown("### WhatsApp Member Alerts (Up to 3 Members — No CallMeBot)")
    st.caption(
        f"Auto-alerts active for **{', '.join(cfg.whatsapp.alert_symbols)}** on `1:2+ RR` setups & retests. "
        "Add up to 3 phone numbers below — no per-member CallMeBot keys required."
    )
    wa_stat = _api_get("/admin/whatsapp-status") or {}
    saved_nums = list(wa_stat.get("member_numbers") or [])
    if not saved_nums:
        env_nums = os.getenv("WHATSAPP_TO_NUMBERS") or os.getenv("WHATSAPP_TO_NUMBER", "+919766400584")
        saved_nums = [x.strip() for x in env_nums.split(",") if x.strip()]

    m1_def = saved_nums[0] if len(saved_nums) > 0 else "+919766400584"
    m2_def = saved_nums[1] if len(saved_nums) > 1 else ""
    m3_def = saved_nums[2] if len(saved_nums) > 2 else ""

    with st.form("wa_quick_link_form"):
        prov_opts = ["waha", "meta", "twilio"]
        cur_prov = str(wa_stat.get("provider") or cfg.whatsapp.provider)
        p_idx = prov_opts.index(cur_prov) if cur_prov in prov_opts else 0
        wa_prov = st.selectbox(
            "Sender Gateway",
            prov_opts,
            index=p_idx,
            format_func=lambda x: {
                "waha": "waha (Phone Numbers Only — scan sender QR once)",
                "meta": "meta (Meta WhatsApp Cloud API)",
                "twilio": "twilio (Twilio WhatsApp API)",
            }.get(x, x),
        )
        c1, c2, c3 = st.columns(3)
        m1 = c1.text_input("Member 1 Phone", value=m1_def, placeholder="+919766400584")
        m2 = c2.text_input("Member 2 Phone (optional)", value=m2_def, placeholder="+9198XXXXXXXX")
        m3 = c3.text_input("Member 3 Phone (optional)", value=m3_def, placeholder="+9198XXXXXXXX")
        wa_waha = st.text_input(
            "WAHA Bridge URL (for `waha` sender)",
            value=str(wa_stat.get("waha_base_url") or os.getenv("WAHA_BASE_URL", "http://localhost:3000")),
        )
        if st.form_submit_button("Save Members & Send Test Alert", type="primary", use_container_width=True):
            nums = [x.strip() for x in (m1, m2, m3) if x.strip()]
            ok, res = _api_post(
                "/admin/whatsapp-link",
                {
                    "provider": wa_prov,
                    "member_numbers": nums,
                    "waha_base_url": wa_waha,
                    "send_test": True,
                },
            )
            if ok:
                st.success(f"Saved {len(res.get('member_numbers', []))} member(s)! Delivery: {res.get('delivery')}")
            else:
                st.error(f"Sign in via Admin (2FA) first or check gateway: {res}")
    st.caption(
        "Using `waha` on Oracle/Docker: open `http://<SERVER_IP>:3000` once, scan the WhatsApp Web QR code with your sender phone, "
        "and all 2–3 member numbers above receive alerts automatically."
    )


def _render_admin_panel(cfg, status: dict) -> None:
    st.markdown("### Admin Panel • Google Authenticator 2FA")
    boot = _api_get("/admin/bootstrap-status")
    if boot is None:
        st.error("API backend offline (`http://127.0.0.1:8000`).")
        return

    if not boot.get("enrolled") or not boot.get("totp_enabled"):
        st.info("First-time setup: Create Admin password & link **Google Authenticator**.")
        c1, c2 = st.columns(2)
        with c1:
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
        with c2:
            pending = st.session_state.get("pending_2fa_setup")
            if pending:
                qr_bytes = base64.b64decode(pending["qr_data_uri"].split(",", 1)[1])
                st.image(qr_bytes, width=180)
                st.code(pending["totp_secret"], language="text")
                with st.form("verify_2fa_setup_form"):
                    otp = st.text_input("6-digit Google Authenticator code", max_chars=6)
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
                            st.success("2FA activated!")
                            st.rerun()
                        else:
                            st.error(f"Invalid code: {res}")
        return

    me = _api_get("/admin/me", use_auth=True) if st.session_state.get("admin_token") else None
    if me is None:
        st.session_state.pop("admin_token", None)
        with st.form("admin_login_form"):
            c1, c2, c3, c4 = st.columns([1.2, 1.2, 1.2, 1.0])
            u = c1.text_input("Username", value=str(boot.get("username") or "admin"))
            p = c2.text_input("Password", type="password")
            otp = c3.text_input("Google Authenticator (6 digits)", max_chars=6, placeholder="000000")
            c4.markdown("<div style='height:27px'></div>", unsafe_allow_html=True)
            if c4.form_submit_button("Login with 2FA", type="primary", use_container_width=True):
                ok, res = _api_post("/admin/login", {"username": u, "password": p, "totp_code": otp}, use_auth=False)
                if ok:
                    st.session_state["admin_token"] = res["session_token"]
                    st.session_state["admin_user"] = res["username"]
                    st.rerun()
                else:
                    st.error(f"Login failed: {res}")
        return

    h1, h2 = st.columns([4, 1])
    h1.success(f"Signed in as **{me['username']}** (Google Authenticator 2FA Verified) | Equity: **${status['equity_usd']:,.2f}**")
    if h2.button("Logout", key="admin_logout_btn", use_container_width=True):
        _api_post("/admin/logout", use_auth=True)
        st.session_state.pop("admin_token", None)
        st.session_state.pop("admin_user", None)
        st.rerun()

    t_delta, t_ctrl, t_risk, t_live, t_logs = st.tabs(
        ["Delta Exchange Link", "Bot Controls & Kill", "Pairs & Risk", "Live Trading Gate", "Audit Logs"]
    )
    with t_delta:
        d_stat = _api_get("/admin/delta-status", use_auth=True) or {}
        if d_stat.get("configured"):
            st.success(f"Delta Key Configured: `{d_stat.get('masked_api_key')}` • Env: **{d_stat.get('environment')}**")
        else:
            st.warning("Delta Exchange API key not linked yet. Create a **Trading-Only** API key (NO withdrawals, IP whitelisted) on Delta Exchange.")
        with st.form("delta_link_form"):
            env_opts = ["india_testnet", "india_live", "global_testnet", "global_live"]
            cur_env = str(d_stat.get("environment") or cfg.exchange.environment)
            env_idx = env_opts.index(cur_env) if cur_env in env_opts else 0
            d_env = st.selectbox("Delta Environment (select india_live for real Delta India keys)", env_opts, index=env_idx)
            auto_det = st.checkbox("Auto-detect India Live / Testnet / Global if key differs", value=True)
            d_key = st.text_input("Delta API Key", type="password", placeholder="Paste Trading-Only API key")
            d_sec = st.text_input("Delta API Secret", type="password", placeholder="Paste API Secret")
            if st.form_submit_button("Verify & Link Delta Exchange Account", type="primary", use_container_width=True):
                ok, res = _api_post(
                    "/admin/delta-link",
                    {
                        "environment": d_env,
                        "api_key": d_key,
                        "api_secret": d_sec,
                        "save_to_env": True,
                        "auto_detect_environment": auto_det,
                    },
                )
                if ok:
                    st.success(f"Connected ({res.get('environment')})! Balances: {res.get('balances')} | Open Pos: {res.get('open_positions_count')}")
                else:
                    st.error(f"Connection failed: {res}")

    with t_ctrl:
        b1, b2, b3, b4 = st.columns(4)
        if b1.button("Pause Bot", use_container_width=True):
            _api_post("/control/pause")
            st.rerun()
        if b2.button("Resume Bot", use_container_width=True):
            _api_post("/control/resume")
            st.rerun()
        flatten = b3.checkbox("Flatten on Kill", value=cfg.risk.kill_switch_flatten_positions)
        if b4.button("EMERGENCY KILL SWITCH", type="primary", use_container_width=True):
            _api_post("/kill", {"reason": "admin_kill", "flatten": flatten})
            st.rerun()
        if status.get("kill_switch_active") and st.button("Reset Kill Switch"):
            _api_post("/control/reset-kill-switch")
            st.rerun()
    with t_risk:
        with st.form("admin_risk_form"):
            r1, r2, r3, r4 = st.columns(4)
            modes = ["fixed_usd", "fixed_lots", "risk_pct"]
            m_idx = modes.index(cfg.risk.sizing_mode) if cfg.risk.sizing_mode in modes else 0
            sizing_mode = r1.selectbox("Sizing Mode", modes, index=m_idx)
            trade_usd = r2.number_input("Trade Budget ($ USD)", min_value=0.5, max_value=10000.0, value=float(cfg.risk.fixed_trade_usd), step=0.5)
            t_lev = r3.number_input("Target Leverage (x)", min_value=1.0, max_value=200.0, value=float(cfg.risk.target_leverage), step=5.0)
            r_pct = r4.number_input("Risk / Trade (%)", min_value=0.1, max_value=100.0, value=float(cfg.risk.risk_per_trade_pct), step=0.25)
            if st.form_submit_button("Save Risk Policy"):
                ok, res = _api_post("/control/risk", {
                    "sizing_mode": sizing_mode,
                    "fixed_trade_usd": trade_usd,
                    "target_leverage": t_lev,
                    "risk_per_trade_pct": r_pct,
                })
                st.success("Saved") if ok else st.error(str(res))
    with t_live:
        live_on = bool(status.get("live_trading_enabled", False))
        with st.form("live_gate_form"):
            l1, l2, l3 = st.columns(3)
            target_live = l1.checkbox("Enable LIVE mode", value=live_on)
            phrase = l2.text_input("Confirmation Phrase", placeholder="I UNDERSTAND LIVE TRADING RISK")
            fresh_otp = l3.text_input("Fresh 6-digit 2FA Code", max_chars=6)
            if st.form_submit_button("Apply Live Gate"):
                ok, res = _api_post("/admin/toggle-live-gate", {"enable": target_live, "confirmation_phrase": phrase, "totp_code": fresh_otp})
                st.success(f"Updated: {res}") if ok else st.error(f"Rejected: {res}")
    with t_logs:
        logs = _api_get("/admin/audit-logs?limit=20", use_auth=True) or []
        if logs:
            st.dataframe(pd.DataFrame(logs)[["ts", "event_type", "message"]], use_container_width=True, height=180)


def render_dashboard() -> None:
    st.set_page_config(page_title=f"{APP_NAME} — Live Intraday & 4H S&D Setups", layout="wide", initial_sidebar_state="collapsed")
    st.markdown(CUSTOM_CSS, unsafe_allow_html=True)

    cfg = load_config(os.getenv("CONFIG_PATH", "config/config.yaml"))
    db = Database(cfg.storage.database_url)
    store = CandleStore(db=db, cache_dir=cfg.storage.candle_cache_dir)
    rest_url = ENVIRONMENT_URLS[cfg.exchange.environment]["rest"]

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

    # Top Header with quick WhatsApp & Admin Popovers (no cramped side column!)
    if status["kill_switch_active"]:
        pill_cls, pill_txt = "ad-pill-kill", "KILL SWITCH"
    elif status["paused"]:
        pill_cls, pill_txt = "ad-pill-warn", "PAUSED"
    else:
        pill_cls, pill_txt = "ad-pill-ok", "LIVE SCANNING"

    h_left, h_tf, h_wa, h_adm = st.columns([3.2, 1.2, 1.1, 1.1])
    with h_left:
        st.markdown(
            f"<div style='padding:4px 0;'>"
            f"<span class='ad-brand'>{APP_NAME}</span> "
            f"<span class='ad-pill {pill_cls}' style='margin-left:10px;'>{pill_txt}</span>"
            f"<div class='ad-sub'>Delta Exchange Live Prices • Supply &amp; Demand Entry / SL / 1:2 Target • {status['mode'].upper()}</div>"
            f"</div>",
            unsafe_allow_html=True,
        )
    with h_tf:
        tf_choice = st.selectbox("Setup Timeframe", ["Intraday (1H)", "Swing (4H)"], label_visibility="collapsed")
    tf = "1h" if tf_choice.startswith("Intraday") else "4h"

    with h_wa:
        show_wa = st.button("WhatsApp Alerts", use_container_width=True)
    with h_adm:
        show_adm = st.button("Admin (2FA)", use_container_width=True)

    if show_wa:
        st.session_state["open_drawer"] = None if st.session_state.get("open_drawer") == "wa" else "wa"
    if show_adm:
        st.session_state["open_drawer"] = None if st.session_state.get("open_drawer") == "adm" else "adm"

    if st.session_state.get("open_drawer") == "wa":
        with st.container(border=True):
            _render_whatsapp_panel(cfg)
    elif st.session_state.get("open_drawer") == "adm":
        with st.container(border=True):
            _render_admin_panel(cfg, status)

    # Fetch Live Delta Exchange Prices + Load Candles
    symbols = status["symbols"]
    live_prices, changes_24h = _fetch_live_tickers(rest_url, tuple(symbols))

    c_tf_map = {s: store.load_dataframe(s, tf).tail(260) for s in symbols}
    c_1d_map = {s: store.load_dataframe(s, "1d").tail(120) for s in symbols}
    setups, zones_by_sym = build_possible_setups(
        c_tf_map, c_1d_map, cfg, timeframe=tf, live_prices=live_prices, changes_24h=changes_24h
    )

    # TOP SECTION: Live Prices & Intraday/4H Trade Setup Cards for BTC, ETH, Gold, Silver, XRP, etc.
    top_l, top_r = st.columns([4.5, 1.0])
    top_l.markdown(f"### Live Markets & Possible {tf.upper()} Trade Setups (Entry • SL • 1:2 Target)")
    if top_r.button("Refresh Live", use_container_width=True):
        _fetch_live_tickers.clear()
        with st.spinner(f"Syncing live {tf.upper()} candles from Delta Exchange..."):
            asyncio.run(_refresh_market_data(cfg, db, store))
            st.rerun()

    cards_html = ['<div class="ad-ticker-grid">']
    for s in setups:
        card_cls = (
            "ad-card-ready" if s.status in {"READY_RETEST", "APPROACHING_ZONE"}
            else ("ad-card-watch" if s.status == "WATCHING_PULLBACK" else "")
        )
        dir_cls = "ad-dir-long" if s.direction == "long" else ("ad-dir-short" if s.direction == "short" else "ad-dir-none")
        dir_lbl = f"{s.direction.upper()} {s.pattern}" if s.direction != "-" else "NO SETUP"
        chg_html = ""
        if s.change_24h_pct is not None:
            c_cls = "ad-chg-pos" if s.change_24h_pct >= 0 else "ad-chg-neg"
            chg_html = f'<span class="{c_cls}">{s.change_24h_pct:+.2f}%</span>'

        dist_txt = f"{s.distance_pct:.2f}% from zone" if s.distance_pct is not None else "—"
        rr_txt = f"1:{s.rr_ratio}" if s.rr_ratio else "—"
        cards_html.append(
            f'<div class="ad-card {card_cls}">'
            f'<div class="ad-card-head"><span class="ad-asset-name">{s.asset_name}</span><span class="{dir_cls}">{dir_lbl}</span></div>'
            f'<div class="ad-price-row"><span class="ad-price">{_fmt_px(s.current_price)}</span>{chg_html}</div>'
            f'<div class="ad-levels">'
            f'Entry: <b>{_fmt_px(s.entry_price)}</b><br/>'
            f'SL: <b>{_fmt_px(s.stop_loss)}</b><br/>'
            f'Target ({rr_txt}): <b style="color:#34d399;">{_fmt_px(s.tp2_price)}</b>'
            f'</div>'
            f'<div class="ad-status">{s.status} • Score {s.zone_score:.0f} • {dist_txt}</div>'
            f'</div>'
        )
    cards_html.append("</div>")
    st.markdown("".join(cards_html), unsafe_allow_html=True)

    # Persist scanned zones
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

    # Full Trade Levels Table
    setup_rows = [
        {
            "Asset": s.asset_name,
            "Symbol": s.symbol,
            "Live Price": s.current_price,
            "24h %": f"{s.change_24h_pct:+.2f}%" if s.change_24h_pct is not None else "-",
            "Trend": f"{s.trend_bias} (1D: {s.htf_bias_1d})",
            "Status": s.status,
            "Side": s.direction.upper() if s.direction != "-" else "-",
            "Zone": f"{s.pattern} ({s.zone_score:.0f})" if s.pattern != "-" else "-",
            "Entry": s.entry_price,
            "Stop Loss": s.stop_loss,
            "TP1 (1R)": s.tp1_price,
            "Target (1:2)": s.tp2_price,
            "Dist %": s.distance_pct,
        }
        for s in setups
    ]
    st.dataframe(pd.DataFrame(setup_rows), use_container_width=True, height=275)

    # SEPARATE WINDOW BELOW LIVE TRADE: 15m Quick Scalping & Instant Trade Terminal
    with st.container(border=True):
        sc_head_l, sc_head_r = st.columns([4.2, 1.2])
        sc_head_l.markdown("### ⚡ 15m Quick Scalping & Instant Trade Window (1:2 RR)")
        if sc_head_r.button("Sync 15m Scalp Feed", use_container_width=True):
            _fetch_live_tickers.clear()
            with st.spinner("Syncing 15m candles from Delta Exchange..."):
                asyncio.run(_refresh_market_data(cfg, store, "15m"))
                st.rerun()

        c15m_map = {s: store.load_dataframe(s, "15m").tail(160) for s in symbols}
        scalps = scan_15m_scalps(c15m_map, cfg, live_prices=live_prices)
        scalp_by_sym = {sc.symbol: sc for sc in scalps}

        sc_left, sc_right = st.columns([1.65, 1.0], gap="medium")
        with sc_left:
            scalp_rows = [
                {
                    "Asset": sc.asset_name,
                    "Live": sc.live_price,
                    "15m Signal": sc.signal,
                    "Trigger": sc.trigger,
                    "RSI": sc.rsi14,
                    "Entry": sc.entry_price,
                    "SL": sc.stop_loss,
                    "Target (1:2)": sc.tp2_price,
                    "Score": sc.score,
                }
                for sc in scalps
            ]
            st.dataframe(pd.DataFrame(scalp_rows), use_container_width=True, height=235)

            sc_chart_sym = st.selectbox(
                "15m Scalp Chart Pair",
                options=symbols,
                key="scalp_chart_sym",
                format_func=lambda sym: f"{ASSET_LABELS.get(sym, sym)} [{sym}]",
            )
            df_15m = c15m_map.get(sc_chart_sym, pd.DataFrame()).tail(80).copy()
            sc_sel = scalp_by_sym.get(sc_chart_sym)
            if not df_15m.empty:
                xs15 = [datetime.fromtimestamp(int(t), tz=timezone.utc) for t in df_15m["timestamp"]]
                fig15 = go.Figure(
                    data=[
                        go.Candlestick(
                            x=xs15,
                            open=df_15m["open"],
                            high=df_15m["high"],
                            low=df_15m["low"],
                            close=df_15m["close"],
                            name=f"{sc_chart_sym} 15m",
                            increasing_line_color="#10b981",
                            decreasing_line_color="#ef4444",
                        ),
                        go.Scatter(x=xs15, y=ema(df_15m["close"], 9), name="EMA 9", line={"color": "#38bdf8", "width": 1.3}),
                        go.Scatter(x=xs15, y=ema(df_15m["close"], 21), name="EMA 21", line={"color": "#f59e0b", "width": 1.3}),
                    ]
                )
                if sc_sel and sc_sel.entry_price > 0 and sc_sel.stop_loss != sc_sel.entry_price:
                    fig15.add_hline(y=sc_sel.entry_price, line_dash="dash", line_color="#38bdf8", annotation_text=f"Entry {sc_sel.entry_price}", annotation_position="top left", annotation_font_color="#38bdf8")
                    fig15.add_hline(y=sc_sel.stop_loss, line_dash="dash", line_color="#ef4444", annotation_text=f"SL {sc_sel.stop_loss}", annotation_position="bottom left", annotation_font_color="#f87171")
                    fig15.add_hline(y=sc_sel.tp2_price, line_dash="dot", line_color="#10b981", annotation_text=f"1:2 TP {sc_sel.tp2_price}", annotation_position="top left", annotation_font_color="#34d399")
                fig15.update_layout(
                    template="plotly_dark",
                    paper_bgcolor="#111827",
                    plot_bgcolor="#0f172a",
                    font={"color": "#e2e8f0"},
                    xaxis_rangeslider_visible=False,
                    height=275,
                    margin={"l": 10, "r": 10, "t": 24, "b": 10},
                    legend={"orientation": "h", "y": 1.06, "font": {"color": "#f1f5f9"}},
                )
                st.plotly_chart(fig15, use_container_width=True)
            else:
                st.info(f"No 15m candles cached yet for {sc_chart_sym}. Click 'Sync 15m Scalp Feed'.")

        with sc_right:
            st.markdown("#### Instant Trade Ticket (15m Scalp)")
            ticket_sym = sc_chart_sym
            sc_t = scalp_by_sym.get(ticket_sym)
            default_px = float(sc_t.live_price if sc_t and sc_t.live_price > 0 else 100.0)
            default_sl = float(sc_t.stop_loss if sc_t and sc_t.stop_loss > 0 else default_px * 0.995)
            default_tp1 = float(sc_t.tp1_price if sc_t and sc_t.tp1_price > 0 else default_px * 1.005)
            default_tp2 = float(sc_t.tp2_price if sc_t and sc_t.tp2_price > 0 else default_px * 1.01)
            default_lots = int(cfg.risk.fixed_lots_per_symbol.get(ticket_sym, cfg.risk.fixed_lots_default))
            if cfg.risk.sizing_mode == "fixed_usd":
                cv_approx = {"BTCUSD": 0.001, "ETHUSD": 0.01, "PAXGUSD": 0.001, "SLVONUSD": 0.1, "XRPUSD": 1.0, "SOLUSD": 1.0, "BNBUSD": 0.1}.get(ticket_sym, 1.0)
                est_lots = int((cfg.risk.fixed_trade_usd * cfg.risk.target_leverage) / max(default_px * cv_approx, 1e-9))
                default_lots = max(1, est_lots)

            st.caption(f"Selected: **{ASSET_LABELS.get(ticket_sym, ticket_sym)}** | Signal: **{sc_t.signal if sc_t else 'WAIT'}** ({sc_t.trigger if sc_t else ''})")
            ord_type = st.selectbox("Execution Type", ["market_order", "limit_order"], format_func=lambda x: "Market (Instant Fill)" if x == "market_order" else "Limit (At Entry Price)")
            lots_in = st.number_input("Lots (Contracts)", min_value=1, max_value=10000, value=default_lots, step=1)
            entry_in = st.number_input("Entry Price", value=default_px, format="%.4f")
            sl_in = st.number_input("Stop Loss (SL)", value=default_sl, format="%.4f")
            tp2_in = st.number_input("Target (1:2 RR)", value=default_tp2, format="%.4f")

            risk_dist = abs(entry_in - sl_in)
            tp1_calc = (entry_in + risk_dist) if tp2_in >= entry_in else (entry_in - risk_dist)

            b_buy, b_sell = st.columns(2)
            if b_buy.button("INSTANT BUY / LONG", type="primary", use_container_width=True):
                sl_buy = sl_in if sl_in < entry_in else (entry_in - max(risk_dist, entry_in * 0.003))
                tp1_buy = entry_in + abs(entry_in - sl_buy)
                tp2_buy = tp2_in if tp2_in > entry_in else (entry_in + 2.0 * abs(entry_in - sl_buy))
                ok, res = _api_post(
                    "/scalp/instant-trade",
                    {
                        "symbol": ticket_sym, "direction": "long",
                        "entry_price": entry_in, "stop_loss": sl_buy,
                        "tp1_price": tp1_buy, "tp2_price": tp2_buy,
                        "lots": int(lots_in), "order_type": ord_type,
                    },
                )
                st.success(f"LONG Executed: {res}") if ok else st.error(f"Blocked: {res}")
            if b_sell.button("INSTANT SELL / SHORT", use_container_width=True):
                sl_sell = sl_in if sl_in > entry_in else (entry_in + max(risk_dist, entry_in * 0.003))
                tp1_sell = entry_in - abs(sl_sell - entry_in)
                tp2_sell = tp2_in if tp2_in < entry_in else (entry_in - 2.0 * abs(sl_sell - entry_in))
                ok, res = _api_post(
                    "/scalp/instant-trade",
                    {
                        "symbol": ticket_sym, "direction": "short",
                        "entry_price": entry_in, "stop_loss": sl_sell,
                        "tp1_price": tp1_sell, "tp2_price": tp2_sell,
                        "lots": int(lots_in), "order_type": ord_type,
                    },
                )
                st.success(f"SHORT Executed: {res}") if ok else st.error(f"Blocked: {res}")
            st.caption(f"TP1 (1:1 BE): {_fmt_px(tp1_calc)} • Mode: {status['mode'].upper()} • RiskEngine & SL-before-liquidation enforced.")

    # Full-Width Interactive Candlestick Chart + Entry/SL/Target Overlay
    c_sym, c_bars, c_ema = st.columns([1.6, 1.4, 1.0])
    chart_sym = c_sym.selectbox(
        "Inspect Chart",
        options=symbols,
        format_func=lambda sym: f"{ASSET_LABELS.get(sym, sym)} [{sym}]",
    )
    bar_count = c_bars.slider(f"{tf.upper()} Candles", min_value=60, max_value=260, value=140, step=20)
    show_emas = c_ema.checkbox("Show EMA 50/200", value=True)

    df_chart = c_tf_map.get(chart_sym, pd.DataFrame()).tail(bar_count).copy()
    sym_zones = zones_by_sym.get(chart_sym, [])
    sym_setup = next((s for s in setups if s.symbol == chart_sym), None)

    if not df_chart.empty:
        xs = [datetime.fromtimestamp(int(t), tz=timezone.utc) for t in df_chart["timestamp"]]
        fig = go.Figure(
            data=[
                go.Candlestick(
                    x=xs,
                    open=df_chart["open"],
                    high=df_chart["high"],
                    low=df_chart["low"],
                    close=df_chart["close"],
                    name=chart_sym,
                    increasing_line_color="#10b981",
                    decreasing_line_color="#ef4444",
                )
            ]
        )
        if show_emas and len(df_chart) >= 50:
            fig.add_trace(go.Scatter(x=xs, y=ema(df_chart["close"], 50), name="EMA 50", line={"color": "#38bdf8", "width": 1.4}))
        if show_emas and len(df_chart) >= 200:
            fig.add_trace(go.Scatter(x=xs, y=ema(df_chart["close"], 200), name="EMA 200", line={"color": "#f59e0b", "width": 1.5}))

        for z in sym_zones:
            if z.state not in {"fresh", "tested"}:
                continue
            color = "rgba(16, 185, 129, 0.16)" if z.direction == "demand" else "rgba(239, 68, 68, 0.16)"
            line_col = "#10b981" if z.direction == "demand" else "#ef4444"
            fig.add_hrect(
                y0=min(z.proximal, z.distal),
                y1=max(z.proximal, z.distal),
                fillcolor=color,
                line_color=line_col,
                line_width=1,
                annotation_text=f"{z.pattern} ({z.score:.0f})",
                annotation_position="top right",
                annotation_font_color="#e2e8f0",
            )

        if sym_setup and sym_setup.entry_price and sym_setup.stop_loss and sym_setup.tp2_price:
            fig.add_hline(y=sym_setup.entry_price, line_dash="dash", line_color="#38bdf8", annotation_text=f"Entry {sym_setup.entry_price}", annotation_position="top left", annotation_font_color="#38bdf8")
            fig.add_hline(y=sym_setup.stop_loss, line_dash="dash", line_color="#ef4444", annotation_text=f"SL {sym_setup.stop_loss}", annotation_position="bottom left", annotation_font_color="#f87171")
            fig.add_hline(y=sym_setup.tp2_price, line_dash="dot", line_color="#10b981", annotation_text=f"1:{sym_setup.rr_ratio} Target {sym_setup.tp2_price}", annotation_position="top left", annotation_font_color="#34d399")

        fig.update_layout(
            template="plotly_dark",
            paper_bgcolor="#111827",
            plot_bgcolor="#0f172a",
            font={"color": "#e2e8f0"},
            xaxis_rangeslider_visible=False,
            height=470,
            margin={"l": 12, "r": 12, "t": 30, "b": 16},
            legend={"orientation": "h", "y": 1.04, "font": {"color": "#f1f5f9"}},
        )
        st.plotly_chart(fig, use_container_width=True)
    else:
        st.info(f"No {tf.upper()} candles cached yet for {chart_sym}. Click 'Refresh Live' above.")

    # Bottom Tabs (Zones, Positions, Orders, Trades, PnL)
    tab_zones, tab_pos, tab_ord, tab_trd, tab_pnl = st.tabs(
        [f"Active {tf.upper()} S&D Zones", "Open Positions", "Pending Orders", "Trade History", "Account & PnL"]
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
            st.dataframe(pd.DataFrame(z_rows), use_container_width=True, height=220)
        else:
            st.info("No zones detected yet.")
    with tab_pos:
        pos_data = _api_get("/positions") or []
        if pos_data:
            st.dataframe(pd.DataFrame(pos_data), use_container_width=True, height=220)
        else:
            st.info("No open positions.")
    with tab_ord:
        ord_data = _api_get("/orders") or []
        if ord_data:
            st.dataframe(pd.DataFrame(ord_data), use_container_width=True, height=220)
        else:
            st.info("No pending orders.")
    with tab_trd:
        tr_data = _api_get("/trades") or []
        if tr_data:
            st.dataframe(pd.DataFrame(tr_data), use_container_width=True, height=220)
        else:
            st.info("No recorded trades yet.")
    with tab_pnl:
        st.json({"equity_usd": status["equity_usd"], "available_margin_usd": status["available_margin_usd"], **pnl})


if __name__ == "__main__":
    render_dashboard()
