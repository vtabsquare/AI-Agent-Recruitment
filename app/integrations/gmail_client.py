"""Gmail API adapter (OAuth installed-app flow, history-based polling + reconciliation)."""
from __future__ import annotations

import base64
import re
import socket
from email.utils import parseaddr

from app.config import Settings
from app.domain.schemas import InboundEmail, OutgoingEmail, SendResult
from app.integrations.mail_base import MailAuthError, MailProvider, MailTransientError, build_mime, parse_rfc822
from app.logging_setup import get_logger

log = get_logger("gmail")

# Minimum scopes: read the inbox and send replies. No delete/modify permissions.
SCOPES = ["https://www.googleapis.com/auth/gmail.readonly", "https://www.googleapis.com/auth/gmail.send"]

_AUTOMATED_SENDER_RE = re.compile(
    r"(mailer-daemon@|postmaster@|no-?reply@|do-?not-?reply@|notifications?@|"
    r"@(linkedin\.com|brevosend\.com|brevo\.com|adobe\.com|openai\.com|chatgpt\.com|accounts\.google\.com|email\.|mail\.))",
    re.I,
)
_RECRUIT_SUBJ_RE = re.compile(
    r"\b(appl(y|ying|ication)|resume|cv|curriculum vitae|candidature|job|position|vacancy|opening|"
    r"developer|analyst|engineer|status|withdraw|decision|command|"
    r"interview\w*|schedul\w*|reschedul\w*|slots?|availability|vtab scheduling|meet)\b",
    re.I,
)
_DOC_EXT = (".pdf", ".doc", ".docx")


