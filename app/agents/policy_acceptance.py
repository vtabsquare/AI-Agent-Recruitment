"""Company policy acceptance workflow (spec 3).

The Document Verification email carries the company policy documents as attachments and asks the candidate to
reply with exactly one of:

    YES, I AM INTERESTED      -> policy status "Accepted", workflow status "Policy Accepted"
    NO, I AM NOT INTERESTED   -> policy status "Declined", workflow status "Not Interested", onboarding locked,
                                 recruiters/admins notified by email

Safeguards
- Identity: the reply must come from the application's own contact address AND be linked to that application,
  either through the email thread (In-Reply-To / References / provider thread id) or by quoting its
  Application ID. Nothing is applied when the match is ambiguous.
- Only the newly written part of the reply is read, never the quoted instructions (which contain both phrases).
- Idempotency: each inbound email is applied at most once (email id + RFC 822 Message-ID are remembered, and the
  workflow event carries an idempotency key), and a repeated identical decision is recorded as a duplicate only.
- Gating: final onboarding cannot be approved until the policy is accepted (see onboarding_workflow).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import PROJECT_ROOT
from app.context import AppContext
from app.db.models import Application, EmailMessage, EmailOutbox, EmailThread, utcnow
from app.logging_setup import emit_activity, get_logger
from app.services.approvals import split_reply
from app.services.workflow import audit, record_event

log = get_logger("policy")

ACCEPT_PHRASE = "YES, I AM INTERESTED"
DECLINE_PHRASE = "NO, I AM NOT INTERESTED"

POLICY_PENDING = "Pending"
POLICY_ACCEPTED = "Accepted"
POLICY_DECLINED = "Declined"

STATUS_POLICY_ACCEPTED = "Policy Accepted"
STATUS_NOT_INTERESTED = "Not Interested"

ACCEPT = "ACCEPT"
DECLINE = "DECLINE"
AMBIGUOUS = "AMBIGUOUS"

# Tolerant of case, extra spaces, missing/other punctuation and "I'm"; the meaning must still be explicit.
_SEP = r"[\s,.;:!\-–—]*"
_ACCEPT_RE = re.compile(rf"\byes{_SEP}i(?:\s*am|['’]m)\s+interested\b", re.I)
_DECLINE_RE = re.compile(rf"\bno{_SEP}i(?:\s*am|['’]m)\s+not\s+interested\b", re.I)
_APP_ID_RE = re.compile(r"\bAPP-\d{8}-[A-Z0-9]{6,}\b", re.I)

POLICY_EXTS = {".pdf", ".doc", ".docx", ".txt", ".rtf", ".odt"}

# Candidate-facing onboarding emails that must not go out once the candidate has declined.
_CANCEL_ON_DECLINE = (
    "candidate_doc_correction",
    "candidate_onboarding_status",
    "candidate_officially_onboarded",
)


# --------------------------------------------------------------------------- attachments
def policy_documents(ctx: AppContext) -> list[Path]:
    """Configured policy files: POLICY_DOCUMENTS (explicit list) or every document in POLICY_DOCUMENTS_DIR."""
    st = ctx.settings
    files: list[Path] = []
    if st.policy_documents:
        for item in st.policy_documents:
            p = Path(item)
            if not p.is_absolute():
                p = PROJECT_ROOT / p
            if p.is_file():
                files.append(p)
            else:
                log.warning("Policy document not found: %s", p)
    else:
        d = Path(st.policy_documents_dir)
        if d.is_dir():
            files = sorted(p for p in d.iterdir() if p.is_file() and p.suffix.lower() in POLICY_EXTS)
    return files


def policy_attachments(ctx: AppContext) -> list[dict[str, str]]:
    out = []
    for p in policy_documents(ctx):
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        out.append({"path": str(p.resolve()), "filename": p.name, "mime": mime})
    return out


def policy_list_text(attachments: list[dict[str, str]]) -> str:
    if not attachments:
        return "  - (our HR team will share the policy documents with you separately)"
    return "\n".join(f"  - {a['filename']}" for a in attachments)


def policy_decision_token(ctx: AppContext, app: Application, decision: str, *, ttl_hours: int = 168) -> str:
    payload = json.dumps({"app": app.id, "dec": decision, "exp": int(time.time()) + ttl_hours * 3600},
                         separators=(",", ":")).encode()
    b64 = base64.urlsafe_b64encode(payload).decode().rstrip("=")
    sig = hmac.new(ctx.settings.approval_secret.encode(), b64.encode(), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_policy_decision_token(ctx: AppContext, token: str) -> tuple[str, str] | None:
    if not token or "." not in token:
        return None
    b64, sig = token.rsplit(".", 1)
    expected = hmac.new(ctx.settings.approval_secret.encode(), b64.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        pad = "=" * ((4 - len(b64) % 4) % 4)
        data = json.loads(base64.urlsafe_b64decode(b64 + pad).decode())
        if int(data.get("exp") or 0) < int(time.time()):
            return None
        app_id = str(data.get("app") or "")
        dec = str(data.get("dec") or "")
        if not app_id or dec not in (ACCEPT, DECLINE):
            return None
        return app_id, dec
    except Exception:
        return None


# --------------------------------------------------------------------------- parsing
def classify_policy_reply(body: str) -> str | None:
    """Return ACCEPT, DECLINE, AMBIGUOUS (both phrases) or None, reading only the newly written text."""
    new_text, _quoted = split_reply(body or "")
    text = new_text.strip()
    if not text:
        return None
    declined = bool(_DECLINE_RE.search(text))
    # Remove decline matches first so "NO, I AM NOT INTERESTED" can never count as a "yes".
    accepted = bool(_ACCEPT_RE.search(_DECLINE_RE.sub(" ", text)))
    if declined and accepted:
        return AMBIGUOUS
    if declined:
        return DECLINE
    if accepted:
        return ACCEPT
    return None


# --------------------------------------------------------------------------- matching
def _wf(app: Application) -> dict[str, Any]:
    snap = app.profile_snapshot if isinstance(app.profile_snapshot, dict) else {}
    wf = snap.get("onboarding_workflow")
    return dict(wf) if isinstance(wf, dict) else {}


def _thread_matches(s: Session, app: Application, em: EmailMessage) -> bool:
    refs = f"{em.in_reply_to or ''} {em.references or ''}"
    wf = _wf(app)
    req_id = wf.get("policy_request_message_id")
    if req_id and req_id in refs:
        return True
    out_ids = s.scalars(select(EmailMessage.rfc822_message_id).where(
        EmailMessage.application_id == app.id, EmailMessage.direction == "OUT")).all()
    if any(mid and mid in refs for mid in out_ids):
        return True
    doc_row = s.get(EmailOutbox, wf.get("doc_req_outbox_id")) if wf.get("doc_req_outbox_id") else None
    if doc_row is not None and em.thread_id and doc_row.thread_id and em.thread_id == doc_row.thread_id:
        return True
    if em.thread_id:
        eth = s.scalar(select(EmailThread).where(EmailThread.application_id == app.id,
                                                 EmailThread.role_scope == "CANDIDATE",
                                                 EmailThread.provider_thread_id == em.thread_id))
        if eth is not None:
            return True
    return False


def _candidate_policy_apps(s: Session, from_addr: str) -> list[Application]:
    apps = s.scalars(select(Application).where(Application.reply_to_addr == from_addr)).all()
    return [a for a in apps if _wf(a).get("policy_status")]


def match_application(s: Session, em: EmailMessage) -> tuple[Application | None, str]:
    """Strict identity match. Returns (application, how) or (None, reason)."""
    sender = (em.from_addr or "").strip().lower()
    candidates = _candidate_policy_apps(s, sender)
    if not candidates:
        return None, "no policy request for this sender"
    mentioned = {m.upper() for m in _APP_ID_RE.findall(f"{em.subject or ''}\n{em.body_text or ''}")}
    by_thread = [a for a in candidates if _thread_matches(s, a, em)]
    by_ref = [a for a in candidates if a.id.upper() in mentioned]
    if len(by_thread) == 1:
        if mentioned and by_thread[0].id.upper() not in mentioned and by_ref:
            return None, "thread and quoted Application ID point to different applications"
        return by_thread[0], "thread"
    if len(by_thread) > 1:
        narrowed = [a for a in by_thread if a.id.upper() in mentioned]
        if len(narrowed) == 1:
            return narrowed[0], "thread+application_id"
        return None, "reply matches more than one application"
    if len(by_ref) == 1:
        return by_ref[0], "application_id"
    if len(by_ref) > 1:
        return None, "reply quotes more than one Application ID"
    return None, "reply is not linked to a policy request (thread or Application ID)"


# --------------------------------------------------------------------------- inbound router
def route_policy_reply(ctx: AppContext, s: Session, em: EmailMessage, atts=None) -> bool:  # noqa: ANN001
    """Handle a candidate's YES/NO policy reply. Returns True when the email was consumed here."""
    decision = classify_policy_reply(em.body_text or "")
    if decision is None:
        return False
    sender = (em.from_addr or "").strip().lower()
    policy_apps = _candidate_policy_apps(s, sender)
    if not policy_apps:
        return False  # not a candidate with a policy request: let the normal pipeline handle it
    app, how = match_application(s, em)
    if app is None:
        if not any(_wf(a).get("policy_status") == POLICY_PENDING for a in policy_apps):
            return False  # nothing is waiting for a policy answer: an ordinary email
        # Never guess: nothing is applied. Flag it for a recruiter and let the normal pipeline keep the email.
        record_event(s, "POLICY_REPLY_UNMATCHED", source="GMAIL", source_message_id=em.provider_message_id,
                     actor=sender, payload={"reason": how, "decision": decision, "email_id": em.id},
                     idempotency_key=f"policy-unmatched:{em.id}")
        audit(s, "policy", "reply_unmatched", "SKIPPED", detail={"email_id": em.id, "reason": how})
        from app.agents.communication import operator_alert
        operator_alert(s, ctx, "Policy reply needs manual review",
                       f"A policy reply from {sender} could not be matched safely ({how}). "
                       f"Please record the decision on the dashboard.", key=f"policy-unmatched:{em.id}")
        log.warning("Policy reply from %s not applied: %s", sender, how)
        return False
    em.application_id, em.candidate_id = app.id, app.candidate_id
    if decision == AMBIGUOUS:
        em.processing_status = "MANUAL_REVIEW"
        record_event(s, "POLICY_REPLY_AMBIGUOUS", application=app, source="GMAIL",
                     source_message_id=em.provider_message_id, actor=sender,
                     payload={"email_id": em.id}, idempotency_key=f"policy-ambiguous:{em.id}")
        _notify_recruiters(s, ctx, app, kind="ambiguous", key=f"ambiguous:{em.id}")
        return True
    new_text, _ = split_reply(em.body_text or "")
    apply_policy_decision(s, ctx, app, decision, actor=sender, source="EMAIL", email=em,
                          excerpt=new_text.strip()[:300])
    em.processing_status = "PROCESSED"
    return True


