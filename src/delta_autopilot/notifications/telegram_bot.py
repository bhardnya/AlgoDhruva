"""Telegram notifications and authorized control commands (/status, /positions, /pause, /resume, /kill)."""

from __future__ import annotations

import logging
from typing import Any

from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

from delta_autopilot.api.state import BotRuntimeState

logger = logging.getLogger("delta_autopilot.notifications.telegram")


class TelegramNotifier:
    """Async Telegram alerts & command handler restricted to an authorized chat ID."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        state: BotRuntimeState | None = None,
    ) -> None:
        self.bot_token = bot_token
        self.chat_id = str(chat_id).strip()
        self.state = state
        self._app: Application | None = None

    @property
    def enabled(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def _is_authorized(self, update: Update) -> bool:
        if not update.effective_chat:
            return False
        return str(update.effective_chat.id) == self.chat_id

    def build_application(self) -> Application:
        app = Application.builder().token(self.bot_token).build()
        app.add_handler(CommandHandler("status", self._cmd_status))
        app.add_handler(CommandHandler("positions", self._cmd_positions))
        app.add_handler(CommandHandler("pause", self._cmd_pause))
        app.add_handler(CommandHandler("resume", self._cmd_resume))
        app.add_handler(CommandHandler("kill", self._cmd_kill))
        self._app = app
        return app

    async def send_alert(self, text: str) -> bool:
        if not self.enabled:
            return False
        if self._app is None:
            self.build_application()
        assert self._app is not None
        try:
            await self._app.bot.send_message(chat_id=self.chat_id, text=text)
            return True
        except Exception as exc:
            logger.warning("Failed to send Telegram alert: %s", exc)
            return False

    async def notify_trade_opened(self, symbol: str, direction: str, size: int, entry: float, sl: float, tp2: float, score: float) -> None:
        await self.send_alert(
            f"[TRADE OPENED] {symbol} {direction.upper()} x{size}\n"
            f"Entry: {entry} | SL: {sl} | TP2: {tp2} | Zone Score: {score}"
        )

    async def notify_trade_closed(self, symbol: str, pnl: float, reason: str) -> None:
        await self.send_alert(f"[TRADE CLOSED] {symbol} | PnL: ${pnl:+.2f} | Reason: {reason}")

    async def notify_zone_alert(self, symbol: str, pattern: str, proximal: float, distal: float, score: float) -> None:
        await self.send_alert(
            f"[NEW 4H ZONE] {symbol} {pattern} | Score: {score}\nProximal: {proximal} | Distal: {distal}"
        )

    async def notify_error(self, message: str) -> None:
        await self.send_alert(f"[ALERT ERROR] {message}")

    async def notify_daily_summary(self, equity: float, daily_pnl: float, open_count: int) -> None:
        await self.send_alert(
            f"[DAILY SUMMARY]\nEquity: ${equity:,.2f}\nDaily PnL: ${daily_pnl:+.2f}\nOpen Positions: {open_count}"
        )

    async def _cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not self.state or not update.message:
            return
        rs = self.state.risk_engine.state
        await update.message.reply_text(
            f"Mode: {self.state.cfg.trading.mode.upper()}\n"
            f"Equity: ${rs.equity:,.2f} (Avail: ${rs.available_margin:,.2f})\n"
            f"Paused: {rs.manual_pause} | Kill Switch: {rs.kill_switch_active}"
        )

    async def _cmd_positions(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not self.state or not update.message:
            return
        pos = [p for p in self.state.risk_engine.state.open_positions if p.size != 0]
        if not pos:
            await update.message.reply_text("No open positions.")
            return
        lines = [
            f"{p.product_symbol}: size={p.size} entry={p.entry_price} uPnL=${p.unrealized_pnl:+.2f}"
            for p in pos
        ]
        await update.message.reply_text("\n".join(lines))

    async def _cmd_pause(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not self.state or not update.message:
            return
        self.state.risk_engine.pause()
        await update.message.reply_text("Autopilot PAUSED.")

    async def _cmd_resume(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not self.state or not update.message:
            return
        self.state.risk_engine.resume()
        await update.message.reply_text("Autopilot RESUMED.")

    async def _cmd_kill(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not self.state or not update.message:
            return
        res: dict[str, Any] = {"cancelled_orders": 0, "flattened_positions": 0}
        if self.state.order_manager is not None:
            res = await self.state.order_manager.execute_kill_switch(reason="telegram_kill")
        else:
            self.state.risk_engine.trigger_kill_switch("telegram_kill")
        await update.message.reply_text(f"KILL SWITCH EXECUTED: {res}")
