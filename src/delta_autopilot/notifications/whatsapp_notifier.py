"""WhatsApp trade setup & retest confirmation notifier (Meta Cloud API / Twilio / CallMeBot)."""

from __future__ import annotations

import logging
from urllib.parse import quote_plus

import httpx

logger = logging.getLogger("delta_autopilot.notifications.whatsapp")


class WhatsAppNotifier:
    """Sends real-time WhatsApp alerts for 4H S&D trade setups and confirmed zone retests."""

    def __init__(
        self,
        provider: str = "meta",
        to_number: str = "",
        # Meta WhatsApp Cloud API
        meta_phone_number_id: str = "",
        meta_access_token: str = "",
        # Twilio WhatsApp API
        twilio_account_sid: str = "",
        twilio_auth_token: str = "",
        twilio_from_number: str = "",
        # CallMeBot (simple personal testing)
        callmebot_apikey: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.provider = provider.lower().strip()
        self.to_number = to_number.strip()
        self.meta_phone_number_id = meta_phone_number_id.strip()
        self.meta_access_token = meta_access_token.strip()
        self.twilio_account_sid = twilio_account_sid.strip()
        self.twilio_auth_token = twilio_auth_token.strip()
        self.twilio_from_number = twilio_from_number.strip()
        self.callmebot_apikey = callmebot_apikey.strip()
        self._transport = transport
        self._sent_setup_ids: set[str] = set()
        self._sent_retest_ids: set[str] = set()

    @property
    def enabled(self) -> bool:
        if not self.to_number:
            return False
        if self.provider == "meta":
            return bool(self.meta_phone_number_id and self.meta_access_token)
        if self.provider == "twilio":
            return bool(self.twilio_account_sid and self.twilio_auth_token and self.twilio_from_number)
        if self.provider == "callmebot":
            return bool(self.callmebot_apikey)
        return False

    async def send_text(self, message: str) -> bool:
        """Send a WhatsApp message via the configured provider."""
        if not self.enabled:
            return False

        async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as client:
            try:
                if self.provider == "meta":
                    url = f"https://graph.facebook.com/v20.0/{self.meta_phone_number_id}/messages"
                    resp = await client.post(
                        url,
                        headers={
                            "Authorization": f"Bearer {self.meta_access_token}",
                            "Content-Type": "application/json",
                        },
                        json={
                            "messaging_product": "whatsapp",
                            "to": self.to_number.lstrip("+"),
                            "type": "text",
                            "text": {"body": message},
                        },
                    )
                    resp.raise_for_status()
                    return True

                if self.provider == "twilio":
                    url = f"https://api.twilio.com/2010-04-01/Accounts/{self.twilio_account_sid}/Messages.json"
                    to_fmt = self.to_number if self.to_number.startswith("whatsapp:") else f"whatsapp:{self.to_number}"
                    from_fmt = self.twilio_from_number if self.twilio_from_number.startswith("whatsapp:") else f"whatsapp:{self.twilio_from_number}"
                    resp = await client.post(
                        url,
                        auth=(self.twilio_account_sid, self.twilio_auth_token),
                        data={"From": from_fmt, "To": to_fmt, "Body": message},
                    )
                    resp.raise_for_status()
                    return True

                if self.provider == "callmebot":
                    phone = self.to_number.lstrip("+")
                    url = (
                        f"https://api.callmebot.com/whatsapp.php?"
                        f"phone={quote_plus(phone)}&text={quote_plus(message)}&apikey={quote_plus(self.callmebot_apikey)}"
                    )
                    resp = await client.get(url)
                    resp.raise_for_status()
                    return True

            except Exception as exc:
                logger.warning("WhatsApp alert failed (%s): %s", self.provider, exc)
                return False
        return False

    async def notify_trade_setup(
        self,
        zone_id: str,
        symbol: str,
        direction: str,
        pattern: str,
        score: float,
        proximal: float,
        distal: float,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        rr_ratio: float,
        lots: int,
        leverage: float,
    ) -> bool:
        """Alert once when a fresh 4H Supply/Demand trade setup is detected."""
        if zone_id in self._sent_setup_ids:
            return False
        msg = (
            f"📊 *4H S&D TRADE SETUP DETECTED*\n"
            f"Pair: *{symbol}* | Direction: *{direction.upper()}*\n"
            f"Zone: *{pattern}* (Score: {score:.1f}/100)\n"
            f"Zone Range: {distal} – {proximal}\n"
            f"⏳ Waiting for *Retest & Confirmation*\n"
            f"Planned Entry: *{entry}*\n"
            f"Stop Loss (SL): *{sl}*\n"
            f"TP1 (1:1 BE): {tp1}\n"
            f"Target (1:{rr_ratio:.1f} RR): *{tp2}*\n"
            f"Size: {lots} lots @ {leverage:.0f}x"
        )
        ok = await self.send_text(msg)
        if ok:
            self._sent_setup_ids.add(zone_id)
        return ok

    async def notify_retest_confirmed(
        self,
        trade_key: str,
        symbol: str,
        direction: str,
        pattern: str,
        confirm_reason: str,
        entry: float,
        sl: float,
        tp1: float,
        tp2: float,
        rr_ratio: float,
        lots: int,
        leverage: float,
        risk_usd: float,
    ) -> bool:
        """Alert once price retests the S&D zone and confirms entry (with exact SL & 1:2 target)."""
        if trade_key in self._sent_retest_ids:
            return False
        msg = (
            f"✅ *RETEST CONFIRMED — ENTRY TRIGGERED*\n"
            f"Pair: *{symbol}* | *{direction.upper()}* ({pattern})\n"
            f"Confirmation: `{confirm_reason}`\n"
            f"🎯 Entry: *{entry}*\n"
            f"🛑 Stop Loss: *{sl}*\n"
            f"💰 TP1 (1R -> Move SL to BE): {tp1}\n"
            f"🏆 Final Target (1:{rr_ratio:.1f} RR): *{tp2}*\n"
            f"📦 Position: {lots} lots @ {leverage:.0f}x (Risk: ${risk_usd:.2f})"
        )
        ok = await self.send_text(msg)
        if ok:
            self._sent_retest_ids.add(trade_key)
        return ok
