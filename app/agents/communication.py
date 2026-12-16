"""Communication Agent: approved templates -> durable outbox -> provider, with retry-safe delivery.

Nothing is ever sent directly. Every outgoing message is first written to `email_outbox`
inside the same DB transaction as the state change that caused it (transactional outbox).
"""
from __future__ import annotations

import re
import string
from datetime import timedelta
from email.utils import make_msgid
from functools import lru_cache
from pathlib import Path

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config import Mode
from app.context import AppContext
from app.db.models import (
    Application, Candidate, ConversationContext, EmailMessage, EmailOutbox, EmailThread, JobOpening, new_id, utcnow,
)
from app.domain.schemas import OutgoingEmail
from app.domain.states import AppState
from app.integrations.mail_base import MailAuthError, MailPermanentError
from app.logging_setup import correlation_id_var, emit_activity, get_logger, log_context
from app.services.events_bus import publish_status
from app.services.plain_email import context_footer, plain_text_to_html, render_email_html
from app.services.settings_store import OUTBOUND_PAUSED, get_setting
from app.services.workflow import audit, backoff_seconds, record_event, transition

log = get_logger("communication")

CANDIDATE_CATEGORIES = {"CANDIDATE_OUTCOME", "CANDIDATE_INFO", "CANDIDATE_REQUEST", "CANDIDATE_SCHEDULING",
                        "CANDIDATE_ONBOARDING"}
RECRUITER_CATEGORIES = {"APPROVAL", "SCHEDULING_ADMIN", "INTERVIEWER", "EVALUATION"}

# Phase 2: other modules register follow-up actions that run in the SAME transaction that marks an
# outbox row SENT (e.g. "interview confirmation delivered" -> INTERVIEW_SCHEDULED).
ON_SENT_HOOKS: dict = {}
# Phase 4: send-time re-validation keyed by on_sent_action prefix -> fn(s, ctx, row) returning a block reason or None
# (e.g. onboarding approval revoked / candidate already responded before the reminder left the outbox).
PRE_SEND_HOOKS: dict = {}
# Dead-lettered emails of these categories are escalated by the Recovery Agent (not by operator_alert).
RECOVERY_OWNED_CATEGORIES = ("ALERT", "INCIDENT", "EVALUATION", "CANDIDATE_ONBOARDING")
# Phase 4: called (same transaction) whenever an outbox row becomes DEAD -> fn(s, ctx, row, permanent: bool).
ON_DEAD_HOOKS: list = []


def _run_dead_hooks(s, ctx, row, permanent: bool) -> None:
    for fn in ON_DEAD_HOOKS:
        try:
            fn(s, ctx, row, permanent)
        except Exception as e:  # a hook must never break delivery bookkeeping
            log.warning("on-dead hook %s failed: %s", getattr(fn, "__name__", fn), e)


class TemplateError(Exception):
    pass


@lru_cache(maxsize=64)
def _load_template(templates_dir: str, key: str) -> tuple[str, str, str, frozenset]:
    raw = (Path(templates_dir) / f"{key}.txt").read_text(encoding="utf-8").replace("\r\n", "\n")
    head, sep, body = raw.partition("\n---\n")
    if not sep:
        raise TemplateError(f"template {key} missing '---' separator")
    meta = dict(line.split(":", 1) for line in head.splitlines() if ":" in line)
    optional = frozenset(x.strip() for x in meta.get("optional", "").split(",") if x.strip())
    return meta["version"].strip(), meta["subject"].strip(), body.strip() + "\n", optional


def render(templates_dir: Path, key: str, variables: dict) -> tuple[str, str, str]:
    """Render a plain-text email template.

    Variables named in the template's optional `optional:` header line default to an empty string;
    every other placeholder must be supplied.
    """
    version, subject, body, optional = _load_template(str(templates_dir), key)
    needed = {f for _, f, _, _ in string.Formatter().parse(subject + body) if f}
    missing = needed - set(variables) - optional
    if missing:
        raise TemplateError(f"template {key} missing variables: {sorted(missing)}")
    safe = {k: "" for k in optional}
    safe.update({k: str(v) for k, v in variables.items()})
    subj = re.sub(r"[\r\n]+", " ", subject.format(**safe))[:250]
    text = re.sub(r"\n{3,}", "\n\n", body.format(**safe))  # an empty optional block never leaves a gap
    return version, subj, text


def _with_context_footer(s: Session, ctx: AppContext, application: Application | None, body: str,
                         variables: dict, to_addr: str) -> str:
    """Spec 4: every application email names the candidate, the applied role and the Application ID.

    Templates that already mention the Application ID are left untouched.
    """
    if application is None or not body or application.id in body:
        return body
    cand = s.get(Candidate, application.candidate_id) if application.candidate_id else None
    job = s.get(JobOpening, application.job_id) if application.job_id else None
    is_candidate = to_addr == (application.reply_to_addr or "").strip().lower()
    footer = context_footer(
        candidate_name=str(variables.get("candidate_name") or safe_name(cand.full_name if cand else None)),
        job_title=str(variables.get("job_title") or (job.title if job else "") or ""),
        application_ref=application.id,
        hr_contact=str(variables.get("hr_contact_email") or ctx.settings.mailbox or "") if is_candidate else "",
    )
    return body.rstrip("\n") + "\n" + footer


def safe_name(name: str | None) -> str:
    if not name:
        return "Candidate"
    clean = re.sub(r"[^A-Za-z .'\-]", "", name).strip()
    return clean[:80] or "Candidate"


