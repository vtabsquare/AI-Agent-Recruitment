"""Mail provider interface + shared RFC 822 parsing/building (used by Gmail and simulation)."""
from __future__ import annotations

import html
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses, parsedate_to_datetime

from app.domain.schemas import InboundEmail, OutgoingEmail, RawAttachment, SendResult


class MailAuthError(Exception):
    """OAuth expired/revoked - processing must pause until re-authentication."""


class MailTransientError(Exception):
    """Temporary provider failure - retry later."""


class MailPermanentError(Exception):
    """Provider rejected the message permanently (e.g. HTTP 400) - do not retry."""


class MailProvider(ABC):
    name = "base"

    @abstractmethod
    def fetch_new(self, checkpoint: dict) -> tuple[list[str], dict]:
        """Return provider message ids that may be new plus the updated checkpoint."""

    @abstractmethod
    def get_message(self, provider_message_id: str) -> InboundEmail:
        ...

    @abstractmethod
    def send(self, msg: OutgoingEmail) -> SendResult:
        ...

    @abstractmethod
    def was_sent(self, rfc822_message_id: str) -> bool:
        """Crash recovery: did a message with this Message-ID already leave the mailbox?"""

    def reconcile(self) -> list[str]:
        """Periodic safety net: recent message ids regardless of checkpoint."""
        return []

    def should_fetch(self, provider_message_id: str) -> bool:
        """Metadata-only pre-check before downloading full body and attachments."""
        return True


_TAG_RE = re.compile(r"<[^>]+>")


def _html_to_text(h: str) -> str:
    h = re.sub(r"(?is)<(script|style).*?</\1>", " ", h)
    h = re.sub(r"(?i)<br\s*/?>|</p>|</div>|</li>", "\n", h)
    return html.unescape(_TAG_RE.sub(" ", h))


def normalize_addr(addr: str) -> str:
    return addr.strip().strip("<>").lower()


def parse_rfc822(raw: bytes, provider_message_id: str, thread_id: str | None = None,
                 labels: list[str] | None = None) -> InboundEmail:
    msg = BytesParser(policy=policy.default).parsebytes(raw)
    from_pairs = getaddresses([str(msg.get("From", ""))])
    from_name, from_addr = from_pairs[0] if from_pairs else ("", "")
    to = [normalize_addr(a) for _, a in getaddresses([str(v) for v in msg.get_all("To", [])]) if a]
    cc = [normalize_addr(a) for _, a in getaddresses([str(v) for v in msg.get_all("Cc", [])]) if a]
    try:
        received = parsedate_to_datetime(str(msg.get("Date"))) if msg.get("Date") else None
    except (TypeError, ValueError):
        received = None
    if received is None:
        received = datetime.now(timezone.utc)
    if received.tzinfo:
        received = received.astimezone(timezone.utc).replace(tzinfo=None)

    body = ""
    plain = msg.get_body(preferencelist=("plain",))
    if plain is not None:
        try:
            body = plain.get_content()
        except (LookupError, UnicodeDecodeError):
            body = plain.get_payload(decode=True).decode("utf-8", "replace")
    else:
        htmlpart = msg.get_body(preferencelist=("html",))
        if htmlpart is not None:
            body = _html_to_text(htmlpart.get_content())

    attachments: list[RawAttachment] = []
    for part in msg.walk():
        if part.is_multipart():
            continue
        filename = part.get_filename()
        disp = part.get_content_disposition()
        if not filename and disp != "attachment":
            continue
        data = part.get_payload(decode=True) or b""
        attachments.append(RawAttachment(filename=filename or "attachment.bin",
                                         declared_mime=part.get_content_type(), data=data))

    return InboundEmail(
        provider_message_id=provider_message_id,
        thread_id=thread_id,
        rfc822_message_id=str(msg.get("Message-ID", "")).strip(),
        in_reply_to=str(msg.get("In-Reply-To", "")).strip(),
        references=str(msg.get("References", "")).strip(),
        from_addr=normalize_addr(from_addr),
        from_name=from_name.strip(),
        to_addrs=to,
        cc_addrs=cc,
        subject=str(msg.get("Subject", "")).strip(),
        body_text=body or "",
        received_at=received,
        auth_results=" ".join(str(v) for v in msg.get_all("Authentication-Results", [])),
        auto_submitted=str(msg.get("Auto-Submitted", "")).strip().lower(),
        precedence=str(msg.get("Precedence", "")).strip().lower(),
        list_id=str(msg.get("List-Id", "")).strip(),
        labels=labels or [],
        attachments=attachments,
    )


def build_mime(msg: OutgoingEmail, from_addr: str, from_name: str) -> EmailMessage:
    m = EmailMessage()
    m["From"] = f"{from_name} <{from_addr}>"
    m["To"] = msg.to_addr
    m["Subject"] = msg.subject
    m["Message-ID"] = msg.rfc822_message_id
    m["Auto-Submitted"] = "auto-generated"
    m["X-VTAB-Outbox-Id"] = msg.outbox_id
    if msg.in_reply_to:
        m["In-Reply-To"] = msg.in_reply_to
    if msg.references:
        m["References"] = msg.references
    m["Date"] = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    m.set_content(msg.body_text)
    if msg.body_html:
        m.add_alternative(msg.body_html, subtype="html")
    for att in msg.attachments or []:
        mime = (att.declared_mime or "application/octet-stream").split(";")[0].strip()
        maintype, _, subtype = mime.partition("/")
        m.add_attachment(
            att.data,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=att.filename or "attachment.bin",
        )
    return m
