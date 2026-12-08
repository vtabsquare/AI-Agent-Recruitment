"""Signed single-purpose access tokens for Phase 3 interview sessions (`INT-...` and `PRC-...`)."""
from __future__ import annotations

import hashlib
import hmac
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class InterviewTokenInfo:
    prefix: str  # "INT" (candidate) | "PRC" (proctor)
    session_id: str
    application_id: str
    subject_email: str
    expires_at: int


def _b64(data: str) -> str:
    import base64
    return base64.urlsafe_b64encode(data.encode("utf-8")).decode("ascii").rstrip("=")


def _unb64(data: str) -> str:
    import base64
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii")).decode("utf-8")


def sign_interview_token(
    secret: str,
    *,
    prefix: str,
    session_id: str,
    application_id: str,
    subject_email: str,
    ttl_hours: int = 24,
) -> str:
    """Create an HMAC-SHA256 signed token: `<PREFIX>-<payload_b64>.<sig>`."""
    exp = int(time.time()) + max(1, ttl_hours) * 3600
    payload = f"{prefix}|{session_id}|{application_id}|{subject_email.strip().lower()}|{exp}"
    p_b64 = _b64(payload)
    sig = hmac.new(secret.encode("utf-8"), p_b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    return f"{prefix}-{p_b64}.{sig}"


def verify_interview_token(
    secret: str,
    token: str,
    *,
    expected_prefix: str | None = None,
    now_ts: int | None = None,
) -> InterviewTokenInfo | None:
    if not token or "-" not in token or "." not in token:
        return None
    try:
        prefix, rest = token.split("-", 1)
        p_b64, sig = rest.split(".", 1)
    except ValueError:
        return None
    if expected_prefix and prefix != expected_prefix:
        return None
    if prefix not in {"INT", "PRC"}:
        return None
    expected_sig = hmac.new(secret.encode("utf-8"), p_b64.encode("ascii"), hashlib.sha256).hexdigest()[:32]
    if not hmac.compare_digest(sig, expected_sig):
        return None
    try:
        raw = _unb64(p_b64)
        t_prefix, session_id, application_id, subject_email, exp_s = raw.split("|", 4)
        exp = int(exp_s)
    except Exception:
        return None
    if t_prefix != prefix:
        return None
    cur = int(time.time()) if now_ts is None else now_ts
    if cur > exp:
        return None
    return InterviewTokenInfo(
        prefix=prefix,
        session_id=session_id,
        application_id=application_id,
        subject_email=subject_email,
        expires_at=exp,
    )


def token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