def _append_ref(refs: str, msg_id: str, root: str = "") -> str:
    tokens = [t for t in (refs or "").split() if t]
    if msg_id and msg_id not in tokens:
        tokens.append(msg_id)
    joined = " ".join(tokens)
    if len(joined) > 1900 and len(tokens) > 2:
        head = tokens[0] if not root else root
        tail: list[str] = []
        budget = 1880 - len(head)
        for t in reversed(tokens[1:]):
            if len(t) + 1 <= budget:
                tail.append(t)
                budget -= len(t) + 1
            else:
                break
        joined = " ".join([head] + list(reversed(tail)))
    return joined


def _canonical_thread_subject(s: Session, application: Application) -> str:
    cand = s.get(Candidate, application.candidate_id) if application.candidate_id else None
    snap = application.profile_snapshot if isinstance(application.profile_snapshot, dict) else {}
    prof = snap.get("profile") if isinstance(snap.get("profile"), dict) else {}
    inbound = s.scalar(
        select(EmailMessage).where(EmailMessage.application_id == application.id, EmailMessage.direction == "IN")
        .order_by(EmailMessage.received_at.asc(), EmailMessage.id.asc())
    )
    cand_name = (
        (cand.full_name if cand and cand.full_name else None)
        or prof.get("name")
        or (inbound.from_name if inbound and inbound.from_name else None)
        or (application.reply_to_addr.split("@")[0] if application.reply_to_addr else "Candidate")
    )
    job = s.get(JobOpening, application.job_id) if application.job_id else None
    role_title = (job.title if job and job.title else None) or snap.get("role_title")
    if not role_title and inbound and inbound.subject:
        subj_l = inbound.subject.lower()
        for j in s.scalars(select(JobOpening)).all():
            if j.title and j.title.lower() in subj_l:
                role_title = j.title
                break
    role_title = role_title or "Recruitment"
    return f"Recruitment Process – {safe_name(cand_name)} – {role_title}"[:240]


def _get_or_create_thread(s: Session, application: Application, role_scope: str, to_addr: str) -> EmailThread:
    eth = s.scalar(select(EmailThread).where(
        EmailThread.application_id == application.id,
        EmailThread.role_scope == role_scope,
        EmailThread.recipient_email == to_addr,
    ))
    if eth is not None:
        if role_scope == "CANDIDATE" and eth.provider_thread_id:
            # Only chain inbound replies that belong to our already-established candidate outbound thread;
            # never attach to the candidate's initial application email thread in the recruiter's Inbox.
            inbound = s.scalar(
                select(EmailMessage).where(
                    EmailMessage.application_id == application.id,
                    EmailMessage.direction == "IN",
                    EmailMessage.thread_id == eth.provider_thread_id,
                ).order_by(EmailMessage.received_at.desc(), EmailMessage.id.desc())
            )
            if inbound is not None and inbound.rfc822_message_id and inbound.rfc822_message_id not in (eth.references or ""):
                eth.last_message_id = inbound.rfc822_message_id
                eth.references = _append_ref(eth.references, inbound.rfc822_message_id, root=eth.root_message_id)
        return eth
    eth = EmailThread(
        id=new_id("ETH"),
        application_id=application.id,
        candidate_id=application.candidate_id,
        recruiter_id=(to_addr if role_scope == "RECRUITER" else None),
        role_scope=role_scope,
        recipient_email=to_addr,
        subject=_canonical_thread_subject(s, application),
        provider_thread_id=None,
        root_message_id="",
        last_message_id="",
        references="",
    )
    s.add(eth)
    s.flush()
    return eth


def thread_info(s: Session, application_id: str | None, fallback_email: EmailMessage | None = None):
    """Reply in the candidate's latest inbound thread to keep Gmail threading intact."""
    em = fallback_email
    if application_id:
        em = s.scalar(select(EmailMessage).where(EmailMessage.application_id == application_id,
                                                 EmailMessage.direction == "IN")
                      .order_by(EmailMessage.received_at.desc(), EmailMessage.id.desc())) or fallback_email
    if not em:
        return None, "", ""
    refs = (em.references + " " + em.rfc822_message_id).strip()
    return em.thread_id, em.rfc822_message_id, refs[-1900:]


_MEETING_TEMPLATES = frozenset({
    "sched_candidate_offer",
    "sched_candidate_confirmed",
    "sched_candidate_confirmed_live",
    "sched_candidate_reminder",
    "sched_candidate_message",
    "sched_interview_reminder",
    "sched_interview_reminder_live",
    "sched_interviewer_confirmation",
    "sched_interviewer_confirmation_live",
    "sched_admin_availability",
    "sched_admin_confirm",
    "sched_admin_candidate_selected",
    "sched_admin_notice",
    "sched_admin_reminder",
})

_POST_INTERVIEW_STATUSES = frozenset({
    "Selected",
    "Policy Accepted",
    "Not Interested",
    "Awaiting Policy Acceptance",
    "Documents Pending",
    "Documents Submitted",
    "Offer Letter Preparation",
    "Offer Sent",
    "Offer Accepted",
    "Offer Rejected",
    "Onboarded",
    "Joining Instructions Sent",
    "Joining Confirmed",
    "Joined",
    "Rejected",
})


_CANDIDATE_ONLY_TEMPLATES = frozenset({
    "acknowledgement", "shortlist", "not_proceeding", "candidate_rejected",
    "candidate_selected", "candidate_policy_offer", "candidate_doc_verification",
    "candidate_doc_correction", "candidate_offer_letter", "candidate_officially_onboarded",
    "candidate_onboarding_initiated", "candidate_onboarding_status",
    "sched_candidate_offer", "sched_candidate_confirmation", "sched_candidate_confirmation_live",
    "sched_candidate_message", "sched_candidate_reminder",
    "sched_interview_reminder", "sched_interview_reminder_live", "phase3_interview_invitation",
})

