"""Independent RiskEngine with strict veto authority over every signal and order."""

from __future__ import annotations

import logging
from dataclasses import dataclass

from delta_autopilot.config.schema import EntryExitConfig, RiskConfig
from delta_autopilot.exchange.base import ProductSpec
from delta_autopilot.risk.guards import AccountRiskState, check_portfolio_guards
from delta_autopilot.risk.sizing import SizingResult, compute_position_sizing
from delta_autopilot.strategy.entry import TradeSignal

logger = logging.getLogger("delta_autopilot.risk")


@dataclass(frozen=True)
class RiskDecision:
    approved: bool
    veto_reason: str | None
    sizing: SizingResult | None


class RiskEngine:
    """Gatekeeper module: Strategy produces TradeSignals; RiskEngine approves or vetoes."""

    def __init__(self, risk_cfg: RiskConfig, entry_cfg: EntryExitConfig, initial_equity: float) -> None:
        self.risk_cfg = risk_cfg
        self.entry_cfg = entry_cfg
        self.state = AccountRiskState(
            equity=initial_equity,
            available_margin=initial_equity,
            day_start_equity=initial_equity,
            week_start_equity=initial_equity,
            peak_equity=initial_equity,
        )

    def update_config(self, risk_cfg: RiskConfig, entry_cfg: EntryExitConfig | None = None) -> None:
        self.risk_cfg = risk_cfg
        if entry_cfg is not None:
            self.entry_cfg = entry_cfg

    def trigger_kill_switch(self, reason: str = "manual_kill_switch") -> None:
        self.state.kill_switch_active = True
        self.state.kill_switch_reason = reason
        logger.critical("GLOBAL KILL SWITCH ACTIVATED: %s", reason)

    def reset_kill_switch(self) -> None:
        self.state.kill_switch_active = False
        self.state.kill_switch_reason = None
        logger.warning("Global kill switch cleared")

    def pause(self) -> None:
        self.state.manual_pause = True

    def resume(self) -> None:
        self.state.manual_pause = False

    def evaluate_signal(
        self,
        signal: TradeSignal,
        product: ProductSpec,
        now_ts: int,
        best_bid: float | None = None,
        best_ask: float | None = None,
    ) -> RiskDecision:
        """Validate sizing, liquidation safety, and all account risk guards."""
        if signal.rr_ratio < self.entry_cfg.min_rr:
            return RiskDecision(False, f"rr_below_minimum:{signal.rr_ratio:.2f}<{self.entry_cfg.min_rr:.2f}", None)

        sizing = compute_position_sizing(
            symbol=signal.symbol,
            direction=signal.direction,
            entry_price=signal.entry_price,
            stop_loss=signal.stop_loss,
            equity_usd=self.state.equity,
            available_margin_usd=self.state.available_margin,
            product=product,
            risk_cfg=self.risk_cfg,
            entry_cfg=self.entry_cfg,
        )
        if sizing.rejection_reason is not None:
            return RiskDecision(False, sizing.rejection_reason, sizing)

        veto = check_portfolio_guards(
            state=self.state,
            symbol=signal.symbol,
            direction=signal.direction,
            required_margin_usd=sizing.required_margin_usd,
            cfg=self.risk_cfg,
            now_ts=now_ts,
            best_bid=best_bid,
            best_ask=best_ask,
        )
        if veto is not None:
            return RiskDecision(False, veto, sizing)

        return RiskDecision(True, None, sizing)