def run_oauth_flow(settings: Settings) -> None:
    """Interactive one-time consent (python run.py --auth). Stores a refresh token locally."""
    from google_auth_oauthlib.flow import InstalledAppFlow
    if not settings.gmail_credentials_file.exists():
        raise SystemExit(f"OAuth client file missing: {settings.gmail_credentials_file}")
    flow = InstalledAppFlow.from_client_secrets_file(str(settings.gmail_credentials_file), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", login_hint=settings.mailbox)
    settings.gmail_token_file.parent.mkdir(parents=True, exist_ok=True)
    settings.gmail_token_file.write_text(creds.to_json(), encoding="utf-8")
    print(f"Saved Gmail token to {settings.gmail_token_file}")


class GmailProvider(MailProvider):
    name = "gmail"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._service = None
        self._profile_email: str | None = None

    # ------------------------------------------------------------------ auth
    def _svc(self):
        if self._service is not None:
            return self._service
        from google.auth.exceptions import RefreshError
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build

        from pathlib import Path
        tf = self.settings.gmail_token_file
        cache_tf = Path("var/oauth_cache") / tf.name
        read_tf = cache_tf if cache_tf.exists() else tf
        if not read_tf.exists():
            raise MailAuthError(f"No Gmail token at {tf}. Run: python run.py --auth")
        creds = Credentials.from_authorized_user_file(str(read_tf), SCOPES)
        if not creds.valid:
            if creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                except RefreshError as e:
                    raise MailAuthError(f"Gmail OAuth refresh failed ({e}). Run: python run.py --auth") from e
                try:
                    tf.write_text(creds.to_json(), encoding="utf-8")
                except OSError:
                    try:
                        cache_tf.parent.mkdir(parents=True, exist_ok=True)
                        cache_tf.write_text(creds.to_json(), encoding="utf-8")
                    except OSError:
                        pass
            else:
                raise MailAuthError("Gmail credentials invalid. Run: python run.py --auth")
        svc = build("gmail", "v1", credentials=creds, cache_discovery=False)
        prof = self._call(svc.users().getProfile(userId="me"))
        self._profile_email = prof["emailAddress"].lower()
        if self._profile_email != self.settings.mailbox:
            raise MailAuthError(
                f"Authorized Gmail account ({self._profile_email}) != RECRUITMENT_MAILBOX ({self.settings.mailbox}). "
                "Re-run python run.py --auth with the correct account.")
        self._service = svc
        return self._service

    def _call(self, req):
        import httplib2
        from google.auth.exceptions import RefreshError, TransportError
        from googleapiclient.errors import HttpError
        try:
            return req.execute(num_retries=2)
        except RefreshError as e:
            self._service = None
            raise MailAuthError(str(e)) from e
        except HttpError as e:
            status = getattr(e.resp, "status", 0)
            if status in (401, 403):
                self._service = None
                raise MailAuthError(f"Gmail API auth error {status}") from e
            raise MailTransientError(f"Gmail API error {status}: {e}") from e
        except (socket.timeout, OSError, httplib2.HttpLib2Error, TransportError) as e:
            raise MailTransientError(f"network error: {e}") from e

    # ------------------------------------------------------------------ inbound
    def _list(self, query: str, max_pages: int = 5) -> list[str]:
        svc = self._svc()
        ids, token = [], None
        for _ in range(max_pages):
            resp = self._call(svc.users().messages().list(userId="me", q=query, pageToken=token, maxResults=100,
                                                          includeSpamTrash=False))
            ids += [m["id"] for m in resp.get("messages", [])]
            token = resp.get("nextPageToken")
            if not token:
                break
        return list(reversed(ids))  # oldest first

    def _query(self, base: str) -> str:
        if self.settings.mailbox in self.settings.scheduling_admins:
            q = f"{base} in:inbox -in:drafts"
        else:
            q = f"{base} -in:sent -in:drafts -from:me"
        if self.settings.gmail_query_filter:
            q += f" {self.settings.gmail_query_filter}"
        return q

    def fetch_new(self, checkpoint: dict) -> tuple[list[str], dict]:
        from googleapiclient.errors import HttpError
        svc = self._svc()
        history_id = checkpoint.get("history_id")
        if not history_id:
            prof = self._call(svc.users().getProfile(userId="me"))
            ids = self._list(self._query(self.settings.gmail_initial_lookback))
            log.info("Gmail resume monitoring started (lookback '%s')", self.settings.gmail_initial_lookback)
            return ids, {"history_id": prof["historyId"]}
        ids: list[str] = []
        token = None
        latest = history_id
        try:
            while True:
                resp = svc.users().history().list(
                    userId="me",
                    startHistoryId=history_id,
                    pageToken=token,
                    historyTypes=["messageAdded"],
                    labelId="INBOX",
                ).execute(num_retries=2)
                for h in resp.get("history", []):
                    for added in h.get("messagesAdded", []):
                        m = added["message"]
                        labels = m.get("labelIds", [])
                        if "DRAFT" in labels:
                            continue
                        if "SENT" in labels and self.settings.mailbox not in self.settings.scheduling_admins:
                            continue
                        ids.append(m["id"])
                latest = resp.get("historyId", latest)
                token = resp.get("nextPageToken")
                if not token:
                    break
        except HttpError as e:
            if getattr(e.resp, "status", 0) == 404:
                log.warning("Gmail history checkpoint expired; falling back to reconciliation listing")
                prof = self._call(svc.users().getProfile(userId="me"))
                return self.reconcile(), {"history_id": prof["historyId"]}
            return self._call_raise(e)
        return list(dict.fromkeys(ids)), {"history_id": latest}

    def _call_raise(self, e):
        status = getattr(e.resp, "status", 0)
        if status in (401, 403):
            self._service = None
            raise MailAuthError(f"Gmail API auth error {status}") from e
        raise MailTransientError(str(e)) from e

    def reconcile(self) -> list[str]:
        return self._list(self._query("newer_than:2d"), max_pages=3)

    def should_fetch(self, provider_message_id: str) -> bool:
        """Fetch only headers + attachment filenames first; skip unrelated mail before downloading body/attachments."""
        svc = self._svc()
        try:
            m = self._call(
                svc.users().messages().get(
                    userId="me",
                    id=provider_message_id,
                    format="metadata",
                    metadataHeaders=["From", "Subject", "Auto-Submitted", "Precedence", "List-Id", "In-Reply-To"],
                )
            )
        except MailTransientError as exc:
            msg = str(exc)
            if "404" in msg or "notFound" in msg or "Requested entity was not found" in msg:
                log.info("Gmail message %s no longer exists (404); skipping", provider_message_id)
                return False
            raise
        payload = m.get("payload", {})
        hdrs = {h["name"].lower(): h["value"] for h in payload.get("headers", []) if "name" in h}
        _, sender = parseaddr(hdrs.get("from", ""))
        sender = sender.strip().lower()
        auto_sub = hdrs.get("auto-submitted", "").strip().lower()
        if auto_sub and auto_sub != "no":
            return False
        if sender == self.settings.mailbox:
            if sender in self.settings.scheduling_admins and (
                hdrs.get("in-reply-to") or hdrs.get("subject", "").strip().lower().startswith("re:")
            ):
                return True
            return False
        if sender in self.settings.approver_allowlist or sender in self.settings.forwarder_allowlist \
                or sender in self.settings.scheduling_admins:
            return True
        prec = hdrs.get("precedence", "").strip().lower()
        if prec in ("bulk", "list", "junk") or hdrs.get("list-id"):
            return False

        # Check attachment filenames from metadata without downloading attachment bytes
        filenames: list[str] = []
        stack = [payload]
        while stack:
            part = stack.pop()
            fn = part.get("filename") or ""
            if fn:
                filenames.append(fn.lower())
            stack.extend(part.get("parts") or [])
        has_doc = any(fn.endswith(_DOC_EXT) for fn in filenames)
        subj = hdrs.get("subject", "")
        is_brevo_relay = sender.endswith(("@brevosend.com", "@brevo.com")) or ".brevosend.com" in sender or ".brevo.com" in sender
        if is_brevo_relay and has_doc and _RECRUIT_SUBJ_RE.search(subj):
            return True
        if _AUTOMATED_SENDER_RE.search(sender):
            return False
        if has_doc:
            return True
        if _RECRUIT_SUBJ_RE.search(subj):
            return True
        return False

    def get_message(self, provider_message_id: str) -> InboundEmail:
        svc = self._svc()
        m = self._call(svc.users().messages().get(userId="me", id=provider_message_id, format="raw"))
        raw = base64.urlsafe_b64decode(m["raw"].encode())
        return parse_rfc822(raw, provider_message_id, thread_id=m.get("threadId"), labels=m.get("labelIds", []))

    # ------------------------------------------------------------------ outbound
    def send(self, msg: OutgoingEmail) -> SendResult:
        svc = self._svc()
        mime = build_mime(msg, self.settings.mailbox, self.settings.company_name + " Recruitment")
        body = {"raw": base64.urlsafe_b64encode(bytes(mime)).decode()}
        if msg.thread_id:
            body["threadId"] = msg.thread_id
        try:
            resp = self._call(svc.users().messages().send(userId="me", body=body))
        except MailTransientError as exc:
            # If the referenced Gmail thread was deleted/missing (404 Requested entity was not found),
            # fall back cleanly to sending without threadId so the email still delivers.
            if "threadId" in body and ("404" in str(exc) or "notFound" in str(exc) or "Requested entity was not found" in str(exc)):
                log.warning("Gmail thread %s not found (404); resending outbox %s without threadId", msg.thread_id, msg.outbox_id)
                body.pop("threadId", None)
                resp = self._call(svc.users().messages().send(userId="me", body=body))
            else:
                raise
        actual_msg_id: str | None = None
        try:
            meta = self._call(
                svc.users().messages().get(
                    userId="me", id=resp["id"], format="metadata", metadataHeaders=["Message-ID"]
                )
            )
            for h in (meta.get("payload") or {}).get("headers", []):
                if (h.get("name") or "").lower() == "message-id" and (h.get("value") or "").strip():
                    actual_msg_id = h["value"].strip()
                    break
        except Exception as exc:
            log.debug("Could not fetch sent Message-ID for %s: %s", resp.get("id"), exc)
        return SendResult(
            provider_message_id=resp["id"],
            thread_id=resp.get("threadId"),
            rfc822_message_id=actual_msg_id,
        )

    def was_sent(self, rfc822_message_id: str) -> bool:
        svc = self._svc()
        mid = rfc822_message_id.strip("<>")
        resp = self._call(svc.users().messages().list(userId="me", q=f"rfc822msgid:{mid}", includeSpamTrash=True))
        return bool(resp.get("messages"))