_RECRUITER_ONLY_TEMPLATES = frozenset({
    "sched_admin_availability", "sched_admin_confirm", "sched_admin_candidate_selected",
    "sched_admin_notice", "sched_admin_reminder",
    "sched_interviewer_confirmation", "sched_interviewer_confirmation_live",
    "consolidated_evaluation", "p4_evaluation_admin", "phase3_admin_report",
    "recruiter_docs_submitted", "recruiter_policy_notice", "recruiter_offer_notice",
    "recruiter_status_notification", "approval_request", "p4_incident_alert", "operator_alert",
})


def trusted_recruiter_addresses(ctx: AppContext) -> set[str]:
    """Return the set of trusted recruiter/admin email addresses from configuration (never candidate-supplied)."""
    st = ctx.settings
    raw = [
        st.mailbox,
        st.hiring_manager_email,
        st.operator_alert_email,
        *st.approver_allowlist,
        *st.scheduling_admins,
        *st.evaluation_admins,
        *(st.recovery_recipients or []),
    ]
    return {a.strip().lower() for a in raw if a and str(a).strip()}


def resolve_candidate_recipient(s: Session, ctx: AppContext, app: Application | None) -> str:
    """Resolve a candidate's own registered email from DB records; never falls back to a recruiter or other candidate."""
    if app is None:
        return ""
    addr = (app.reply_to_addr or "").strip().lower()
    if not addr and app.candidate_id:
        cand = s.get(Candidate, app.candidate_id)
        if cand and cand.email:
            addr = cand.email.strip().lower()
    if not addr or addr in trusted_recruiter_addresses(ctx):
        return ""
    return addr


def is_application_onboarded(app: Application | None) -> bool:
    if app is None:
        return False
    snap = app.profile_snapshot if isinstance(app.profile_snapshot, dict) else {}
    wf = snap.get("onboarding_workflow") if isinstance(snap.get("onboarding_workflow"), dict) else {}
    if wf.get("onboarded_at"):
        return True
    return str(wf.get("status") or "") in {"Onboarded", "Joining Instructions Sent", "Joining Confirmed", "Joined"}


def is_application_post_interview(app: Application | None) -> bool:
    """True once an application has moved past interviews into selection, policy, verification, offer, or onboarding."""
    if app is None:
        return False
    if is_application_onboarded(app):
        return True
    snap = app.profile_snapshot if isinstance(app.profile_snapshot, dict) else {}
    wf = snap.get("onboarding_workflow") if isinstance(snap.get("onboarding_workflow"), dict) else {}
    if any(wf.get(k) for k in (
        "selected_at", "rejected_at", "offer_id", "offer_sent_at",
        "offer_accepted_at", "offer_rejected_at", "documents_verified",
    )):
        return True
    return str(wf.get("status") or "") in _POST_INTERVIEW_STATUSES


