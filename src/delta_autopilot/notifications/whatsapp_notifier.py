"""WhatsApp multi-member alert notifier (WAHA phone-only bridge / Meta Cloud API / Twilio)."""

from __future__ import annotations

import logging
from typing import Iterable

import httpx

logger = logging.getLogger("delta_autopilot.notifications.whatsapp")


def parse_phone_numbers(raw: str | Iterable[str] | None) -> list[str]:
    """Normalize comma/newline-separated phone numbers into a deduplicated list."""
    if raw is None:
        return []
    items = raw.replace("\n", ",").split(",") if isinstance(raw, str) else list(raw)
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        num = str(item).strip()
        digits = "".join(ch for ch in num if ch.isdigit())
        if len(digits) < 7:
            continue
        if num not in seen:
            seen.add(num)
            cleaned.append(num)
    return cleaned


class WhatsAppNotifier:
    """Broadcasts setup & confirmed-retest alerts to 1-5 configured member numbers."""

    def __init__(
        self,
        provider: str = "waha",
        to_number: str = "",
        to_numbers: Iterable[str] | None = None,
        # Self-hosted WAHA WhatsApp Web bridge (just phone numbers once sender QR is scanned)
        waha_base_url: str = "",
        waha_api_key: str = "",
        waha_session: str = "default",
        # Meta WhatsApp Cloud API
        meta_phone_number_id: str = "",
        meta_access_token: str = "",
        # Twilio WhatsApp API
        twilio_account_sid: str = "",
        twilio_auth_token: str = "",
        twilio_from_number: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.provider = provider.lower().strip()
        combined = parse_phone_numbers(to_numbers) if to_numbers is not None else []
        for single in parse_phone_numbers(to_number):
            if single not in combined:
                combined.append(single)
        self.to_numbers: list[str] = combined
        self.waha_base_url = waha_base_url.strip().rstrip("/")
        self.waha_api_key = waha_api_key.strip()
        self.waha_session = waha_session.strip() or "default"
        self.meta_phone_number_id = meta_phone_number_id.strip()
        self.meta_access_token = meta_access_token.strip()
        self.twilio_account_sid = twilio_account_sid.strip()
        self.twilio_auth_token = twilio_auth_token.strip()
        self.twilio_from_number = twilio_from_number.strip()
        self._transport = transport
        self._sent_setup_ids: set[str] = set()
        self._sent_retest_ids: set[str] = set()

    @property
    def enabled(self) -> bool:
        if not self.to_numbers:
            return False
        if self.provider == "waha":
            return bool(self.waha_base_url)
        if self.provider == "meta":
            return bool(self.meta_phone_number_id and self.meta_access_token)
        if self.provider == "twilio":
            return bool(self.twilio_account_sid and self.twilio_auth_token and self.twilio_from_number)
        return False

    async def _send_one(self, client: httpx.AsyncClient, recipient: str, message: str) -> bool:
        try:
            if self.provider == "waha":
                digits = "".join(ch for ch in recipient if ch.isdigit())
                headers = {"Content-Type": "application/json"}
                if self.waha_api_key:
                    headers["X-Api-Key"] = self.waha_api_key
                resp = await client.post(
                    f"{self.waha_base_url}/api/sendText",
                    headers=headers,
                    json={
                        "chatId": f"{digits}@c.us",
                        "text": message,
                        "session": self.waha_session,
                    },
                )
                resp.raise_for_status()
                return True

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
                        "to": recipient.lstrip("+"),
                        "type": "text",
                        "text": {"body": message},
                    },
                )
                resp.raise_for_status()
                return True

            if self.provider == "twilio":
                url = f"https://api.twilio.com/2010-04-01/Accounts/{self.twilio_account_sid}/Messages.json"
                to_fmt = recipient if recipient.startswith("whatsapp:") else f"whatsapp:{recipient}"
                from_fmt = self.twilio_from_number if self.twilio_from_number.startswith("whatsapp:") else f"whatsapp:{self.twilio_from_number}"
                resp = await client.post(
                    url,
                    auth=(self.twilio_account_sid, self.twilio_auth_token),
                    data={"From": from_fmt, "To": to_fmt, "Body": message},
                )
                resp.raise_for_status()
                return True
        except Exception as exc:
            logger.warning("WhatsApp alert failed (%s -> %s): %s", self.provider, recipient, exc)
            return False
        return False

    async def send_text_detailed(self, message: str) -> dict[str, bool]:
        """Broadcast `message` to all configured member numbers and return per-number status."""
        if not self.enabled:
            return {}
        results: dict[str, bool] = {}
        async with httpx.AsyncClient(timeout=15.0, transport=self._transport) as client:
            for num in self.to_numbers:
                results[num] = await self._send_one(client, num, message)
        return results

    async def send_text(self, message: str) -> bool:
        """Broadcast `message` to all configured members; return True if at least one succeeded."""
        results = await self.send_text_detailed(message)
        return any(results.values())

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
        """Alert all configured members once when a fresh 4H S&D trade setup is ready."""
        if zone_id in self._sent_setup_ids:
            return False
        msg = (
            f"📊 *4H S&D TRADE SETUP READY*\n"
            f"Pair: *{symbol}* | Direction: *{direction.upper()}*\n"
            f"Zone: *{pattern}* (Score: {score:.1f}/100)\n"
            f"Zone Range: {distal} – {proximal}\n"
            f"Entry: *{entry}*\n"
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
        """Alert all configured members once price retests the S&D zone and confirms entry."""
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
