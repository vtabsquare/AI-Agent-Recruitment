"""Shared helpers for the Phase 4 agents (events, admin notices, signed links, redaction)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta

from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import Application, utcnow
from app.logging_setup import emit_activity, get_logger
from app.services.approvals import sign_p4_token
from app.services.events_bus import publish_status
from app.services.workflow import audit, record_event

log = get_logger("phase4")


def p4_event(s: Session, event_type: str, *, application_id: str | None = None, actor: str = "agent",
             payload: dict | None = None, idempotency_key: str | None = None, agent: str = "phase4",
             message: str | None = None, level: str = "INFO") -> None:
    """Persist a WorkflowEvent, write the execution audit log and push a live dashboard status (events_bus)."""
    app = s.get(Application, application_id) if application_id else None
    ev = record_event(s, event_type, application=app, application_id=application_id, actor=actor,
                      payload=payload or {}, idempotency_key=idempotency_key)
    if ev is None:  # idempotent duplicate - already recorded
        return
    audit(s, agent, event_type, application_id=application_id, detail=payload or {})
    text = message or event_type.replace("_", " ").title()
    emit_activity("PHASE4", text, "SUCCESS" if level in ("INFO", "SUCCESS") else "FAILED", level=level,
                  app_id=application_id or "-")
    try:
        publish_status(stage=event_type.replace("_", " ").title(), message=text, level=level,
                       application_id=application_id, status=event_type)
    except Exception:  # the live bus is best-effort
        pass


def link(ctx: AppContext, path: str, token: str) -> str:
    return f"{ctx.settings.app_base_url}{path}?token={token}"


def p4_token(ctx: AppContext, kind: str, ref_id: str, application_id: str | None, actor: str, action: str,
             version: int, expires_at: datetime) -> str:
    return sign_p4_token(ctx.settings.approval_secret, kind, ref_id, application_id or "-", actor, action, version,
                         expires_at)


def authorized_admins(ctx: AppContext) -> list[str]:
    st = ctx.settings
    return [a for a in st.evaluation_admins if a in st.approver_allowlist]


def notify_admins(s: Session, ctx: AppContext, *, title: str, body: str, key: str,
                  application: Application | None = None, recipients: list[str] | None = None) -> int:
    """Email an internal notice to authorized evaluation admins (never to candidates). Idempotent per key+recipient."""
    from app.agents.communication import enqueue_email
    allowed = authorized_admins(ctx)
    targets = [r for r in (recipients or allowed) if r in allowed] or allowed
    n = 0
    for to in dict.fromkeys(targets):
        row = enqueue_email(s, ctx, template_key="p4_admin_notice", to_addr=to, variables={"title": title, "body": body},
                            idempotency_key=f"p4-notice:{key}:{to}", category="EVALUATION", application=application,
                            use_application_thread=False)
        n += 1 if row is not None else 0
    if not targets:
        log.error("Phase 4 admin notice '%s' could not be delivered: no authorized evaluation admin configured", title)
    return n


# --------------------------------------------------------------------------- redaction (alerts, incident logs)
_REDACTIONS = [
    (re.compile(r"(?i)(authorization:\s*bearer\s+)[A-Za-z0-9._\-]+"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(api[_-]?key|secret|password|passwd|pwd|token|access_token|refresh_token|client_secret)"
                r"(\s*[=:]\s*|\"\s*:\s*\")[^\s\"',;&]+"), r"\1\2[REDACTED]"),
    (re.compile(r"(?i)([?&](token|key|sig|signature)=)[^&\s\"']+"), r"\1[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bxkeysib-[0-9A-Za-z\-]{20,}"), "[REDACTED_KEY]"),
    (re.compile(r"\b(sk|rk|pk)-[A-Za-z0-9]{16,}"), "[REDACTED_KEY]"),
    (re.compile(r"\bya29\.[0-9A-Za-z_\-]+"), "[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"), "[REDACTED_JWT]"),
    (re.compile(r"\b(INT|REC)-[A-Za-z0-9_\-\.]{16,}"), r"\1-[REDACTED]"),
    (re.compile(r"\b[A-Za-z0-9_\-]{20,}\.[a-f0-9]{32,40}\b"), "[REDACTED_SIGNED_TOKEN]"),
    (re.compile(r"\b[a-fA-F0-9]{40,}\b"), "[REDACTED_HEX]"),
    (re.compile(r"(?i)postgres(ql)?(\+\w+)?://[^\s\"']+"), "postgresql://[REDACTED]"),
]
_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]*@([A-Za-z0-9.\-]+\.[A-Za-z]{2,})")


def redact(text: str | None, limit: int = 1500) -> str:
    """Remove secrets/tokens and mask e-mail addresses. Applied to everything an incident stores or emails."""
    out = str(text or "")
    for rx, sub in _REDACTIONS:
        out = rx.sub(sub, out)
    out = _EMAIL_RE.sub(lambda m: f"{m.group(1)}***@{m.group(2)}", out)
    return out[:limit]


def redact_dict(d: dict | None, limit: int = 400) -> dict:
    clean: dict = {}
    for k, v in (d or {}).items():
        if any(x in k.lower() for x in ("resume", "transcript", "body", "password", "secret", "token", "answer", "code")):
            clean[k] = "[OMITTED]"
        elif isinstance(v, (int, float, bool)) or v is None:
            clean[k] = v
        else:
            clean[k] = redact(str(v), limit)
    return clean


def hours_from_now(h: float, now: datetime | None = None) -> datetime:
    return (now or utcnow()) + timedelta(hours=h)
