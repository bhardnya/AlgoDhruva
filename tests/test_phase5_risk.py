"""Phase 5 tests: position sizing, SL-before-liquidation guard, drawdown & correlation vetoes."""

from __future__ import annotations

from delta_autopilot.config.schema import EntryExitConfig, RiskConfig
from delta_autopilot.exchange.base import PositionRecord, ProductSpec
from delta_autopilot.risk.engine import RiskEngine
from delta_autopilot.risk.sizing import compute_tp_split
from delta_autopilot.strategy.entry import TradeSignal


def _btc_spec() -> ProductSpec:
    return ProductSpec(
        product_id=27,
        symbol="BTCUSD",
        tick_size=0.5,
        contract_value=0.001,
        contract_unit_currency="BTC",
        quoting_asset="USD",
        settling_asset="USD",
        contract_type="perpetual_futures",
        state="live",
        default_leverage=200.0,
        raw={"maintenance_margin": "0.25"},
    )


def _signal(
    symbol: str = "BTCUSD",
    direction: str = "long",
    entry: float = 42000.0,
    sl: float = 41500.0,
    tp1: float = 42500.0,
    tp2: float = 43000.0,
    rr: float = 2.0,
) -> TradeSignal:
    return TradeSignal(
        signal_id="sig_test",
        symbol=symbol,
        direction=direction,
        entry_mode="limit_proximal",
        entry_price=entry,
        stop_loss=sl,
        tp1_price=tp1,
        tp2_price=tp2,
        risk_distance=abs(entry - sl),
        rr_ratio=rr,
        zone_id="z1",
        zone_pattern="DBR",
        zone_score=80.0,
        atr=300.0,
        created_ts=1_700_000_000,
        order_expiry_candles=6,
        metadata={},
    )


def test_risk_pct_floor_sizing_and_tp_splits() -> None:
    ecfg = EntryExitConfig()
    assert compute_tp_split(1, ecfg) == (0, 1, 0)
    assert compute_tp_split(2, ecfg) == (1, 0, 1)
    assert compute_tp_split(5, ecfg) == (2, 2, 1)

    rcfg = RiskConfig(
        sizing_mode="risk_pct",
        risk_per_trade_pct=1.0,
        max_risk_per_trade_pct=2.0,
        target_leverage=5.0,
        max_leverage=5.0,
        max_margin_per_asset_pct=100.0,
        max_total_margin_pct=100.0,
    )
    engine = RiskEngine(rcfg, ecfg, initial_equity=10_000.0)
    # 1% of $10,000 = $100; SL=500 * 0.001 = $0.50/contract -> 200 contracts
    # Wait: notional = 200 * 42000 * 0.001 = $8400 -> margin @ 5x = $1680 <= $10000.
    dec = engine.evaluate_signal(_signal(), _btc_spec(), now_ts=1_700_000_000)
    assert dec.approved is True
    assert dec.sizing is not None
    assert dec.sizing.size == 200


def test_10usd_5_btc_lots_high_leverage_and_liquidation_guard() -> None:
    ecfg = EntryExitConfig()
    rcfg = RiskConfig(
        sizing_mode="fixed_lots",
        fixed_lots_per_symbol={"BTCUSD": 5},
        target_leverage=50.0,
        max_leverage=100.0,
        max_risk_per_trade_pct=35.0,
        enforce_sl_before_liquidation=True,
    )
    engine = RiskEngine(rcfg, ecfg, initial_equity=10.0)

    # Tight SL ($450 -> $2.25 risk = 22.5% of $10; liq distance at 50x is ~1.75% = $735) -> APPROVED
    dec_ok = engine.evaluate_signal(
        _signal(entry=42000.0, sl=41550.0, tp1=42450.0, tp2=42900.0),
        _btc_spec(),
        now_ts=1_700_000_000,
    )
    assert dec_ok.approved is True
    assert dec_ok.sizing is not None
    assert dec_ok.sizing.size == 5
    assert (dec_ok.sizing.tp1_qty, dec_ok.sizing.tp2_qty, dec_ok.sizing.runner_qty) == (2, 2, 1)

    # Too-wide SL ($700 >= 85% of $735 safe liq distance) -> VETOED before liquidation!
    dec_liq = engine.evaluate_signal(
        _signal(entry=42000.0, sl=41300.0, tp1=42700.0, tp2=43400.0),
        _btc_spec(),
        now_ts=1_700_000_000,
    )
    assert dec_liq.approved is False
    assert dec_liq.veto_reason is not None
    assert "sl_beyond_safe_liquidation" in dec_liq.veto_reason


