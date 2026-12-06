"""Position sizing, TP split allocation, and isolated-liquidation safety checks."""

from __future__ import annotations

import math
from dataclasses import dataclass

from delta_autopilot.config.schema import EntryExitConfig, RiskConfig
from delta_autopilot.exchange.base import ProductSpec


@dataclass(frozen=True)
class SizingResult:
    size: int
    leverage: float
    notional_usd: float
    required_margin_usd: float
    risk_usd: float
    risk_pct_of_equity: float
    est_liquidation_price: float
    tp1_qty: int
    tp2_qty: int
    runner_qty: int
    rejection_reason: str | None = None


def compute_tp_split(total_size: int, entry_cfg: EntryExitConfig) -> tuple[int, int, int]:
    """Allocate integer contracts across (TP1, TP2, Runner)."""
    if total_size <= 0:
        return 0, 0, 0
    if total_size == 1:
        return (0, 1, 0) if entry_cfg.small_size_1_target == "tp2" else (1, 0, 0)
    if total_size == 2:
        return (1, 0, 1) if entry_cfg.small_size_2_split == "tp1_and_runner" else (1, 1, 0)

    tp1 = max(1, math.floor(total_size * entry_cfg.tp1_close_pct))
    tp2 = max(1, math.floor(total_size * entry_cfg.tp2_close_pct))
    while tp1 + tp2 > total_size:
        if tp2 > 1:
            tp2 -= 1
        elif tp1 > 1:
            tp1 -= 1
        else:
            break
    runner = total_size - tp1 - tp2
    return tp1, tp2, runner


def estimate_isolated_liquidation_price(
    direction: str,
    entry_price: float,
    leverage: float,
    maintenance_margin_rate: float = 0.0025,
) -> float:
    """Estimate isolated-margin liquidation price."""
    imr = 1.0 / max(leverage, 1.0)
    liq_move_pct = max(0.0005, imr - maintenance_margin_rate)
    if direction == "long":
        return entry_price * (1.0 - liq_move_pct)
    return entry_price * (1.0 + liq_move_pct)


def compute_position_sizing(
    symbol: str,
    direction: str,
    entry_price: float,
    stop_loss: float,
    equity_usd: float,
    available_margin_usd: float,
    product: ProductSpec,
    risk_cfg: RiskConfig,
    entry_cfg: EntryExitConfig,
) -> SizingResult:
    """Compute integer contract size, required margin, and liquidation-safe risk metrics."""
    sl_distance = abs(entry_price - stop_loss)
    if sl_distance <= 0 or entry_price <= 0 or equity_usd <= 0:
        return SizingResult(0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0, "invalid_price_or_equity")

    leverage = min(risk_cfg.target_leverage, risk_cfg.max_leverage, product.default_leverage)
    leverage = max(1.0, leverage)
    basis = equity_usd if risk_cfg.equity_basis == "total_equity" else available_margin_usd

    if risk_cfg.sizing_mode == "fixed_lots":
        size = int(risk_cfg.fixed_lots_per_symbol.get(symbol, risk_cfg.fixed_lots_default))
    elif risk_cfg.sizing_mode == "fixed_usd":
        # Cap BOTH initial margin and SL risk at fixed_trade_usd (e.g. $1 per test trade).
        max_margin_usd = min(risk_cfg.fixed_trade_usd, available_margin_usd * 0.99)
        max_by_margin = math.floor((max_margin_usd * leverage) / max(entry_price * product.contract_value, 1e-12))
        max_by_risk = math.floor(risk_cfg.fixed_trade_usd / max(sl_distance * product.contract_value, 1e-12))
        size = min(max_by_margin, max_by_risk)
    else:
        risk_budget_usd = basis * (risk_cfg.risk_per_trade_pct / 100.0)
        raw_contracts = risk_budget_usd / (sl_distance * product.contract_value)
        size = math.floor(raw_contracts)
        # Never exceed available margin or per-asset margin cap in risk_pct mode; scale down safely.
        max_margin_usd = min(
            available_margin_usd * 0.99,
            equity_usd * (risk_cfg.max_margin_per_asset_pct / 100.0),
        )
        max_affordable = math.floor((max_margin_usd * leverage) / max(entry_price * product.contract_value, 1e-12))
        size = min(size, max_affordable)

    if size < product.min_size:
        return SizingResult(0, leverage, 0.0, 0.0, 0.0, 0.0, 0.0, 0, 0, 0, "computed_size_below_minimum")

    notional_usd = size * entry_price * product.contract_value
    required_margin_usd = notional_usd / leverage
    risk_usd = size * sl_distance * product.contract_value
    risk_pct = (risk_usd / equity_usd) * 100.0

    # Estimate maintenance margin rate from product spec (fallback 0.25% for BTC/ETH, 0.5% alt perps)
    mmr_raw = (product.raw or {}).get("maintenance_margin")
    mmr = float(mmr_raw) / 100.0 if mmr_raw is not None else 0.005
    est_liq = estimate_isolated_liquidation_price(direction, entry_price, leverage, mmr)

    if required_margin_usd > available_margin_usd:
        return SizingResult(
            size, leverage, notional_usd, required_margin_usd, risk_usd, risk_pct, est_liq,
            0, 0, 0, f"insufficient_margin:need={required_margin_usd:.2f}>avail={available_margin_usd:.2f}"
        )

    if risk_pct > risk_cfg.max_risk_per_trade_pct:
        return SizingResult(
            size, leverage, notional_usd, required_margin_usd, risk_usd, risk_pct, est_liq,
            0, 0, 0, f"risk_pct_exceeds_cap:{risk_pct:.2f}%>{risk_cfg.max_risk_per_trade_pct:.2f}%"
        )

    if risk_cfg.enforce_sl_before_liquidation and risk_cfg.margin_mode == "isolated":
        liq_dist = abs(entry_price - est_liq)
        max_safe_sl = liq_dist * (1.0 - risk_cfg.liquidation_safety_buffer_pct)
        if sl_distance >= max_safe_sl:
            return SizingResult(
                size, leverage, notional_usd, required_margin_usd, risk_usd, risk_pct, est_liq,
                0, 0, 0, f"sl_beyond_safe_liquidation:sl_dist={sl_distance:.2f}>=safe_liq={max_safe_sl:.2f}"
            )

    tp1_qty, tp2_qty, runner_qty = compute_tp_split(size, entry_cfg)
    return SizingResult(
        size=size,
        leverage=leverage,
        notional_usd=round(notional_usd, 4),
        required_margin_usd=round(required_margin_usd, 4),
        risk_usd=round(risk_usd, 4),
        risk_pct_of_equity=round(risk_pct, 4),
        est_liquidation_price=round(est_liq, 4),
        tp1_qty=tp1_qty,
        tp2_qty=tp2_qty,
        runner_qty=runner_qty,
        rejection_reason=None,
    )
