"""Unified CLI entrypoint for Delta Exchange 4H Supply & Demand Autopilot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import uvicorn
from dotenv import load_dotenv

from delta_autopilot.api.app import create_app
from delta_autopilot.api.state import BotRuntimeState
from delta_autopilot.backtest import (
    export_html_report,
    run_backtest,
    run_monte_carlo,
    run_walk_forward_optimization,
)
from delta_autopilot.config import AppConfig, load_config
from delta_autopilot.data import CandleStore, ClosedCandleGatekeeper, Database
from delta_autopilot.data.candle_store import RESOLUTION_SECONDS
from delta_autopilot.data.models import ZoneRow
from delta_autopilot.exchange import ENVIRONMENT_URLS, DeltaRestClient, DeltaWebSocketClient
from delta_autopilot.execution import OrderManager, reconcile_startup_state
from delta_autopilot.execution.paper_broker import PaperBroker
from delta_autopilot.notifications.logging_setup import setup_logging
from delta_autopilot.notifications.telegram_bot import TelegramNotifier
from delta_autopilot.notifications.whatsapp_notifier import WhatsAppNotifier
from delta_autopilot.risk import RiskEngine
from delta_autopilot.strategy import build_possible_setups, scan_universe

logger = logging.getLogger("delta_autopilot.main")


def _resolve_urls(cfg: AppConfig) -> tuple[str, str, str]:
    preset = ENVIRONMENT_URLS[cfg.exchange.environment]
    rest_url = os.getenv("DELTA_REST_BASE_URL") or cfg.exchange.rest_base_url or preset["rest"]
    ws_pub = os.getenv("DELTA_WS_PUBLIC_URL") or cfg.exchange.ws_public_url or preset["ws_public"]
    ws_priv = os.getenv("DELTA_WS_PRIVATE_URL") or cfg.exchange.ws_private_url or preset["ws_private"]
    return rest_url, ws_pub, ws_priv


def enforce_live_safety_gate(cfg: AppConfig, non_interactive_phrase: str | None = None) -> None:
    """Require explicit config flag AND confirmation phrase before LIVE trading."""
    if not cfg.trading.live_trading_enabled:
        raise RuntimeError(
            "LIVE MODE BLOCKED: Set `trading.live_trading_enabled: true` in config.yaml first."
        )
    expected = cfg.trading.confirmation_phrase_required
    provided = non_interactive_phrase or os.getenv("LIVE_CONFIRMATION_PHRASE", "")
    if provided.strip() != expected:
        if sys.stdin.isatty():
            typed = input(f"Type exact confirmation phrase '{expected}' to start LIVE trading: ")
            if typed.strip() == expected:
                return
        raise RuntimeError(
            f"LIVE MODE BLOCKED: Confirmation phrase mismatch. Set LIVE_CONFIRMATION_PHRASE='{expected}'."
        )


def _persist_zones(db: Database, zones_by_symbol: dict[str, list]) -> None:
    for sym, zlist in zones_by_symbol.items():
        for z in zlist[-30:]:
            db.upsert_zone(
                ZoneRow(
                    zone_id=z.zone_id,
                    symbol=sym,
                    timeframe=z.timeframe,
                    pattern=z.pattern,
                    direction=z.direction,
                    proximal=z.proximal,
                    distal=z.distal,
                    created_ts=z.created_ts,
                    score=z.score,
                    touches=z.touches,
                    state=z.state,
                )
            )


async def cmd_backtest(cfg: AppConfig, args: argparse.Namespace) -> None:
    db = Database(cfg.storage.database_url)
    store = CandleStore(db=db, cache_dir=cfg.storage.candle_cache_dir)
    rest_url, _, _ = _resolve_urls(cfg)

    async with DeltaRestClient(base_url=rest_url) as ex:
        products = await ex.fetch_products()
        store.exchange = ex
        end_ts = int(time.time())
        start_ts = end_ts - int(args.years * 365.25 * 86400)
        for sym in cfg.trading.symbols:
            for res in (cfg.trading.primary_timeframe, cfg.trading.htf_timeframe):
                await store.sync_candles(sym, res, start_ts, end_ts)

    c4h = {s: store.load_dataframe(s, cfg.trading.primary_timeframe) for s in cfg.trading.symbols}
    c1d = {s: store.load_dataframe(s, cfg.trading.htf_timeframe) for s in cfg.trading.symbols}

    result = run_backtest(cfg, c4h, products, candles_1d=c1d, initial_equity_override=args.equity)
    mc = run_monte_carlo(result.trades, result.metrics.initial_equity, runs=cfg.backtest.monte_carlo_runs)

    # Persist latest detected zones so the dashboard shows active zones immediately.
    report = scan_universe(c4h, c1d, {}, {}, cfg)
    _persist_zones(db, report.zones_by_symbol)

    out_path = Path(cfg.backtest.report_dir) / args.report_name
    export_html_report(result, c4h, output_path=out_path, monte_carlo=mc)
    print(f"Backtest complete -> {out_path}")
    print(result.metrics)

    if args.wfo:
        folds = run_walk_forward_optimization(cfg, c4h, products, candles_1d=c1d)
        for f in folds:
            print(f"WFO Fold {f.fold}: IS={f.in_sample_return_pct}% OOS={f.out_of_sample_return_pct}% PF={f.out_of_sample_pf}")


async def cmd_run_trader(cfg: AppConfig, mode: str) -> None:
    cfg.trading.mode = mode  # type: ignore[assignment]
    if mode == "live":
        enforce_live_safety_gate(cfg)

    api_key = os.getenv("DELTA_API_KEY", "")
    api_secret = os.getenv("DELTA_API_SECRET", "")
    rest_url, ws_pub, ws_priv = _resolve_urls(cfg)

    db = Database(cfg.storage.database_url)
    market_client = DeltaRestClient(base_url=rest_url, api_key=api_key, api_secret=api_secret)
    products = await market_client.fetch_products()
    store = CandleStore(db=db, exchange=market_client, cache_dir=cfg.storage.candle_cache_dir)

    if mode == "paper":
        exchange = PaperBroker(market_client, initial_equity=cfg.trading.initial_equity_usd, bt_cfg=cfg.backtest)
        await exchange.fetch_products()
    else:
        exchange = market_client

    risk_engine = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=cfg.trading.initial_equity_usd)
    order_manager = OrderManager(exchange, db, risk_engine, cfg)

    if mode == "live":
        summary = await reconcile_startup_state(exchange, db, risk_engine, products)
        logger.info("Startup reconciliation complete: %s", summary)

    rt_state = BotRuntimeState(
        cfg=cfg,
        db=db,
        risk_engine=risk_engine,
        order_manager=order_manager,
        running=True,
    )
    app = create_app(rt_state)
    tg = TelegramNotifier(
        bot_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
        state=rt_state,
    )
    wa = WhatsAppNotifier(
        provider=os.getenv("WHATSAPP_PROVIDER", cfg.whatsapp.provider),
        to_number=os.getenv("WHATSAPP_TO_NUMBER", ""),
        meta_phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
        meta_access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
        twilio_account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
        twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
        twilio_from_number=os.getenv("TWILIO_WHATSAPP_FROM", ""),
        callmebot_apikey=os.getenv("CALLMEBOT_APIKEY", ""),
    )

    gatekeeper = ClosedCandleGatekeeper()
    latest_prices: dict[str, float] = {}

    async def on_ws_msg(msg: dict) -> None:
        sym = msg.get("symbol")
        if sym and msg.get("close"):
            px = float(msg["close"])
            latest_prices[sym] = px
            if isinstance(exchange, PaperBroker):
                await exchange.process_price_update(sym, px, float(msg.get("high", px)), float(msg.get("low", px)))

    ws_pub_client = DeltaWebSocketClient(
        ws_url=ws_pub,
        channels=[{"name": "v2/ticker", "symbols": cfg.trading.symbols}],
        heartbeat_timeout=cfg.exchange.ws_heartbeat_timeout_s,
        rest_fallback_interval=cfg.exchange.rest_fallback_interval_s,
        on_message=on_ws_msg,
    )
    await ws_pub_client.start()

    uvi_cfg = uvicorn.Config(app, host=cfg.api.host, port=cfg.api.port, log_level="warning")
    server = uvicorn.Server(uvi_cfg)
    api_task = asyncio.create_task(server.serve())

    try:
        while rt_state.running:
            now_ts = int(time.time())
            c4h_map = {}
            c1d_map = {}
            cltf_map = {}
            funding_map = {}

            for sym in cfg.trading.symbols:
                lookback_4h = now_ts - 260 * RESOLUTION_SECONDS[cfg.trading.primary_timeframe]
                await store.sync_candles(sym, cfg.trading.primary_timeframe, lookback_4h, now_ts)
                await store.sync_candles(sym, cfg.trading.htf_timeframe, now_ts - 120 * 86400, now_ts)
                df4 = gatekeeper.filter_closed_df(store.load_dataframe(sym, cfg.trading.primary_timeframe), cfg.trading.primary_timeframe, now_ts)
                df1d = gatekeeper.filter_closed_df(store.load_dataframe(sym, cfg.trading.htf_timeframe), cfg.trading.htf_timeframe, now_ts)
                c4h_map[sym] = df4
                c1d_map[sym] = df1d

                tick = await exchange.fetch_ticker(sym)
                funding_map[sym] = tick.funding_rate

            scan = scan_universe(c4h_map, c1d_map, cltf_map, funding_map, cfg)
            _persist_zones(db, scan.zones_by_symbol)
            rt_state.last_scan_ts = now_ts

            # Trigger WhatsApp alert whenever a 1:2+ setup is READY/APPROACHING for BTC, ETH, or Gold
            wa_allowed_syms = set(cfg.whatsapp.alert_symbols or cfg.trading.symbols)
            if cfg.whatsapp.enabled and wa.enabled and cfg.whatsapp.alert_on_setup_detected:
                setups, _ = build_possible_setups(c4h_map, c1d_map, cfg)
                ready_statuses = {"READY_RETEST", "APPROACHING_ZONE"} if cfg.whatsapp.alert_on_approaching else {"READY_RETEST"}
                for stp in setups:
                    if stp.symbol not in wa_allowed_syms or stp.status not in ready_statuses:
                        continue
                    if not stp.entry_price or not stp.stop_loss or not stp.tp2_price or (stp.rr_ratio or 0) < cfg.entry_exit.min_rr:
                        continue
                    lots = int(cfg.risk.fixed_lots_per_symbol.get(stp.symbol, cfg.risk.fixed_lots_default))
                    await wa.notify_trade_setup(
                        zone_id=f"{stp.symbol}_{stp.pattern}_{stp.proximal}",
                        symbol=stp.symbol,
                        direction=stp.direction,
                        pattern=stp.pattern,
                        score=stp.zone_score,
                        proximal=stp.proximal or stp.entry_price,
                        distal=stp.distal or stp.stop_loss,
                        entry=stp.entry_price,
                        sl=stp.stop_loss,
                        tp1=stp.tp1_price or stp.entry_price,
                        tp2=stp.tp2_price,
                        rr_ratio=stp.rr_ratio or 2.0,
                        lots=lots,
                        leverage=cfg.risk.target_leverage,
                    )

            for sig in scan.signals:
                if sig.symbol not in products:
                    continue
                tick = await exchange.fetch_ticker(sig.symbol)
                dec = risk_engine.evaluate_signal(sig, products[sig.symbol], now_ts, tick.best_bid, tick.best_ask)
                if dec.approved and dec.sizing is not None:
                    if cfg.whatsapp.enabled and wa.enabled and cfg.whatsapp.alert_on_setup_detected and sig.symbol in wa_allowed_syms:
                        zone_match = next(
                            (z for z in scan.zones_by_symbol.get(sig.symbol, []) if z.zone_id == sig.zone_id),
                            None,
                        )
                        await wa.notify_trade_setup(
                            zone_id=sig.zone_id,
                            symbol=sig.symbol,
                            direction=sig.direction,
                            pattern=sig.zone_pattern,
                            score=sig.zone_score,
                            proximal=zone_match.proximal if zone_match else sig.entry_price,
                            distal=zone_match.distal if zone_match else sig.stop_loss,
                            entry=sig.entry_price,
                            sl=sig.stop_loss,
                            tp1=sig.tp1_price,
                            tp2=sig.tp2_price,
                            rr_ratio=sig.rr_ratio,
                            lots=dec.sizing.size,
                            leverage=dec.sizing.leverage,
                        )
                    tr = await order_manager.submit_entry(sig, dec, products[sig.symbol])
                    if tr:
                        if tg.enabled:
                            await tg.notify_trade_opened(sig.symbol, sig.direction, tr.size, tr.entry_price, tr.sl_price, tr.tp2_price, sig.zone_score)
                        if cfg.whatsapp.enabled and wa.enabled and cfg.whatsapp.alert_on_retest_confirmed and tr.status == "open" and sig.symbol in wa_allowed_syms:
                            await wa.notify_retest_confirmed(
                                trade_key=tr.trade_id,
                                symbol=sig.symbol,
                                direction=sig.direction,
                                pattern=sig.zone_pattern,
                                confirm_reason=str(sig.metadata.get("confirm_reason", "retest_confirmed")),
                                entry=tr.entry_price,
                                sl=tr.sl_price,
                                tp1=tr.tp1_price,
                                tp2=tr.tp2_price,
                                rr_ratio=sig.rr_ratio,
                                lots=tr.size,
                                leverage=tr.leverage,
                                risk_usd=dec.sizing.risk_usd,
                            )

            await asyncio.sleep(cfg.trading.scan_interval_seconds)
    finally:
        server.should_exit = True
        await ws_pub_client.stop()
        await market_client.close()
        await api_task


def cmd_api_only(cfg: AppConfig) -> None:
    db = Database(cfg.storage.database_url)
    re = RiskEngine(cfg.risk, cfg.entry_exit, initial_equity=cfg.trading.initial_equity_usd)
    rest_url, _, _ = _resolve_urls(cfg)
    market_client = DeltaRestClient(
        base_url=rest_url,
        api_key=os.getenv("DELTA_API_KEY", ""),
        api_secret=os.getenv("DELTA_API_SECRET", ""),
    )
    om = None
    if cfg.trading.mode == "paper":
        paper = PaperBroker(market_client, initial_equity=cfg.trading.initial_equity_usd, bt_cfg=cfg.backtest)
        om = OrderManager(paper, db, re, cfg)
    rt = BotRuntimeState(cfg=cfg, db=db, risk_engine=re, order_manager=om, running=False)
    app = create_app(rt)
    uvicorn.run(app, host=cfg.api.host, port=cfg.api.port)


def cmd_dashboard_only() -> None:
    dash_path = Path(__file__).parent / "dashboard" / "app.py"
    subprocess.run([sys.executable, "-m", "streamlit", "run", str(dash_path)], check=True)


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description="Delta Exchange 4H Supply & Demand Autopilot")
    parser.add_argument("--config", default="config/config.yaml", help="Path to config.yaml")
    sub = parser.add_subparsers(dest="command", required=True)

    p_bt = sub.add_parser("backtest", help="Run event-driven backtest and export HTML report")
    p_bt.add_argument("--years", type=float, default=2.2)
    p_bt.add_argument("--equity", type=float, default=None)
    p_bt.add_argument("--report-name", default="btc_eth_2yr_backtest.html")
    p_bt.add_argument("--wfo", action="store_true", help="Also run Optuna walk-forward validation")

    sub.add_parser("paper", help="Run paper trading autopilot + FastAPI backend")
    sub.add_parser("live", help="Run live trading autopilot (requires explicit double confirmation)")
    sub.add_parser("api", help="Run FastAPI backend server standalone")
    sub.add_parser("dashboard", help="Launch Streamlit monitoring & control dashboard")
    sub.add_parser("test-whatsapp", help="Send a test WhatsApp alert using .env credentials")
    sub.add_parser("test-delta", help="Verify Delta Exchange API key & fetch wallet balance")

    args = parser.parse_args()
    cfg = load_config(args.config)
    setup_logging(
        log_dir=cfg.logging.log_dir,
        level=cfg.logging.level,
        max_bytes=cfg.logging.max_bytes,
        backup_count=cfg.logging.backup_count,
        explicit_secrets=[
            os.getenv("DELTA_API_KEY", ""),
            os.getenv("DELTA_API_SECRET", ""),
            os.getenv("TELEGRAM_BOT_TOKEN", ""),
            os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
            os.getenv("TWILIO_AUTH_TOKEN", ""),
            os.getenv("CALLMEBOT_APIKEY", ""),
        ],
    )

    if args.command == "backtest":
        asyncio.run(cmd_backtest(cfg, args))
    elif args.command in {"paper", "live"}:
        asyncio.run(cmd_run_trader(cfg, args.command))
    elif args.command == "api":
        cmd_api_only(cfg)
    elif args.command == "dashboard":
        cmd_dashboard_only()
    elif args.command == "test-whatsapp":
        wa = WhatsAppNotifier(
            provider=os.getenv("WHATSAPP_PROVIDER", cfg.whatsapp.provider),
            to_number=os.getenv("WHATSAPP_TO_NUMBER", ""),
            meta_phone_number_id=os.getenv("WHATSAPP_PHONE_NUMBER_ID", ""),
            meta_access_token=os.getenv("WHATSAPP_ACCESS_TOKEN", ""),
            twilio_account_sid=os.getenv("TWILIO_ACCOUNT_SID", ""),
            twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", ""),
            twilio_from_number=os.getenv("TWILIO_WHATSAPP_FROM", ""),
            callmebot_apikey=os.getenv("CALLMEBOT_APIKEY", ""),
            waha_base_url=os.getenv("WAHA_BASE_URL", ""),
            waha_api_key=os.getenv("WAHA_API_KEY", ""),
        )
        ok = asyncio.run(
            wa.send_text(
                "✅ AlgoDhruva WhatsApp Connected! Setup-ready & 1:2 RR retest alerts active for: "
                + ", ".join(cfg.whatsapp.alert_symbols)
            )
        )
        print("WhatsApp test sent:", ok)
    elif args.command == "test-delta":
        env_override = os.getenv("DELTA_ENVIRONMENT", "").strip()
        if env_override in ENVIRONMENT_URLS:
            cfg.exchange.environment = env_override  # type: ignore[assignment]
        rest_url, _, _ = _resolve_urls(cfg)
        api_key = os.getenv("DELTA_API_KEY", "").strip()
        api_secret = os.getenv("DELTA_API_SECRET", "").strip()

        async def _check_delta() -> None:
            async with DeltaRestClient(base_url=rest_url, api_key=api_key, api_secret=api_secret) as client:
                bals = await client.fetch_balances()
                pos = await client.fetch_positions()
                print("Delta Connected:", cfg.exchange.environment, rest_url)
                print("Balances:", [(b.asset_symbol, b.balance, b.available_balance) for b in bals])
                print("Open positions:", len(pos))

        asyncio.run(_check_delta())


if __name__ == "__main__":
    main()
