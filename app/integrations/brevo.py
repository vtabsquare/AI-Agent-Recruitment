"""Brevo Transactional Email API sender + a routed provider (Gmail inbound, Brevo outbound).

Safety rules are enforced BEFORE this adapter is ever called (communication.py dispatcher):
simulation never reaches Brevo, test mode only allowlisted recipients, kill switch respected.
"""
from __future__ import annotations

import hashlib
import base64
import uuid

import httpx

from app.config import Settings
from app.domain.schemas import InboundEmail, OutgoingEmail, SendResult
from app.integrations.mail_base import MailAuthError, MailPermanentError, MailProvider, MailTransientError
from app.logging_setup import get_logger

log = get_logger("brevo")


class BrevoMailSender:
    """POST https://api.brevo.com/v3/smtp/email with the `api-key` header."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        if not settings.brevo_api_key:
            raise ValueError("BREVO_API_KEY is not configured")
        self.settings = settings
        self.url = settings.brevo_api_url
        self.client = client or httpx.Client(timeout=30)

    @staticmethod
    def _idempotency_uuid(outbox_id: str) -> str:
        """Deterministic UUIDv4 derived from outbox_id (required by Brevo idempotencyKey)."""
        raw = bytearray(hashlib.sha256(outbox_id.encode("utf-8")).digest()[:16])
        raw[6] = (raw[6] & 0x0F) | 0x40
        raw[8] = (raw[8] & 0x3F) | 0x80
        return str(uuid.UUID(bytes=bytes(raw)))

    def build_payload(self, msg: OutgoingEmail) -> dict:
        st = self.settings
        headers = {
            "X-VTAB-Outbox-Id": msg.outbox_id,
            "idempotencyKey": self._idempotency_uuid(msg.outbox_id),
            "Auto-Submitted": "auto-generated",
        }
        if msg.in_reply_to:
            headers["In-Reply-To"] = msg.in_reply_to
        if msg.references:
            headers["References"] = msg.references
        payload = {
            "sender": {"email": st.brevo_sender_email or st.mailbox,
                       "name": st.brevo_sender_name or f"{st.company_name} Recruitment"},
            "to": [{"email": msg.to_addr}],
            "replyTo": {"email": st.mailbox},  # replies return to the monitored Gmail inbox
            "subject": msg.subject,
            "textContent": msg.body_text,
            "headers": headers,
        }
        if msg.body_html:
            payload["htmlContent"] = msg.body_html
        if msg.attachments:
            payload["attachment"] = [
                {"content": base64.b64encode(att.data).decode("ascii"), "name": att.filename}
                for att in msg.attachments
            ]
        return payload

    def send(self, msg: OutgoingEmail) -> SendResult:
        try:
            r = self.client.post(self.url, json=self.build_payload(msg),
                                 headers={"api-key": self.settings.brevo_api_key, "accept": "application/json",
                                          "content-type": "application/json"})
        except (httpx.TimeoutException, httpx.TransportError) as e:
            raise MailTransientError(f"Brevo network error: {type(e).__name__}") from e
        if r.status_code in (200, 201, 202):
            mid = (r.json() or {}).get("messageId") if r.content else None
            return SendResult(provider_message_id=mid or f"brevo:{msg.outbox_id}", thread_id=msg.thread_id)
        detail = r.text[:300]
        if r.status_code in (401, 403):
            raise MailAuthError(f"Brevo rejected the API key ({r.status_code})")
        if r.status_code == 429 or r.status_code >= 500:
            raise MailTransientError(f"Brevo HTTP {r.status_code}: {detail}")
        raise MailPermanentError(f"Brevo HTTP {r.status_code}: {detail}")


class RoutedMailProvider(MailProvider):
    """Inbound (fetch/parse) through Gmail; outbound sending through Brevo."""
    name = "gmail+brevo"

    def __init__(self, inbound: MailProvider, sender: BrevoMailSender):
        self.inbound = inbound
        self.sender = sender

    def fetch_new(self, checkpoint: dict) -> tuple[list[str], dict]:
        return self.inbound.fetch_new(checkpoint)

    def get_message(self, provider_message_id: str) -> InboundEmail:
        return self.inbound.get_message(provider_message_id)

    def reconcile(self) -> list[str]:
        return self.inbound.reconcile()

    def should_fetch(self, provider_message_id: str) -> bool:
        return self.inbound.should_fetch(provider_message_id)

    def send(self, msg: OutgoingEmail) -> SendResult:
        return self.sender.send(msg)

    def was_sent(self, rfc822_message_id: str) -> bool:
        # Brevo-sent mail is not in the Gmail "Sent" folder. A re-send after a crash is de-duplicated by Brevo
        # via the idempotencyKey header (= outbox id), so reporting "not sent" is safe.
        return False