def enqueue_email(
    s: Session,
    ctx: AppContext,
    *,
    template_key: str,
    to_addr: str,
    variables: dict,
    idempotency_key: str,
    category: str,
    application: Application | None = None,
    reply_to: EmailMessage | None = None,
    use_application_thread: bool = True,
    on_sent_action: str | None = None,
    approval_request_id: str | None = None,
    scheduling_request_id: str | None = None,
    attachments: list[dict] | None = None,
    subject_override: str | None = None,
    body_override: str | None = None,
) -> EmailOutbox | None:
    existing = s.scalar(select(EmailOutbox).where(EmailOutbox.idempotency_key == idempotency_key))
    if existing:
        log.info("Outbox: '%s' already queued (%s) - not duplicated", idempotency_key, existing.status)
        return existing
    to_addr = to_addr.strip().lower()
    st = ctx.settings
    # ---- deterministic recipient validation
    if category in CANDIDATE_CATEGORIES and application is not None and to_addr != application.reply_to_addr:
        raise ValueError(f"recipient {to_addr} does not match application {application.id} contact address")
    if category == "APPROVAL" and to_addr not in st.approver_allowlist:
        raise ValueError(f"approval email recipient {to_addr} is not in APPROVER_ALLOWLIST")
    if category == "EVALUATION" and (to_addr not in st.evaluation_admins or to_addr not in st.approver_allowlist):
        raise ValueError(f"evaluation email recipient {to_addr} is not an authorized evaluation admin")
    recruiter_addrs = trusted_recruiter_addresses(ctx)
    if template_key in _CANDIDATE_ONLY_TEMPLATES:
        if to_addr in recruiter_addrs:
            log.warning("Blocked candidate email '%s' from being sent to recruiter address %s", template_key, to_addr)
            return None
        if application is not None:
            cand_addr = resolve_candidate_recipient(s, ctx, application)
            if not cand_addr or to_addr != cand_addr:
                log.warning("Blocked candidate email '%s' to %s (expected candidate %s)", template_key, to_addr, cand_addr or "<missing>")
                return None
    if template_key in _RECRUITER_ONLY_TEMPLATES:
        if to_addr not in recruiter_addrs:
            log.warning("Blocked recruiter email '%s' to non-recruiter address %s", template_key, to_addr)
            return None
        if application is not None and to_addr == (application.reply_to_addr or "").strip().lower():
            log.warning("Blocked recruiter email '%s' from being sent to candidate address %s", template_key, to_addr)
            return None
    if category == "INCIDENT" and to_addr not in st.recovery_recipients:
        raise ValueError(f"incident alert recipient {to_addr} is not a configured recovery alert recipient")
    if category == "SCHEDULING_ADMIN" and to_addr not in st.scheduling_admins:
        raise ValueError(f"scheduling admin email recipient {to_addr} is not an authorized scheduling admin")
    allow_self_scheduling_mail = (
        to_addr in st.scheduling_admins
        and (
            (template_key in {"sched_admin_availability", "sched_admin_candidate_selected"}
             and category == "SCHEDULING_ADMIN")
            or (
                template_key in {
                    "sched_interviewer_confirmation",
                    "sched_interviewer_confirmation_live",
                    "sched_interview_reminder",
                    "sched_interview_reminder_live",
                    "live_evaluation_report",
                    "consolidated_evaluation",
                }
                and category == "INTERVIEWER"
            )
        )
    )
    allow_self_admin_mail = (
        (category == "EVALUATION" and to_addr in st.evaluation_admins and to_addr in st.approver_allowlist)
        or (category == "INCIDENT" and to_addr in st.recovery_recipients)
        or (category == "APPROVAL" and to_addr in st.approver_allowlist)
        or (category == "OPERATOR_ALERT" and to_addr in (st.recovery_recipients or [st.operator_alert_email]))
    )
    if application is not None and template_key in _MEETING_TEMPLATES and is_application_post_interview(application):
        log.info("Skipping meeting/scheduling email '%s' for post-interview application %s", template_key, application.id)
        return None
    if to_addr == st.mailbox and not (allow_self_scheduling_mail or allow_self_admin_mail):
        log.warning("Refusing to email the recruitment mailbox itself (%s)", template_key)
        return None
    if category == "CANDIDATE_INFO":
        since = utcnow() - timedelta(days=1)
        n = s.scalar(select(func.count()).select_from(EmailOutbox).where(
            EmailOutbox.to_addr == to_addr, EmailOutbox.category == "CANDIDATE_INFO",
            EmailOutbox.created_at >= since))
        if n >= st.auto_reply_limit_per_day:
            log.warning("Auto-reply limit reached for %s (%d/day) - '%s' not sent", to_addr, n, template_key)
            audit(s, "communication", "auto_reply_rate_limited", "SKIPPED",
                  application_id=application.id if application else None, detail={"template": template_key})
            return None

    variables = {"company_name": st.company_name, **variables}
    if subject_override is not None and body_override is not None:
        version, subject, body = "v1", subject_override, body_override
    else:
        version, subject, body = render(st.templates_dir, template_key, variables)
    body = _with_context_footer(s, ctx, application, body, variables, to_addr)
    # Spec 1: emails are plain text; the HTML part is the same text with clickable links (no cards).
    body_html = render_email_html(body, subject=subject, template_key=template_key, company_name=st.company_name)
    domain = st.mailbox.split("@")[-1]
    rfc_msg_id = make_msgid(domain=domain)
    email_thread_id: str | None = None
    thread_id, in_reply_to, refs = (None, "", "")
    if application is not None and use_application_thread:
        cand_addr = (application.reply_to_addr or "").strip().lower()
        role_scope = "CANDIDATE" if to_addr == cand_addr else "RECRUITER"
        eth = _get_or_create_thread(s, application, role_scope, to_addr)
        email_thread_id = eth.id
        thread_id = eth.provider_thread_id
        in_reply_to = eth.last_message_id or ""
        refs = eth.references or ""
        if st.email_thread_unify_subject and eth.subject:
            subject = eth.subject
        if not eth.root_message_id:
            eth.root_message_id = rfc_msg_id
        eth.last_message_id = rfc_msg_id
        eth.references = _append_ref(eth.references, rfc_msg_id, root=eth.root_message_id)
    elif reply_to is not None:
        thread_id, in_reply_to, refs = thread_info(s, None, reply_to)

    row = EmailOutbox(
        id=new_id("OUT"), idempotency_key=idempotency_key, category=category, template_key=template_key,
        template_version=version, application_id=application.id if application else None, to_addr=to_addr,
        subject=subject, body_text=body, body_html=body_html, thread_id=thread_id, in_reply_to=in_reply_to, references=refs,
        rfc822_message_id=rfc_msg_id, max_attempts=st.outbox_max_attempts,
        on_sent_action=on_sent_action, approval_request_id=approval_request_id,
        scheduling_request_id=scheduling_request_id,
        attachment_paths=list(attachments) if attachments else None,
        candidate_id=application.candidate_id if application else None,
        email_thread_id=email_thread_id,
        correlation_id=correlation_id_var.get() if correlation_id_var.get() != "-" else "",
    )
    s.add(row)
    s.flush()
    emit_activity("EMAIL", f"Outbox Queued: '{template_key}' -> {to_addr}", "QUEUED",
                  level="INFO", app_id=application.id if application else "-")
    return row


def operator_alert(s: Session, ctx: AppContext, title: str, body: str, key: str) -> None:
    log.error("OPERATOR ALERT: %s - %s", title, body.replace("\n", " ")[:300])
    audit(s, "operator", "alert", "ERROR", detail={"title": title})
    if ctx.settings.operator_alert_email:
        enqueue_email(s, ctx, template_key="operator_alert", to_addr=ctx.settings.operator_alert_email,
                      variables={"title": title, "body": body}, idempotency_key=f"alert:{key}", category="ALERT")


# ---------------------------------------------------------------------------- dispatcher
def outbound_blocked_reason(s: Session, ctx: AppContext) -> str | None:
    if not ctx.settings.outbound_email_enabled:
        return "OUTBOUND_EMAIL_ENABLED=false (global kill switch)"
    if get_setting(s, OUTBOUND_PAUSED, False):
        return "outbound paused by operator (python run.py --resume-outbound to resume)"
    if not ctx.mail_auth_ok:
        return "mail provider authentication required"
    return None