# --------------------------------------------------------------------------- state changes
def _save(s: Session, app: Application, wf: dict[str, Any]) -> None:
    from app.agents.onboarding_workflow import _save_workflow_state
    _save_workflow_state(s, app, wf)


def _history(wf: dict[str, Any], status: str, actor: str, note: str) -> None:
    from app.agents.onboarding_workflow import _append_history
    _append_history(wf, status, actor, note)


def _publish(app: Application, status: str, message: str, level: str = "INFO") -> None:
    try:
        from app.services.events_bus import publish_status
        publish_status(stage=status, message=message, level=level, application_id=app.id, status=status)
    except Exception:  # live status is best effort
        pass


def apply_policy_decision(
    s: Session,
    ctx: AppContext,
    app: Application,
    decision: str,
    *,
    actor: str,
    source: str = "EMAIL",
    email: EmailMessage | None = None,
    excerpt: str = "",
) -> dict[str, Any]:
    """Apply ACCEPT / DECLINE to the onboarding workflow. Safe to call repeatedly with the same email."""
    if decision not in (ACCEPT, DECLINE):
        raise ValueError("Invalid policy decision.")
    wf = _wf(app)
    if not wf.get("policy_status"):
        raise ValueError("No company policy acceptance has been requested for this candidate.")
    seen = list(wf.get("policy_reply_ids") or [])
    email_keys = [k for k in ((f"em:{email.id}" if email else ""),
                              (f"rfc:{email.rfc822_message_id}" if email and email.rfc822_message_id else "")) if k]
    if email_keys and any(k in seen for k in email_keys):
        return {"result": "ALREADY_PROCESSED", "policy_status": wf.get("policy_status")}
    wf["policy_reply_ids"] = (seen + email_keys)[-50:]
    current = wf.get("policy_status")
    now_iso = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    base_payload = {"decision": decision, "source": source, "email_id": email.id if email else None,
                    "excerpt": excerpt[:300]}
    ev_key = f"policy:{app.id}:{email.id}" if email else None

    def finish(result: str) -> dict[str, Any]:
        _save(s, app, wf)
        audit(s, "policy", f"policy_{result.lower()}", application_id=app.id,
              detail={**base_payload, "policy_status": wf.get("policy_status")})
        return {"result": result, "policy_status": wf.get("policy_status"), "status": wf.get("status")}

    # ---- repeated identical decision: record, never re-apply
    if (decision == ACCEPT and current == POLICY_ACCEPTED) or (decision == DECLINE and current == POLICY_DECLINED):
        record_event(s, "POLICY_REPLY_DUPLICATE", application=app, actor=actor, payload=base_payload,
                     idempotency_key=ev_key)
        return finish("DUPLICATE")

    if decision == ACCEPT:
        if current == POLICY_DECLINED:
            # A "yes" after a "no" does not silently reopen a closed onboarding: a recruiter decides.
            record_event(s, "POLICY_ACCEPT_AFTER_DECLINE", application=app, actor=actor, payload=base_payload,
                         idempotency_key=ev_key)
            _history(wf, "Policy Reply Received", actor, "Candidate replied YES after declining - recruiter review needed")
            _notify_recruiters(s, ctx, app, kind="yes_after_no", key=f"yes-after-no:{email.id if email else now_iso}")
            return finish("NEEDS_RECRUITER")
        wf["policy_status"] = POLICY_ACCEPTED
        wf["policy_accepted_at"] = now_iso
        wf["policy_decided_by"] = actor
        wf["policy_decision_source"] = source
        if wf.get("status") in (None, "", "Selected", "Documents Pending", "Awaiting Policy Acceptance"):
            wf["status"] = STATUS_POLICY_ACCEPTED
        _history(wf, STATUS_POLICY_ACCEPTED, actor,
                 "Candidate accepted the company policy" + (" (recorded by recruiter)" if source == "RECRUITER" else ""))
        record_event(s, "POLICY_ACCEPTED", application=app, actor=actor, source="GMAIL" if source == "EMAIL" else source,
                     source_message_id=email.provider_message_id if email else None, payload=base_payload,
                     idempotency_key=ev_key)
        emit_activity("ONBOARDING", f"Policy Accepted ({app.id})", "SUCCESS", level="SUCCESS", app_id=app.id)
        _publish(app, STATUS_POLICY_ACCEPTED, "Candidate accepted the company policy", "SUCCESS")
        result = finish("ACCEPTED")
        # Automatically send the Document Verification email once the candidate accepts the policy.
        if not wf.get("doc_req_outbox_id") and not wf.get("documents_verified"):
            from app.agents.onboarding_workflow import send_document_verification_email
            doc_row = send_document_verification_email(s, ctx, app, actor=actor)
            if doc_row is not None:
                result["doc_outbox_id"] = doc_row.id
                result["outbox_ids"] = [doc_row.id]
        if wf.get("documents_verified") and not wf.get("onboarded_at"):
            # Documents were verified while we waited for this reply: finish the automated onboarding now.
            from app.agents.onboarding_workflow import complete_onboarding_if_ready
            try:
                result["onboarding"] = complete_onboarding_if_ready(s, ctx, app, actor="system")
            except ValueError as e:
                log.warning("Policy accepted for %s but onboarding could not complete automatically: %s", app.id, e)
                result["onboarding_error"] = str(e)
        return result

    # ---- DECLINE
    if wf.get("onboarded_at"):
        record_event(s, "POLICY_DECLINE_AFTER_ONBOARDING", application=app, actor=actor, payload=base_payload,
                     idempotency_key=ev_key)
        _history(wf, "Policy Reply Received", actor, "Candidate replied NOT INTERESTED after onboarding - recruiter review needed")
        _notify_recruiters(s, ctx, app, kind="no_after_onboarding", key=f"no-after-onb:{email.id if email else now_iso}")
        return finish("NEEDS_RECRUITER")
    previous_status = wf.get("status")
    wf["policy_status"] = POLICY_DECLINED
    wf["policy_declined_at"] = now_iso
    wf["policy_decided_by"] = actor
    wf["policy_decision_source"] = source
    wf["not_interested_at"] = now_iso
    wf["onboarding_locked"] = True
    wf["status"] = STATUS_NOT_INTERESTED
    _history(wf, STATUS_NOT_INTERESTED, actor,
             "Candidate declined the company policy (NOT INTERESTED) - onboarding stopped"
             + (" (recorded by recruiter)" if source == "RECRUITER" else ""))
    cancelled = _cancel_pending_onboarding_mail(s, app)
    try:
        from sqlalchemy import update as _sa_update
        from app.db.models import SchedulingReminder
        from app.domain.states import AppState
        if app.state not in (AppState.REJECTED.value, AppState.WITHDRAWN.value, AppState.CLOSED.value):
            app.state = AppState.WITHDRAWN.value
        s.execute(
            _sa_update(SchedulingReminder)
            .where(SchedulingReminder.application_id == app.id, SchedulingReminder.status == "PENDING")
            .values(status="SKIPPED")
        )
    except Exception:
        pass
    record_event(s, "CANDIDATE_NOT_INTERESTED", application=app, actor=actor,
                 source="GMAIL" if source == "EMAIL" else source,
                 source_message_id=email.provider_message_id if email else None,
                 payload={**base_payload, "previous_status": previous_status, "cancelled_outbox_ids": cancelled},
                 idempotency_key=ev_key)
    _notify_recruiters(s, ctx, app, kind="declined", key="declined")
    emit_activity("ONBOARDING", f"Candidate Not Interested ({app.id}) - onboarding stopped", "STOPPED",
                  level="WARNING", app_id=app.id)
    _publish(app, STATUS_NOT_INTERESTED, "Candidate is not interested - onboarding stopped", "WARNING")
    return finish("DECLINED")


