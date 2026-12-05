"""Simulated order/position lifecycle for backtesting with realistic fees, slippage, and funding."""

from __future__ import annotations

from dataclasses import dataclass, field

from delta_autopilot.config.schema import BacktestConfig, EntryExitConfig
from delta_autopilot.exchange.base import PositionRecord, ProductSpec
from delta_autopilot.risk.sizing import SizingResult
from delta_autopilot.strategy.entry import TradeSignal


@dataclass
class PendingSimOrder:
    signal: TradeSignal
    sizing: SizingResult
    product: ProductSpec
    placed_bar_idx: int
    expires_bar_idx: int
    zone_proximal: float
    zone_distal: float


@dataclass
class SimPosition:
    trade_id: str
    symbol: str
    direction: str
    product: ProductSpec
    entry_price: float
    initial_size: int
    remaining_size: int
    leverage: float
    margin_used: float
    sl_price: float
    initial_sl_price: float
    tp1_price: float
    tp2_price: float
    tp1_qty: int
    tp2_qty: int
    runner_qty: int
    tp1_hit: bool = False
    tp2_hit: bool = False
    realized_pnl: float = 0.0
    fees_paid: float = 0.0
    funding_paid: float = 0.0
    zone_id: str = ""
    zone_pattern: str = ""
    zone_score: float = 0.0
    zone_proximal: float = 0.0
    zone_distal: float = 0.0
    opened_ts: int = 0
    opened_bar_idx: int = 0
    highest_since_entry: float = 0.0
    lowest_since_entry: float = 0.0
    exit_reasons: list[str] = field(default_factory=list)


@dataclass
class ClosedSimTrade:
    trade_id: str
    symbol: str
    direction: str
    zone_id: str
    zone_pattern: str
    zone_score: float
    zone_proximal: float
    zone_distal: float
    entry_price: float
    exit_price: float
    initial_sl_price: float
    tp1_price: float
    tp2_price: float
    size: int
    leverage: float
    gross_pnl: float
    fees_paid: float
    funding_paid: float
    net_pnl: float
    r_multiple: float
    opened_ts: int
    closed_ts: int
    exit_reason: str


def apply_slippage(price: float, side: str, slippage_bps: float) -> float:
    slip = price * (slippage_bps / 10_000.0)
    return price + slip if side == "buy" else max(1e-9, price - slip)


def calc_pnl(direction: str, entry: float, exit_px: float, qty: int, contract_value: float) -> float:
    diff = (exit_px - entry) if direction == "long" else (entry - exit_px)
    return diff * qty * contract_value


def calc_fee(price: float, qty: int, contract_value: float, fee_rate: float) -> float:
    return abs(price * qty * contract_value) * fee_rate