def recover_stale_sending(ctx: AppContext, older_than_minutes: int = 5) -> None:
    """After a crash between 'send' and 'mark sent': ask the provider whether it actually left."""
    cutoff = utcnow() - timedelta(minutes=older_than_minutes)
    with ctx.db.session() as s:
        stale = s.scalars(select(EmailOutbox).where(EmailOutbox.status == "SENDING",
                                                    EmailOutbox.sending_started_at < cutoff)).all()
        ids = [r.id for r in stale]
    for oid in ids:
        try:
            sent = ctx.mail.was_sent(ctx_rfc(ctx, oid))
        except Exception as e:
            log.warning("Could not verify stale outbox %s yet: %s", oid, e)
            continue
        with ctx.db.session() as s:
            row = s.get(EmailOutbox, oid)
            if sent:
                log.warning("Outbox %s was already delivered before a restart - marking SENT (no resend)", oid)
                _mark_sent(s, ctx, row, provider_message_id=row.provider_message_id or "recovered", thread_id=None)
            else:
                row.status = "PENDING"
                row.next_attempt_at = utcnow()
                log.warning("Outbox %s was not delivered before restart - re-queued", oid)


def ctx_rfc(ctx: AppContext, oid: str) -> str:
    with ctx.db.session() as s:
        return s.get(EmailOutbox, oid).rfc822_message_id


def _group_key(row: EmailOutbox) -> tuple[str, str, str]:
    cid = row.candidate_id or (f"app:{row.application_id}" if row.application_id else f"row:{row.id}")
    scope = (
        "CANDIDATE" if row.category in CANDIDATE_CATEGORIES
        else ("RECRUITER" if row.category in RECRUITER_CATEGORIES else f"cat:{row.category}")
    )
    return (cid, row.to_addr, scope)


def _validate_outbox_row(s: Session, ctx: AppContext, row: EmailOutbox, app: Application | None) -> str | None:
    st = ctx.settings
    block = None
    if row.category in CANDIDATE_CATEGORIES and app is not None:
        if row.to_addr != app.reply_to_addr:
            block = "recipient no longer matches application record"
        elif app.state == AppState.WITHDRAWN.value and row.template_key != "withdrawal_ack":
            block = "application withdrawn before sending"
    if row.on_sent_action == "MARK_SHORTLIST_SENT" and app and app.state != AppState.SHORTLIST_APPROVED.value:
        block = block or f"application state is {app.state}, expected SHORTLIST_APPROVED"
    if row.on_sent_action == "MARK_REJECTION_SENT" and app and app.state != AppState.REJECTION_APPROVED.value:
        block = block or f"application state is {app.state}, expected REJECTION_APPROVED"
    hook = PRE_SEND_HOOKS.get((row.on_sent_action or "").split(":", 1)[0])
    if not block and hook is not None:
        block = hook(s, ctx, row)
    if block:
        row.status = "CANCELLED"
        row.last_error = block
        log.warning("Outbox %s cancelled: %s", row.id, block)
        audit(s, "communication", "send_cancelled", "SKIPPED", application_id=row.application_id,
              detail={"outbox_id": row.id, "reason": block})
        return "CANCELLED"
    if (
        st.mode == Mode.TEST
        and st.test_recipient_allowlist
        and "*" not in st.test_recipient_allowlist
        and row.to_addr not in st.test_recipient_allowlist
    ):
        row.status = "BLOCKED"
        row.last_error = "TEST mode: recipient not in TEST_RECIPIENT_ALLOWLIST"
        emit_activity("EMAIL", f"Outbox Blocked ({row.template_key} -> {row.to_addr})", "BLOCKED",
                      level="WARNING", app_id=row.application_id or "-")
        return "BLOCKED"
    return None


def _load_attachments(ctx: AppContext, row: EmailOutbox):
    from pathlib import Path
    from app.domain.schemas import RawAttachment
    st = ctx.settings
    raw_atts: list[RawAttachment] = []
    for item in (row.attachment_paths or []):
        p = Path(item.get("path", ""))
        if not p.is_absolute():
            p = st.local_storage_dir / p
        data = p.read_bytes() if p.exists() else None
        if data is None and item.get("storage_key"):
            data = ctx.storage.get(item["storage_key"])  # private object storage (e.g. Supabase)
        if data is not None:
            raw_atts.append(RawAttachment(
                filename=item.get("filename") or p.name,
                declared_mime=item.get("mime") or "application/pdf",
                data=data,
            ))
    return raw_atts


def dispatch_outbox(ctx: AppContext, limit: int = 20) -> int:
    with ctx.db.session() as s:
        reason = outbound_blocked_reason(s, ctx)
        if reason:
            if ctx.flags.get("outbound_block_logged") != reason:
                pending = s.scalar(select(func.count()).select_from(EmailOutbox).where(EmailOutbox.status == "PENDING"))
                log.warning("Outbound email held: %s (%d pending)", reason, pending)
                ctx.flags["outbound_block_logged"] = reason
            return 0
        ctx.flags.pop("outbound_block_logged", None)
        due = s.scalars(select(EmailOutbox.id).where(EmailOutbox.status == "PENDING",
                                                     EmailOutbox.next_attempt_at <= utcnow())
                        .order_by(EmailOutbox.created_at, EmailOutbox.id).limit(limit)).all()
    sent = 0
    for oid in due:
        if _dispatch_one(ctx, oid):
            sent += 1
        if not ctx.mail_auth_ok:
            break
    return sent