def _cancel_pending_onboarding_mail(s: Session, app: Application) -> list[str]:
    rows = s.scalars(select(EmailOutbox).where(EmailOutbox.application_id == app.id,
                                               EmailOutbox.status == "PENDING",
                                               EmailOutbox.template_key.in_(_CANCEL_ON_DECLINE))).all()
    for r in rows:
        r.status = "CANCELLED"
        r.last_error = "candidate declined the company policy (Not Interested)"
    return [r.id for r in rows]


_NOTICE = {
    "declined": ("Not Interested",
                 "The candidate replied \"NO, I AM NOT INTERESTED\" to the company policy documents sent with the "
                 "Document Verification email.\n\nTheir recruitment and onboarding workflow has been stopped: document "
                 "verification and onboarding are locked and no further onboarding emails will be sent."),
    "ambiguous": ("Policy Reply Needs Review",
                  "The candidate's reply to the company policy contains both \"YES, I AM INTERESTED\" and "
                  "\"NO, I AM NOT INTERESTED\". No status was changed. Please confirm their decision and record it on "
                  "the dashboard."),
    "yes_after_no": ("Policy Reply Needs Review",
                     "The candidate previously declined the company policy and has now replied \"YES, I AM "
                     "INTERESTED\". Their onboarding stays closed until a recruiter reviews and records the decision "
                     "on the dashboard."),
    "no_after_onboarding": ("Policy Reply Needs Review",
                            "The candidate replied \"NO, I AM NOT INTERESTED\" after onboarding was already approved. "
                            "No status was changed automatically. Please contact the candidate."),
}


def _notify_recruiters(s: Session, ctx: AppContext, app: Application, *, kind: str, key: str) -> list[str]:
    from app.agents.communication import enqueue_email
    from app.agents.onboarding_workflow import _base_vars, _recruiter_recipients
    label, message = _NOTICE[kind]
    vars_ = _base_vars(s, ctx, app)
    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    vars_.update({
        "notice_title": label,
        "notice_body": message,
        "updated_at": utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        "dashboard_url": f"{base}/dashboard/{app.id}",
    })
    ids: list[str] = []
    for to in _recruiter_recipients(s, ctx, app):
        try:
            row = enqueue_email(
                s, ctx, template_key="recruiter_policy_notice", to_addr=to, variables=vars_,
                idempotency_key=f"policy-notice:{app.id}:{key}:{to}", category="EVALUATION", application=app,
            )
        except ValueError as e:  # recipient not authorized for internal notices
            log.warning("Policy notice to %s not queued: %s", to, e)
            continue
        if row is not None:
            ids.append(row.id)
    if not ids:
        from app.agents.communication import operator_alert
        operator_alert(s, ctx, f"Candidate {label}: {app.id}", message, key=f"policy-notice:{app.id}:{key}")
    return ids
