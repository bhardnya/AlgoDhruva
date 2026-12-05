# AlgoDhruva — Delta Exchange 4H Supply & Demand Autopilot

Production-grade automated perpetual futures trading system for **Delta Exchange** (India endpoint `https://api.india.delta.exchange` & Global `https://api.delta.exchange`), built around a **4H Supply & Demand** zone strategy with **1:2+ Risk-to-Reward**, EMA trend filtering, market structure analysis, an independent Risk Engine, WhatsApp setup/retest alerts, and a **2FA-protected Admin Panel**.

---

## Security First (API Keys)
- **Never** commit `.env` or share API keys/secrets. Logs automatically redact credentials.
- Create Delta Exchange API keys with **Trading permission ONLY** — **disable Withdrawal permission**.
- Enable **strict IP whitelisting** on your Delta Exchange API key.
- Always validate on **Delta Testnet (`india_testnet`)** and **Paper mode** before enabling Live trading.

---

## Architecture
- `exchange/` — Async Delta v2 REST + WebSocket client (`HMAC-SHA256` auth, weighted rate limiter, heartbeat + auto-reconnect + REST fallback).
- `data/` — SQLAlchemy/SQLite persistence, paginated historical candle downloader (2000-bar chunks), and closed-candle gatekeeper (prevents 4H repainting).
- `strategy/` — Vectorized indicators (`ATR(14)`, `EMA(50/200)`, `1D EMA`, `RSI`), Market Structure (`BOS`, `CHoCH`, `EQH/EQL`, liquidity sweeps), `DBR/RBR/RBD/DBD` zone detection, 0–100 quality scorer, filters, Mode A/B entries, and multi-pair scanner.
- `risk/` — Independent `RiskEngine` with strict veto authority: `risk_pct` or `fixed_lots` sizing, isolated-liquidation safety guard, daily/weekly/max drawdown circuit breakers, BTC/ETH correlation guard, spread checks, and global Kill Switch.
- `execution/` — `OrderManager` (idempotent `client_order_id`, mandatory exchange-side SL, TP1/TP2/runner management), `PaperBroker`, and startup `Reconciler`.
- `backtest/` — Zero-lookahead event-driven simulator (maker/taker fees, slippage, 8h funding, partial fills), Optuna walk-forward optimizer, Monte Carlo simulation, and interactive HTML reports.
- `api/` & `dashboard/` — FastAPI control/monitoring server + Streamlit UI with Plotly candlestick & zone charts.
- `notifications/` — Rotating JSON logs + Telegram alerts & commands (`/status`, `/positions`, `/pause`, `/resume`, `/kill`).

---

## Quick Start

### 1. Setup
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/Mac: source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
```

### 2. Run Tests
```bash
pytest -v
```

### 3. Run Backtest (2+ Years BTCUSD & ETHUSD)
```bash
python -m delta_autopilot.main backtest --years 2.2 --equity 10000 --report-name btc_eth_2yr_backtest.html
```
Pass `--wfo` to include Optuna walk-forward validation.

### 4. Run Paper Mode + Dashboard
Terminal 1 (Bot + FastAPI on `:8000`):
```bash
python -m delta_autopilot.main paper
```
Terminal 2 (Streamlit UI on `:8501`):
```bash
python -m delta_autopilot.main dashboard
```

### 5. Run with Docker (24/7)
```bash
docker compose up -d --build
```

### 6. Deploy 24/7 on Oracle Cloud (Always Free VM — Never Sleeps)
See [deploy/oracle/ORACLE_FREE_DEPLOY.md](deploy/oracle/ORACLE_FREE_DEPLOY.md) for the one-command setup on Oracle Cloud Always Free (`VM.Standard.A1.Flex` or `VM.Standard.E2.1.Micro`) with systemd auto-boot and Docker `restart: always`.

### 6. Live Mode (Double Safety Gate)
1. Set `exchange.environment: india_live` (or `global_live`) and `trading.live_trading_enabled: true` in `config/config.yaml`.
2. Set `DELTA_API_KEY`, `DELTA_API_SECRET`, and `LIVE_CONFIRMATION_PHRASE="I UNDERSTAND LIVE TRADING RISK"` in `.env`.
3. Run:
```bash
python -m delta_autopilot.main live
```

---

## Go-Live Safety Checklist
- [ ] Delta API key created with **Trade Only** (NO Withdrawals) and **IP Whitelist** enabled.
- [ ] System clock synchronized via NTP (`SignatureExpired` errors happen if clock drifts > 5 seconds).
- [ ] Backtest and Monte Carlo stress test reviewed; out-of-sample WFO validated.
- [ ] Verified in `india_testnet` and `paper` mode through full entry -> SL -> TP1 -> BE -> Kill Switch cycles.
- [ ] Checked `sizing_mode`, `target_leverage`, and `enforce_sl_before_liquidation: true` against actual account equity (note: with `\$10` capital and `5` BTC lots at `50x-100x`, SL must remain tighter than isolated liquidation distance; switch to `risk_pct` at `0.5%-1.0%` and `5x` leverage cap once scaling capital).
- [ ] Verified Telegram alerts and `/kill` command respond properly from your authorized `TELEGRAM_CHAT_ID`.
- [ ] Confirmed `GET /health` and Streamlit dashboard `:8501` display accurate live positions and Kill Switch works.
- [ ] Started with minimum position size, monitored first 3 closed 4H cycles, and confirmed exchange-side reduce-only Stop-Loss orders appear on Delta Exchange UI.