def _dispatch_group(ctx: AppContext, oids: list[str]) -> int:
    if len(oids) == 1:
        return 1 if _dispatch_one(ctx, oids[0]) else 0
    import hashlib
    st = ctx.settings
    valid_ids: list[str] = []
    first_app_id: str | None = None
    first_cid: str = ""
    out: OutgoingEmail | None = None
    with ctx.db.session() as s:
        valid_rows: list[EmailOutbox] = []
        for oid in oids:
            claimed = s.execute(update(EmailOutbox).where(EmailOutbox.id == oid, EmailOutbox.status == "PENDING")
                                .values(status="SENDING", sending_started_at=utcnow(),
                                        attempts=EmailOutbox.attempts + 1)).rowcount
            if claimed != 1:
                continue
            row = s.get(EmailOutbox, oid)
            app = s.get(Application, row.application_id) if row.application_id else None
            if _validate_outbox_row(s, ctx, row, app) is None:
                valid_rows.append(row)
        if not valid_rows:
            return 0
        valid_ids = [r.id for r in valid_rows]
        first_row = valid_rows[0]
        first_app_id = first_row.application_id
        first_cid = first_row.correlation_id or first_row.id
        if first_row.email_thread_id and not first_row.thread_id:
            eth = s.get(EmailThread, first_row.email_thread_id)
            if eth and eth.provider_thread_id:
                first_row.thread_id = eth.provider_thread_id
        if len(valid_rows) == 1:
            out = OutgoingEmail(
                to_addr=first_row.to_addr, subject=first_row.subject, body_text=first_row.body_text,
                body_html=render_email_html(
                    first_row.body_text, subject=first_row.subject,
                    template_key=first_row.template_key, company_name=st.company_name,
                ), rfc822_message_id=first_row.rfc822_message_id,
                thread_id=first_row.thread_id, in_reply_to=first_row.in_reply_to,
                references=first_row.references, outbox_id=first_row.id,
                attachments=_load_attachments(ctx, first_row),
            )
        else:
            seen_att: set[tuple[str, str]] = set()
            merged_atts = []
            text_sections: list[str] = []
            for idx, r in enumerate(valid_rows, 1):
                for att in _load_attachments(ctx, r):
                    key = (att.filename, hashlib.sha256(att.data).hexdigest())
                    if key not in seen_att:
                        seen_att.add(key)
                        merged_atts.append(att)
                text_sections.append(f"--- Update {idx}: {r.subject} ---\n{r.body_text.strip()}")
            merged_text = "\n\n".join(text_sections) + "\n"
            subj = first_row.subject if st.email_thread_unify_subject else (
                f"{first_row.subject} (+{len(valid_rows) - 1} updates)"[:250]
            )
            out = OutgoingEmail(
                to_addr=first_row.to_addr,
                subject=subj,
                body_text=merged_text,
                body_html=render_email_html(
                    merged_text, subject=subj, template_key=first_row.template_key, company_name=st.company_name,
                ),
                rfc822_message_id=valid_rows[-1].rfc822_message_id,
                thread_id=first_row.thread_id,
                in_reply_to=first_row.in_reply_to,
                references=first_row.references,
                outbox_id=first_row.id,
                attachments=merged_atts,
            )
    with log_context(correlation_id=first_cid, application_id=first_app_id):
        try:
            result = ctx.mail.send(out)
        except MailAuthError as e:
            ctx.mail_auth_ok = False
            with ctx.db.session() as s:
                for oid in valid_ids:
                    r = s.get(EmailOutbox, oid)
                    r.status, r.attempts, r.last_error = "PENDING", max(0, r.attempts - 1), f"auth: {e}"
            log.error("Send paused - mail authentication required: %s", e)
            return 0
        except MailPermanentError as e:
            with ctx.db.session() as s:
                for oid in valid_ids:
                    r = s.get(EmailOutbox, oid)
                    r.status, r.last_error = "DEAD", f"permanent: {e}"[:1000]
                    record_event(s, "EMAIL_DELIVERY_FAILED", application_id=r.application_id,
                                 payload={"outbox_id": oid, "template": r.template_key, "permanent": True})
                    _run_dead_hooks(s, ctx, r, True)
                    if r.category not in RECOVERY_OWNED_CATEGORIES:
                        operator_alert(s, ctx, f"Email rejected by provider ({r.template_key})",
                                       f"Outbox {oid}: {e}", key=f"dead:{oid}")
            return 0
        except Exception as e:
            with ctx.db.session() as s:
                for oid in valid_ids:
                    r = s.get(EmailOutbox, oid)
                    r.last_error = f"{type(e).__name__}: {e}"[:1000]
                    if r.attempts >= r.max_attempts:
                        r.status = "DEAD"
                        record_event(s, "EMAIL_DELIVERY_FAILED", application_id=r.application_id,
                                     payload={"outbox_id": oid, "template": r.template_key, "attempts": r.attempts})
                        _run_dead_hooks(s, ctx, r, False)
                    else:
                        delay = backoff_seconds(r.attempts, base=30)
                        r.status = "PENDING"
                        r.next_attempt_at = utcnow() + timedelta(seconds=delay)
            return 0
        with ctx.db.session() as s:
            for oid in valid_ids:
                r = s.get(EmailOutbox, oid)
                _mark_sent(
                    s, ctx, r,
                    provider_message_id=result.provider_message_id,
                    thread_id=result.thread_id,
                    actual_rfc822_message_id=result.rfc822_message_id,
                )
        return len(valid_ids)


