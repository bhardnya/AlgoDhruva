"""Account-level risk guards: daily/weekly/max drawdown, consecutive losses, correlation, spread."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from delta_autopilot.config.schema import RiskConfig
from delta_autopilot.exchange.base import PositionRecord


@dataclass
class AccountRiskState:
    """Mutable account risk tracking across UTC days and weeks."""

    equity: float
    available_margin: float
    day_start_equity: float = 0.0
    week_start_equity: float = 0.0
    peak_equity: float = 0.0
    current_utc_day: str = ""
    current_utc_week: str = ""
    consecutive_losses: int = 0
    paused_until_ts: int = 0
    manual_pause: bool = False
    kill_switch_active: bool = False
    kill_switch_reason: str | None = None
    halted_reason: str | None = None
    open_positions: list[PositionRecord] = field(default_factory=list)

    def sync_period(self, now_ts: int) -> None:
        dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
        day_str = dt.strftime("%Y-%m-%d")
        iso_year, iso_week, _ = dt.isocalendar()
        week_str = f"{iso_year}-W{iso_week:02d}"

        if self.peak_equity <= 0 or self.equity > self.peak_equity:
            self.peak_equity = self.equity
        if self.current_utc_day != day_str:
            self.current_utc_day = day_str
            self.day_start_equity = self.equity
            # Daily loss halt resets on new UTC day.
            if self.halted_reason and self.halted_reason.startswith("daily_loss_limit"):
                self.halted_reason = None
        if self.current_utc_week != week_str:
            self.current_utc_week = week_str
            self.week_start_equity = self.equity
            if self.halted_reason and self.halted_reason.startswith("weekly_drawdown"):
                self.halted_reason = None

    def record_trade_outcome(self, realized_pnl: float, now_ts: int, cfg: RiskConfig) -> None:
        if realized_pnl < 0:
            self.consecutive_losses += 1
            if self.consecutive_losses >= cfg.max_consecutive_losses:
                self.paused_until_ts = now_ts + cfg.consecutive_loss_pause_hours * 3600
        elif realized_pnl > 0:
            self.consecutive_losses = 0


def check_portfolio_guards(
    state: AccountRiskState,
    symbol: str,
    direction: str,
    required_margin_usd: float,
    cfg: RiskConfig,
    now_ts: int,
    best_bid: float | None = None,
    best_ask: float | None = None,
) -> str | None:
    """Return a veto reason string if any guard blocks trading, else None."""
    state.sync_period(now_ts)

    if state.kill_switch_active:
        return f"kill_switch_active:{state.kill_switch_reason or 'manual'}"
    if state.manual_pause:
        return "manual_pause_active"
    if state.paused_until_ts > now_ts:
        return f"consecutive_loss_pause_until:{state.paused_until_ts}"

    # Drawdown circuit breakers
    if state.peak_equity > 0:
        max_dd_pct = ((state.peak_equity - state.equity) / state.peak_equity) * 100.0
        if max_dd_pct >= cfg.max_drawdown_circuit_breaker_pct:
            state.halted_reason = f"max_drawdown_circuit_breaker:{max_dd_pct:.2f}%"
            return state.halted_reason

    if state.week_start_equity > 0:
        week_dd_pct = ((state.week_start_equity - state.equity) / state.week_start_equity) * 100.0
        if week_dd_pct >= cfg.weekly_drawdown_limit_pct:
            state.halted_reason = f"weekly_drawdown_limit:{week_dd_pct:.2f}%"
            return state.halted_reason

    if state.day_start_equity > 0:
        day_loss_pct = ((state.day_start_equity - state.equity) / state.day_start_equity) * 100.0
        if day_loss_pct >= cfg.daily_loss_limit_pct:
            state.halted_reason = f"daily_loss_limit:{day_loss_pct:.2f}%"
            return state.halted_reason

    # Existing open positions checks
    if any(p.product_symbol == symbol and p.size != 0 for p in state.open_positions):
        return f"existing_open_position:{symbol}"

    active_positions = [p for p in state.open_positions if p.size != 0]
    if len(active_positions) >= cfg.max_concurrent_positions:
        return f"max_concurrent_positions:{len(active_positions)}>={cfg.max_concurrent_positions}"

    # Correlation guard (same direction across correlated symbols like BTCUSD + ETHUSD)
    for group in cfg.correlation_groups:
        if symbol in group:
            same_dir_count = 0
            for pos in active_positions:
                if pos.product_symbol in group:
                    pos_dir = "long" if pos.size > 0 else "short"
                    if pos_dir == direction:
                        same_dir_count += 1
            if same_dir_count >= cfg.max_correlated_positions:
                return f"correlation_guard:{group}:{direction}"

    # Margin exposure caps
    if state.equity > 0:
        asset_margin_pct = (required_margin_usd / state.equity) * 100.0
        if asset_margin_pct > cfg.max_margin_per_asset_pct:
            return f"asset_margin_cap:{asset_margin_pct:.1f}%>{cfg.max_margin_per_asset_pct:.1f}%"

        total_used_margin = sum(abs(p.margin) for p in active_positions) + required_margin_usd
        total_margin_pct = (total_used_margin / state.equity) * 100.0
        if total_margin_pct > cfg.max_total_margin_pct:
            return f"total_margin_cap:{total_margin_pct:.1f}%>{cfg.max_total_margin_pct:.1f}%"

    # Spread check
    if best_bid and best_ask and best_bid > 0 and best_ask > best_bid:
        mid = (best_bid + best_ask) / 2.0
        spread_pct = ((best_ask - best_bid) / mid) * 100.0
        if spread_pct > cfg.max_spread_pct:
            return f"spread_too_wide:{spread_pct:.3f}%>{cfg.max_spread_pct:.3f}%"

    return None