def test_daily_loss_correlation_spread_and_kill_switch_vetoes() -> None:
    ecfg = EntryExitConfig()
    rcfg = RiskConfig(
        sizing_mode="risk_pct",
        risk_per_trade_pct=1.0,
        max_risk_per_trade_pct=2.0,
        target_leverage=5.0,
        max_leverage=5.0,
        daily_loss_limit_pct=3.0,
        max_margin_per_asset_pct=100.0,
        max_total_margin_pct=100.0,
        correlation_groups=[["BTCUSD", "ETHUSD"]],
        max_correlated_positions=1,
        max_spread_pct=0.25,
    )
    engine = RiskEngine(rcfg, ecfg, initial_equity=10_000.0)
    btc = _btc_spec()

    # 1. Wide spread veto
    dec_spread = engine.evaluate_signal(_signal(), btc, now_ts=1_700_000_000, best_bid=41800.0, best_ask=42100.0)
    assert not dec_spread.approved
    assert "spread_too_wide" in (dec_spread.veto_reason or "")

    # 2. Correlation veto (ETHUSD long already open -> BTCUSD long vetoed)
    engine.state.open_positions = [
        PositionRecord(3136, "ETHUSD", size=10, entry_price=3000.0, mark_price=3010.0, unrealized_pnl=1.0, realized_pnl=0.0, margin=100.0, leverage=5.0)
    ]
    dec_corr = engine.evaluate_signal(_signal(symbol="BTCUSD", direction="long"), btc, now_ts=1_700_000_000)
    assert not dec_corr.approved
    assert "correlation_guard" in (dec_corr.veto_reason or "")
    engine.state.open_positions = []

    # 3. Daily loss limit veto & UTC day reset
    day1 = 1_700_006_400  # 2023-11-15 00:00:00 UTC approx
    engine.state.sync_period(day1)
    engine.state.equity = 9_650.0  # -3.5% loss > 3.0% limit
    dec_daily = engine.evaluate_signal(_signal(), btc, now_ts=day1 + 3600)
    assert not dec_daily.approved
    assert "daily_loss_limit" in (dec_daily.veto_reason or "")

    # Next UTC day -> daily loss resets!
    dec_next_day = engine.evaluate_signal(_signal(), btc, now_ts=day1 + 86400)
    assert dec_next_day.approved is True

    # 4. Kill switch veto
    engine.trigger_kill_switch("emergency")
    dec_kill = engine.evaluate_signal(_signal(), btc, now_ts=day1 + 86400)
    assert not dec_kill.approved
    assert "kill_switch_active" in (dec_kill.veto_reason or "")


def test_fixed_usd_1_dollar_per_trade_accuracy_mode() -> None:
    ecfg = EntryExitConfig()
    rcfg = RiskConfig(
        sizing_mode="fixed_usd",
        fixed_trade_usd=1.0,
        target_leverage=50.0,
        max_leverage=100.0,
        max_risk_per_trade_pct=20.0,
    )
    engine = RiskEngine(rcfg, ecfg, initial_equity=10.0)
    # 1 lot BTCUSD = 0.001 BTC * 42000 = $42 notional -> $0.84 margin @ 50x, SL $400 -> $0.40 risk <= $1
    dec = engine.evaluate_signal(
        _signal(entry=42000.0, sl=41600.0, tp1=42400.0, tp2=42800.0),
        _btc_spec(),
        now_ts=1_700_000_000,
    )
    assert dec.approved is True
    assert dec.sizing is not None
    assert dec.sizing.size == 1
    assert dec.sizing.required_margin_usd <= 1.0
    assert dec.sizing.risk_usd <= 1.0
