"""Approval tokens (HMAC-signed, expiring, single-use) and strict parsing of reviewer replies."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime

from app.domain.schemas import Decision

TOKEN_RE = re.compile(r"APPROVAL-TOKEN:\s*([A-Za-z0-9\-]+\.[A-Za-z0-9\-]+\.\d+\.[a-f0-9]+\.[a-f0-9]{32})")
DECISION_RE = re.compile(r"^\s*DECISION\s*:\s*([A-Z_]+)\s*\.?\s*$", re.I)
COMMAND_RE = re.compile(r"^\s*COMMAND\s*:\s*(.+?)\s*$", re.I)
NOTE_RE = re.compile(r"^\s*NOTE\s*:\s*(.+)$", re.I)
QUESTION_RE = re.compile(r"^\s*QUESTION\s*:\s*(.+)$", re.I)
QUOTE_HEADER_RE = re.compile(r"^\s*(On .+wrote:|-----\s*Original Message\s*-----|From:\s.+|_{5,})\s*$", re.I)


def sign_token(secret: str, approval_id: str, application_id: str, expires_at: datetime) -> str:
    exp = int(expires_at.timestamp())
    nonce = secrets.token_hex(8)
    payload = f"{approval_id}.{application_id}.{exp}.{nonce}"
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}.{sig}"


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class TokenInfo:
    approval_id: str
    application_id: str
    expires_ts: int


def verify_token(secret: str, token: str) -> TokenInfo | None:
    parts = token.split(".")
    if len(parts) != 5:
        return None
    payload, sig = ".".join(parts[:4]), parts[4]
    expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, sig):
        return None
    return TokenInfo(approval_id=parts[0], application_id=parts[1], expires_ts=int(parts[2]))


@dataclass
class ActionTokenInfo:
    approval_id: str
    application_id: str
    reviewer: str
    decision: str
    expires_ts: int


def sign_action_token(
    secret: str, approval_id: str, application_id: str, reviewer: str, decision: str, expires_at: datetime
) -> str:
    """Create a URL-safe HMAC-signed token bound to a specific reviewer and decision (SHORTLIST/REJECT)."""
    import base64
    exp = int(expires_at.timestamp())
    raw_payload = f"{approval_id}|{application_id}|{reviewer.strip().lower()}|{decision.upper()}|{exp}"
    b64 = base64.urlsafe_b64encode(raw_payload.encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), b64.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{b64}.{sig}"


def verify_action_token(secret: str, token: str) -> ActionTokenInfo | None:
    import base64
    if "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), b64.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        apr_id, app_id, reviewer, decision, exp_s = raw.split("|", 4)
        if decision not in {"SHORTLIST", "REJECT"}:
            return None
        return ActionTokenInfo(
            approval_id=apr_id,
            application_id=app_id,
            reviewer=reviewer,
            decision=decision,
            expires_ts=int(exp_s),
        )
    except Exception:
        return None


@dataclass
class ReviewTokenInfo:
    approval_id: str
    application_id: str
    reviewer: str
    expires_ts: int


def sign_review_token(
    secret: str, approval_id: str, application_id: str, reviewer: str, expires_at: datetime
) -> str:
    """Create a URL-safe HMAC-signed read/review token bound to a specific authorized reviewer."""
    import base64
    exp = int(expires_at.timestamp())
    raw_payload = f"REVIEW|{approval_id}|{application_id}|{reviewer.strip().lower()}|{exp}"
    b64 = base64.urlsafe_b64encode(raw_payload.encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), b64.encode(), hashlib.sha256).hexdigest()[:32]
    return f"{b64}.{sig}"


def verify_review_token(secret: str, token: str) -> ReviewTokenInfo | None:
    import base64
    if "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), b64.encode(), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        padded = b64 + "=" * (-len(b64) % 4)
        raw = base64.urlsafe_b64decode(padded.encode()).decode()
        kind, apr_id, app_id, reviewer, exp_s = raw.split("|", 4)
        if kind != "REVIEW":
            return None
        return ReviewTokenInfo(
            approval_id=apr_id,
            application_id=app_id,
            reviewer=reviewer,
            expires_ts=int(exp_s),
        )
    except Exception:
        return None


def split_reply(body: str) -> tuple[str, str]:
    """Return (new_text_written_by_sender, quoted_text)."""
    new, quoted, in_quote = [], [], False
    for line in body.splitlines():
        if not in_quote and (QUOTE_HEADER_RE.match(line) or line.lstrip().startswith(">")):
            in_quote = True
        (quoted if in_quote else new).append(line)
    return "\n".join(new), "\n".join(quoted)


@dataclass
class ParsedInstruction:
    decisions: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    tokens: list[str] = field(default_factory=list)
    note: str | None = None
    question: str | None = None
    errors: list[str] = field(default_factory=list)

    @property
    def decision(self) -> Decision | None:
        uniq = set(self.decisions)
        if len(uniq) == 1:
            try:
                return Decision(next(iter(uniq)))
            except ValueError:
                return None
        return None


def parse_admin_reply(body: str) -> ParsedInstruction:
    new, _quoted = split_reply(body)
    p = ParsedInstruction()
    for line in new.splitlines():
        if m := DECISION_RE.match(line):
            p.decisions.append(m.group(1).upper())
        elif m := COMMAND_RE.match(line):
            p.commands.append(m.group(1).strip())
        elif m := NOTE_RE.match(line):
            p.note = m.group(1).strip()[:2000]
        elif m := QUESTION_RE.match(line):
            p.question = m.group(1).strip()[:1500]
    p.tokens = list(dict.fromkeys(TOKEN_RE.findall(body)))
    if len(set(p.decisions)) > 1:
        p.errors.append(f"Conflicting decisions in one message: {sorted(set(p.decisions))}")
    elif p.decisions and p.decision is None:
        p.errors.append(f"Unknown decision '{p.decisions[0]}'. Allowed: {[d.value for d in Decision]}")
    if len(p.tokens) > 1:
        p.errors.append("More than one APPROVAL-TOKEN found; reply to exactly one approval email")
    return p


def sender_authenticated(auth_results: str, sender: str) -> bool:
    """Gmail adds Authentication-Results; require DKIM or SPF pass for the sender's domain."""
    domain = sender.rsplit("@", 1)[-1].lower()
    ar = auth_results.lower()
    if re.search(rf"dkim=pass[^;]*header\.(i|d)=@?[\w.-]*{re.escape(domain)}", ar):
        return True
    if re.search(rf"spf=pass[^;]*smtp\.mailfrom=[^\s;]*{re.escape(domain)}", ar):
        return True
    if re.search(rf"dmarc=pass[^;]*header\.from={re.escape(domain)}", ar):
        return True
    return False