def _dispatch_one(ctx: AppContext, oid: str) -> bool:
    st = ctx.settings
    with ctx.db.session() as s:
        claimed = s.execute(update(EmailOutbox).where(EmailOutbox.id == oid, EmailOutbox.status == "PENDING")
                            .values(status="SENDING", sending_started_at=utcnow(),
                                    attempts=EmailOutbox.attempts + 1)).rowcount
        if claimed != 1:
            return False
        row = s.get(EmailOutbox, oid)
        app = s.get(Application, row.application_id) if row.application_id else None
        with log_context(correlation_id=row.correlation_id or None, application_id=row.application_id):
            # Re-validate at send time: state may have changed since queuing.
            block = None
            if row.category in CANDIDATE_CATEGORIES and app is not None:
                if row.to_addr != app.reply_to_addr:
                    block = "recipient no longer matches application record"
                elif app.state == AppState.WITHDRAWN.value and row.template_key != "withdrawal_ack":
                    block = "application withdrawn before sending"
            if row.on_sent_action == "MARK_SHORTLIST_SENT" and app and app.state != AppState.SHORTLIST_APPROVED.value:
                block = block or f"application state is {app.state}, expected SHORTLIST_APPROVED"
            if row.on_sent_action == "MARK_REJECTION_SENT" and app and app.state != AppState.REJECTION_APPROVED.value:
                block = block or f"application state is {app.state}, expected REJECTION_APPROVED"
            hook = PRE_SEND_HOOKS.get((row.on_sent_action or "").split(":", 1)[0])
            if not block and hook is not None:
                block = hook(s, ctx, row)
            if block:
                row.status = "CANCELLED"
                row.last_error = block
                log.warning("Outbox %s cancelled: %s", oid, block)
                audit(s, "communication", "send_cancelled", "SKIPPED", application_id=row.application_id,
                      detail={"outbox_id": oid, "reason": block})
                return False
            if (
                st.mode == Mode.TEST
                and st.test_recipient_allowlist
                and "*" not in st.test_recipient_allowlist
                and row.to_addr not in st.test_recipient_allowlist
            ):
                row.status = "BLOCKED"
                row.last_error = "TEST mode: recipient not in TEST_RECIPIENT_ALLOWLIST"
                emit_activity("EMAIL", f"Outbox Blocked ({row.template_key} -> {row.to_addr})", "BLOCKED",
                              level="WARNING", app_id=row.application_id or "-")
                return False
            from pathlib import Path
            from app.domain.schemas import RawAttachment
            raw_atts: list[RawAttachment] = []
            for item in (row.attachment_paths or []):
                raw_path = str(item.get("path") or "").strip()
                p = Path(raw_path) if raw_path else None
                if p is not None and not p.is_absolute():
                    p = st.local_storage_dir / p
                data = p.read_bytes() if (p is not None and p.is_file()) else None
                if data is None and item.get("storage_key"):
                    data = ctx.storage.get(item["storage_key"])  # private object storage (e.g. Supabase)
                if data is not None:
                    raw_atts.append(RawAttachment(
                        filename=item.get("filename") or (p.name if p is not None else "attachment.pdf"),
                        declared_mime=item.get("mime") or item.get("mime_type") or "application/pdf",
                        data=data,
                    ))
            if row.email_thread_id and not row.thread_id:
                eth = s.get(EmailThread, row.email_thread_id)
                if eth and eth.provider_thread_id:
                    row.thread_id = eth.provider_thread_id
            # HTML is always derived from the plain text, also for rows queued outside enqueue_email.
            out = OutgoingEmail(to_addr=row.to_addr, subject=row.subject, body_text=row.body_text,
                                body_html=render_email_html(
                                    row.body_text, subject=row.subject,
                                    template_key=row.template_key, company_name=st.company_name,
                                ),
                                rfc822_message_id=row.rfc822_message_id, thread_id=row.thread_id,
                                in_reply_to=row.in_reply_to, references=row.references, outbox_id=row.id,
                                attachments=raw_atts)
    # ---- provider call happens OUTSIDE the DB transaction
    with log_context(correlation_id=out.outbox_id, application_id=row.application_id):
        try:
            result = ctx.mail.send(out)
        except MailAuthError as e:
            ctx.mail_auth_ok = False
            with ctx.db.session() as s:
                r = s.get(EmailOutbox, oid)
                r.status, r.attempts, r.last_error = "PENDING", max(0, r.attempts - 1), f"auth: {e}"
            log.error("Send paused - mail authentication required: %s", e)
            return False
        except MailPermanentError as e:
            with ctx.db.session() as s:
                r = s.get(EmailOutbox, oid)
                r.status, r.last_error = "DEAD", f"permanent: {e}"[:1000]
                record_event(s, "EMAIL_DELIVERY_FAILED", application_id=r.application_id,
                             payload={"outbox_id": oid, "template": r.template_key, "permanent": True})
                _run_dead_hooks(s, ctx, r, True)
                if r.category not in RECOVERY_OWNED_CATEGORIES:  # Phase 4: the Recovery Agent escalates these
                    operator_alert(s, ctx, f"Email rejected by provider ({r.template_key})",
                                   f"Outbox {oid}: {e}", key=f"dead:{oid}")
            emit_activity("EMAIL", f"Email rejected permanently ({r.template_key}): {str(e)[:80]}", "FAILED",
                          level="ERROR", app_id=r.application_id or "-")
            return False
        except Exception as e:
            with ctx.db.session() as s:
                r = s.get(EmailOutbox, oid)
                r.last_error = f"{type(e).__name__}: {e}"[:1000]
                if r.attempts >= r.max_attempts:
                    r.status = "DEAD"
                    record_event(s, "EMAIL_DELIVERY_FAILED", application_id=r.application_id,
                                 payload={"outbox_id": oid, "template": r.template_key, "attempts": r.attempts})
                    _run_dead_hooks(s, ctx, r, False)
                    if r.category not in RECOVERY_OWNED_CATEGORIES:  # Phase 4: the Recovery Agent escalates these
                        operator_alert(s, ctx, f"Email delivery failed permanently ({r.template_key})",
                                       f"Outbox {oid} to application {r.application_id} failed {r.attempts} times: "
                                       f"{r.last_error}", key=f"dead:{oid}")
                    emit_activity("EMAIL", f"Email Failed Permanently ({r.template_key}): {r.last_error[:80]}", "FAILED",
                                  level="ERROR", app_id=r.application_id or "-")
                else:
                    delay = backoff_seconds(r.attempts, base=30)
                    r.status = "PENDING"
                    r.next_attempt_at = utcnow() + timedelta(seconds=delay)
                    emit_activity("EMAIL", f"Email Send Failed (retry {r.attempts}/{r.max_attempts})", "FAILED",
                                  level="WARNING", app_id=r.application_id or "-")
            return False
        with ctx.db.session() as s:
            r = s.get(EmailOutbox, oid)
            _mark_sent(
                s, ctx, r,
                provider_message_id=result.provider_message_id,
                thread_id=result.thread_id,
                actual_rfc822_message_id=result.rfc822_message_id,
            )
        return True