def process_bar_for_position(
    pos: SimPosition,
    bar_high: float,
    bar_low: float,
    bar_close: float,
    bar_ts: int,
    atr_val: float,
    runner_ema: float | None,
    bt_cfg: BacktestConfig,
    entry_cfg: EntryExitConfig,
) -> ClosedSimTrade | None:
    """Update a single open position on a closed bar (conservative SL-first ordering)."""
    cv = pos.product.contract_value
    pos.highest_since_entry = max(pos.highest_since_entry, bar_high)
    pos.lowest_since_entry = min(pos.lowest_since_entry, bar_low)

    # Apply 8h funding cost if bar timestamp aligns with 00:00 / 08:00 / 16:00 UTC.
    if (bar_ts % 28_800) == 0 and pos.remaining_size > 0:
        notional = bar_close * pos.remaining_size * cv
        # Positive funding: longs pay shorts.
        f_cost = notional * bt_cfg.funding_rate_8h * (1.0 if pos.direction == "long" else -1.0)
        pos.funding_paid += f_cost
        pos.realized_pnl -= f_cost

    # 1. Conservative check: Stop-Loss evaluated before TP within the same bar.
    sl_hit = (bar_low <= pos.sl_price) if pos.direction == "long" else (bar_high >= pos.sl_price)
    if sl_hit and pos.remaining_size > 0:
        close_side = "sell" if pos.direction == "long" else "buy"
        fill_px = apply_slippage(pos.sl_price, close_side, bt_cfg.slippage_bps)
        pnl = calc_pnl(pos.direction, pos.entry_price, fill_px, pos.remaining_size, cv)
        fee = calc_fee(fill_px, pos.remaining_size, cv, bt_cfg.taker_fee_rate)
        pos.realized_pnl += pnl - fee
        pos.fees_paid += fee
        pos.exit_reasons.append("SL" if not pos.tp1_hit else "BE/TrailSL")
        pos.remaining_size = 0
        return _finalize_trade(pos, fill_px, bar_ts)

    # 2. TP1 check
    if not pos.tp1_hit and pos.tp1_qty > 0 and pos.remaining_size > 0:
        tp1_hit = (bar_high >= pos.tp1_price) if pos.direction == "long" else (bar_low <= pos.tp1_price)
        if tp1_hit:
            qty = min(pos.tp1_qty, pos.remaining_size)
            pnl = calc_pnl(pos.direction, pos.entry_price, pos.tp1_price, qty, cv)
            fee = calc_fee(pos.tp1_price, qty, cv, bt_cfg.maker_fee_rate)
            pos.realized_pnl += pnl - fee
            pos.fees_paid += fee
            pos.remaining_size -= qty
            pos.tp1_hit = True
            pos.exit_reasons.append("TP1")

            if entry_cfg.move_sl_to_be_at_tp1 and pos.remaining_size > 0:
                be_offset = pos.entry_price * bt_cfg.taker_fee_rate * entry_cfg.be_fee_buffer_mult
                if pos.direction == "long":
                    pos.sl_price = max(pos.sl_price, pos.entry_price + be_offset)
                else:
                    pos.sl_price = min(pos.sl_price, pos.entry_price - be_offset)

            if pos.remaining_size == 0:
                return _finalize_trade(pos, pos.tp1_price, bar_ts)

    # 3. TP2 check
    if not pos.tp2_hit and pos.tp2_qty > 0 and pos.remaining_size > 0:
        tp2_hit = (bar_high >= pos.tp2_price) if pos.direction == "long" else (bar_low <= pos.tp2_price)
        if tp2_hit:
            qty = min(pos.tp2_qty, pos.remaining_size)
            pnl = calc_pnl(pos.direction, pos.entry_price, pos.tp2_price, qty, cv)
            fee = calc_fee(pos.tp2_price, qty, cv, bt_cfg.maker_fee_rate)
            pos.realized_pnl += pnl - fee
            pos.fees_paid += fee
            pos.remaining_size -= qty
            pos.tp2_hit = True
            pos.exit_reasons.append("TP2")

            if pos.remaining_size == 0:
                return _finalize_trade(pos, pos.tp2_price, bar_ts)

    # 4. Runner trailing stop update (after TP1 or TP2)
    if pos.tp1_hit and pos.remaining_size > 0 and atr_val > 0:
        if entry_cfg.runner_trail_mode == "chandelier":
            dist = entry_cfg.runner_chandelier_atr_mult * atr_val
            if pos.direction == "long":
                new_sl = pos.highest_since_entry - dist
                if new_sl > pos.sl_price and new_sl < bar_close:
                    pos.sl_price = new_sl
            else:
                new_sl = pos.lowest_since_entry + dist
                if new_sl < pos.sl_price and new_sl > bar_close:
                    pos.sl_price = new_sl
        elif entry_cfg.runner_trail_mode == "ema" and runner_ema is not None:
            if pos.direction == "long" and runner_ema > pos.sl_price and runner_ema < bar_close:
                pos.sl_price = runner_ema
            elif pos.direction == "short" and runner_ema < pos.sl_price and runner_ema > bar_close:
                pos.sl_price = runner_ema

    return None


def _finalize_trade(pos: SimPosition, final_exit_px: float, closed_ts: int) -> ClosedSimTrade:
    cv = pos.product.contract_value
    risk_usd = max(abs(pos.entry_price - pos.initial_sl_price) * pos.initial_size * cv, 1e-9)
    net_pnl = pos.realized_pnl
    gross_pnl = net_pnl + pos.fees_paid + pos.funding_paid
    r_mult = net_pnl / risk_usd
    return ClosedSimTrade(
        trade_id=pos.trade_id,
        symbol=pos.symbol,
        direction=pos.direction,
        zone_id=pos.zone_id,
        zone_pattern=pos.zone_pattern,
        zone_score=pos.zone_score,
        zone_proximal=pos.zone_proximal,
        zone_distal=pos.zone_distal,
        entry_price=pos.entry_price,
        exit_price=final_exit_px,
        initial_sl_price=pos.initial_sl_price,
        tp1_price=pos.tp1_price,
        tp2_price=pos.tp2_price,
        size=pos.initial_size,
        leverage=pos.leverage,
        gross_pnl=round(gross_pnl, 4),
        fees_paid=round(pos.fees_paid, 4),
        funding_paid=round(pos.funding_paid, 4),
        net_pnl=round(net_pnl, 4),
        r_multiple=round(r_mult, 3),
        opened_ts=pos.opened_ts,
        closed_ts=closed_ts,
        exit_reason="+".join(pos.exit_reasons) or "closed",
    )


def to_position_record(pos: SimPosition, mark_price: float) -> PositionRecord:
    unrealized = calc_pnl(pos.direction, pos.entry_price, mark_price, pos.remaining_size, pos.product.contract_value)
    signed_size = pos.remaining_size if pos.direction == "long" else -pos.remaining_size
    return PositionRecord(
        product_id=pos.product.product_id,
        product_symbol=pos.symbol,
        size=signed_size,
        entry_price=pos.entry_price,
        mark_price=mark_price,
        unrealized_pnl=unrealized,
        realized_pnl=pos.realized_pnl,
        margin=pos.margin_used,
        leverage=pos.leverage,
    )