# --------------------------------------------------------------------------- Phase 4 action tokens
P4_TOKEN_RE = re.compile(r"EVAL-DECISION-TOKEN:\s*([A-Za-z0-9_\-]+\.[a-f0-9]{40})")
P4_KINDS = {"EVAL", "VIEW", "ONB", "INC", "CAND_PORTAL"}


@dataclass
class P4TokenInfo:
    kind: str            # EVAL (admin decision) | VIEW (report download) | ONB (onboarding admin action) | INC (incident)
    ref_id: str          # ADR-... | EVP-... | ONB-... | INC-...
    application_id: str
    actor: str           # bound reviewer / admin email
    action: str          # APPROVE_ONBOARDING | DECLINE_ONBOARDING | ... | VIEW | REVOKE | REVISE | ACK | ANY
    version: int         # report_version / details_version the action was issued for
    expires_ts: int


def sign_p4_token(secret: str, kind: str, ref_id: str, application_id: str, actor: str, action: str,
                  version: int, expires_at: datetime) -> str:
    """URL-safe HMAC-SHA256 token bound to one reviewer, one action and one report/details version."""
    import base64
    if kind not in P4_KINDS:
        raise ValueError(f"unknown token kind {kind}")
    raw = "|".join(["P4", kind, ref_id, application_id or "-", actor.strip().lower(), action.upper(), str(int(version)),
                    str(int(expires_at.timestamp())), secrets.token_hex(4)])
    b64 = base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")
    sig = hmac.new(secret.encode(), ("p4:" + b64).encode(), hashlib.sha256).hexdigest()[:40]
    return f"{b64}.{sig}"


def verify_p4_token(secret: str, token: str, *, now_ts: float | None = None,
                    check_expiry: bool = True) -> P4TokenInfo | None:
    """Return the token payload if the signature is valid (and, by default, not expired); otherwise None."""
    import base64
    import time
    if not token or "." not in token or len(token) > 1024:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(secret.encode(), ("p4:" + b64).encode(), hashlib.sha256).hexdigest()[:40]
    if not hmac.compare_digest(expected, sig):
        return None
    try:
        raw = base64.urlsafe_b64decode((b64 + "=" * (-len(b64) % 4)).encode()).decode()
        tag, kind, ref_id, app_id, actor, action, version, exp, _nonce = raw.split("|")
        if tag != "P4" or kind not in P4_KINDS:
            return None
        info = P4TokenInfo(kind=kind, ref_id=ref_id, application_id=app_id, actor=actor, action=action,
                           version=int(version), expires_ts=int(exp))
    except Exception:
        return None
    if check_expiry and (now_ts if now_ts is not None else time.time()) > info.expires_ts:
        return None
    return info