def _mark_sent(
    s: Session,
    ctx: AppContext,
    r: EmailOutbox,
    provider_message_id: str,
    thread_id: str | None,
    actual_rfc822_message_id: str | None = None,
) -> None:
    if r.status == "SENT":
        return
    r.status = "SENT"
    r.sent_at = utcnow()
    r.provider_message_id = provider_message_id
    old_mid = r.rfc822_message_id
    if actual_rfc822_message_id and actual_rfc822_message_id != old_mid:
        r.rfc822_message_id = actual_rfc822_message_id
    thread = thread_id or r.thread_id
    if thread and not r.thread_id:
        r.thread_id = thread
    if r.email_thread_id:
        eth = s.get(EmailThread, r.email_thread_id)
        if eth is not None:
            if thread and not eth.provider_thread_id:
                eth.provider_thread_id = thread
            if actual_rfc822_message_id and actual_rfc822_message_id != old_mid:
                if eth.root_message_id == old_mid or not eth.root_message_id:
                    eth.root_message_id = actual_rfc822_message_id
                if eth.last_message_id == old_mid:
                    eth.last_message_id = actual_rfc822_message_id
                if eth.references and old_mid in eth.references:
                    eth.references = eth.references.replace(old_mid, actual_rfc822_message_id)
                # Update any still-pending outbox rows in the same thread that queued against old_mid
                pending_siblings = s.scalars(
                    select(EmailOutbox).where(
                        EmailOutbox.email_thread_id == eth.id,
                        EmailOutbox.status == "PENDING",
                        EmailOutbox.id != r.id,
                    )
                ).all()
                for sib in pending_siblings:
                    if thread and not sib.thread_id:
                        sib.thread_id = thread
                    if sib.in_reply_to == old_mid:
                        sib.in_reply_to = actual_rfc822_message_id
                    if sib.references and old_mid in sib.references:
                        sib.references = sib.references.replace(old_mid, actual_rfc822_message_id)
    em = EmailMessage(direction="OUT", provider_message_id=f"out:{provider_message_id}:{r.id}",
                      rfc822_message_id=r.rfc822_message_id, thread_id=thread, in_reply_to=r.in_reply_to,
                      references=r.references, from_addr=ctx.settings.mailbox, to_addrs=[r.to_addr],
                      subject=r.subject, body_text=r.body_text, processing_status="SENT",
                      application_id=r.application_id, approval_request_id=r.approval_request_id,
                      correlation_id=r.correlation_id)
    s.add(em)
    s.flush()
    if r.application_id:
        conv = s.scalar(select(ConversationContext).where(ConversationContext.application_id == r.application_id))
        if conv:
            conv.last_outbound_email_id = em.id
            conv.summary = (conv.summary or []) + [f"{utcnow():%Y-%m-%d %H:%M} OUT {r.template_key}"]
    log.info("Email SENT: '%s' to %s (%s)", r.template_key, r.to_addr, r.id)
    audit(s, "communication", f"sent:{r.template_key}", application_id=r.application_id, detail={"outbox_id": r.id})
    app = s.get(Application, r.application_id) if r.application_id else None
    if r.on_sent_action == "MARK_SHORTLIST_SENT" and app:
        transition(s, app, AppState.SHORTLISTED_AWAITING_SCHEDULING, reason="shortlist email delivered",
                   event_type="CANDIDATE_SHORTLIST_EMAIL_SENT", payload={"outbox_id": r.id})
        emit_activity("EMAIL", f"Shortlist Email Sent -> {r.to_addr}", "SENT",
                      level="SUCCESS", app_id=app.id)
        publish_status(stage="Shortlist Email Sent", message=f"Shortlist email delivered to {r.to_addr}",
                       level="SUCCESS", application_id=app.id, status="Shortlist Email Sent")
        if "AFTER_SHORTLIST" in ON_SENT_HOOKS:  # Phase 2: start the Scheduling Agent
            ON_SENT_HOOKS["AFTER_SHORTLIST"](s, ctx, app)
    elif r.on_sent_action == "MARK_REJECTION_SENT" and app:
        transition(s, app, AppState.REJECTED, reason="not-proceeding email delivered",
                   event_type="CANDIDATE_REJECTION_EMAIL_SENT", payload={"outbox_id": r.id})
        emit_activity("EMAIL", f"Candidate Rejection Email Sent -> {r.to_addr}", "SENT",
                      level="SUCCESS", app_id=app.id)
        publish_status(stage="Candidate Rejection Email Sent", message=f"Rejection email delivered to {r.to_addr}",
                       level="SUCCESS", application_id=app.id, status="Rejected")
    elif r.on_sent_action == "MARK_APPROVAL_SENT":
        record_event(s, "APPROVAL_REQUEST_EMAIL_SENT", application=app,
                     payload={"approval_request_id": r.approval_request_id, "reviewer": r.to_addr})
        emit_activity("APPROVAL", f"Approver Email Sent -> {r.to_addr}", "SENT",
                      level="INFO", app_id=r.application_id or "-")
        publish_status(stage="Approver Email Sent", message=f"Approval request sent to {r.to_addr}",
                       level="INFO", application_id=r.application_id, status="Pending Approval")
    elif r.on_sent_action and r.on_sent_action.split(":", 1)[0] in ON_SENT_HOOKS:
        ON_SENT_HOOKS[r.on_sent_action.split(":", 1)[0]](s, ctx, r)
