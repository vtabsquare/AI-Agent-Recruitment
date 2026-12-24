"""Phase 1 agent handlers. Each handler runs inside ONE database transaction together with the
state transition, events and outbox rows it produces, so a crash never leaves half-done work.
Every handler first checks the current state, so re-running a task is always safe (idempotent).
"""
from __future__ import annotations

import hashlib
import re
import uuid
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents import intent as intent_mod
from app.agents.communication import enqueue_email, operator_alert, safe_name
from app.agents.job_agent import match_job, open_roles_text, requirements_for
from app.agents.screening import criteria_table, screen
from app.context import AppContext
from app.db.models import (
    AgentTask, Application, ApprovalRequest, Candidate, CandidateDocument, ConversationContext, EmailAttachment,
    EmailMessage, EmailOutbox, JobOpening, ScreeningResult, new_id, utcnow,
)
from app.documents.processing import (
    ALLOWED_EXT, detect_type, extract_text, resume_likelihood, validate_attachment,
)
from app.documents.profile import detect_injection, extract_profile, norm
from app.domain.schemas import CandidateProfile, Decision, EmailIntent, InboundEmail, ScreeningReport
from app.domain.states import ACTIVE_STATES, PUBLIC_STATUS, TERMINAL_STATES, AppState
from app.integrations.mail_base import MailAuthError, MailPermanentError, MailTransientError
from app.integrations.storage import object_key
from app.logging_setup import emit_activity, get_logger, log_context
from app.services.approvals import (
    parse_admin_reply, sender_authenticated, sign_action_token, sign_review_token, sign_token, split_reply,
    token_hash, verify_token,
)
from app.services.events_bus import publish_status, unified_status
from app.services.settings_store import get_state, set_state
from app.services.workflow import audit, enqueue_task, record_event, transition

log = get_logger("pipeline")
S = AppState
DANGEROUS = intent_mod.DANGEROUS_EXT

FRIENDLY_ERRORS = [
    ("PASSWORD_PROTECTED", "the file is password-protected"),
    ("FILE_TOO_LARGE", "the file is larger than the allowed size"),
    ("TOO_MANY_PAGES", "the document has too many pages"),
    ("UNSUPPORTED_FILE_TYPE", "this file type is not accepted (please use PDF, DOC or DOCX)"),
    ("EXTENSION_MISMATCH", "the file content does not match its extension"),
    ("FILE_SIGNATURE_MISMATCH", "the file is not a valid PDF, DOC or DOCX document"),
    ("CORRUPT", "the file appears to be damaged and could not be opened"),
    ("EMPTY_FILE", "the file is empty"),
    ("UNREADABLE", "we could not read any text (it may be a scanned image)"),
    ("MACROS", "documents containing macros are not accepted"),
    ("ACTIVE_CONTENT", "the file contains active content that we cannot accept"),
    ("MALWARE", "the file failed our security check"),
    ("NOT_A_RESUME", "it does not look like a resume/CV"),
]


def friendly(errors: list[str]) -> str:
    for code, text in FRIENDLY_ERRORS:
        if any(e.startswith(code) or code in e for e in errors):
            return text
    return "the file could not be processed"


# =============================================================================== ingestion
def ingest_mailbox(ctx: AppContext, reconcile: bool = False) -> int:
    with ctx.db.session() as s:
        cp = get_state(s, "mail_checkpoint")
    try:
        ids, new_cp = ctx.mail.fetch_new(cp)
        if reconcile:
            ids = list(dict.fromkeys(ids + ctx.mail.reconcile()))
    except MailAuthError as e:
        if ctx.mail_auth_ok or not ctx.flags.get("auth_alerted"):
            log.error("MAIL AUTH REQUIRED - processing paused safely: %s", e)
            log.error(">>> Fix: run `python run.py --auth` (the agent resumes automatically from its checkpoint)")
            ctx.flags["auth_alerted"] = True
            with ctx.db.session() as s:
                set_state(s, "mail_auth", {"status": "AUTH_REQUIRED", "error": str(e)[:300], "at": str(utcnow())})
        ctx.mail_auth_ok = False
        return 0
    except MailTransientError as e:
        log.warning("Mailbox poll failed (will retry): %s", e)
        return 0
    if not ctx.mail_auth_ok:
        log.info("Mail authentication restored - resuming from checkpoint")
        with ctx.db.session() as s:
            set_state(s, "mail_auth", {"status": "OK", "at": str(utcnow())})
    ctx.mail_auth_ok = True
    ctx.flags.pop("auth_alerted", None)
    stored = 0
    skipped_unrelated = 0
    unique_ids = list(dict.fromkeys(ids))
    if unique_ids:
        with ctx.db.session() as s:
            existing_ids = set(
                s.scalars(select(EmailMessage.provider_message_id).where(EmailMessage.provider_message_id.in_(unique_ids))).all()
            )
    else:
        existing_ids = set()
    for mid in unique_ids:
        if mid in existing_ids:
            continue
        try:
            if not ctx.mail.should_fetch(mid):
                skipped_unrelated += 1
                continue
            em = ctx.mail.get_message(mid)
        except MailPermanentError as e:
            log.info("Skipping permanently missing message %s: %s", mid, e)
            continue
        except (MailAuthError, MailTransientError) as e:
            err_s = str(e)
            if isinstance(e, MailTransientError) and (
                "Gmail API error 404" in err_s or "Requested entity was not found" in err_s
            ):
                log.info("Message %s no longer exists in mailbox (404); skipping and advancing checkpoint", mid)
                continue
            log.warning("Could not fetch message %s (%s); checkpoint not advanced", mid, e)
            return stored
        if store_inbound(ctx, em):
            stored += 1
    if skipped_unrelated:
        emit_activity("EMAIL", f"Unrelated email skipped ({skipped_unrelated})", "SKIPPED", level="INFO")
    with ctx.db.session() as s:
        set_state(s, "mail_checkpoint", new_cp)
    return stored


def _resolve_thread(s: Session, em: InboundEmail) -> str:
    if em.thread_id:
        return em.thread_id
    for ref in re.findall(r"<[^>]+>", f"{em.in_reply_to} {em.references}"):
        t = s.scalar(select(EmailMessage.thread_id).where(EmailMessage.rfc822_message_id == ref))
        if t:
            return t
    return "thr-" + hashlib.sha256((em.rfc822_message_id or em.provider_message_id).encode()).hexdigest()[:16]


def store_inbound(ctx: AppContext, em: InboundEmail) -> bool:
    corr = uuid.uuid4().hex[:16]
    with log_context(correlation_id=corr):
        try:
            with ctx.db.session() as s:
                row = EmailMessage(
                    direction="IN", provider_message_id=em.provider_message_id,
                    rfc822_message_id=em.rfc822_message_id, thread_id=_resolve_thread(s, em),
                    in_reply_to=em.in_reply_to, references=em.references[-1900:], from_addr=em.from_addr,
                    from_name=em.from_name[:300], to_addrs=em.to_addrs + em.cc_addrs, subject=em.subject[:1000],
                    body_text=em.body_text[:100000], received_at=em.received_at, auth_results=em.auth_results[:4000],
                    headers={"auto_submitted": em.auto_submitted, "precedence": em.precedence,
                             "list_id": em.list_id, "labels": em.labels},
                    correlation_id=corr,
                )
                s.add(row)
                s.flush()
                limit = ctx.settings.max_attachments_per_email
                for i, att in enumerate(em.attachments):
                    sha = hashlib.sha256(att.data).hexdigest()
                    name = att.filename.replace("\\", "/").split("/")[-1][:255]
                    storage_path = ""
                    too_big = len(att.data) > ctx.settings.max_attachment_mb * 1024 * 1024
                    if i < limit and not too_big and not name.lower().endswith(DANGEROUS) and att.data:
                        dt = detect_type(att.data)
                        storage_path = ctx.storage.put(object_key(sha, dt if dt in ALLOWED_EXT else "bin"), att.data,
                                                       "application/octet-stream")
                    s.add(EmailAttachment(id=new_id("ATT"), email_message_id=row.id, original_filename=name,
                                          declared_mime=att.declared_mime[:255], size_bytes=len(att.data),
                                          sha256=sha, storage_path=storage_path))
                enqueue_task(s, "PROCESS_INBOUND_EMAIL", {"email_id": row.id},
                             idempotency_key=f"inbound:{em.provider_message_id}",
                             max_attempts=ctx.settings.task_max_attempts)
                has_resume_doc = any(
                    a.filename.lower().endswith((".pdf", ".doc", ".docx")) for a in em.attachments
                )
                if has_resume_doc:
                    emit_activity("EMAIL", "Candidate application detected", "SUCCESS",
                                  level="INFO", candidate=em.from_name or "Candidate")
                    publish_status(stage="Candidate application detected", message="Candidate email queued for validation",
                                   level="INFO", candidate_name=em.from_name or "Candidate")
            return True
        except IntegrityError:
            log.info("Duplicate message %s ignored", em.provider_message_id)
            return False


# =============================================================================== routing
def _linked_application(s: Session, em: EmailMessage) -> Application | None:
    app_id = s.scalar(select(EmailMessage.application_id).where(
        EmailMessage.thread_id == em.thread_id, EmailMessage.application_id.is_not(None), EmailMessage.id != em.id)
        .order_by(EmailMessage.id.desc()))
    if not app_id:
        for ref in re.findall(r"<[^>]+>", f"{em.in_reply_to} {em.references}"):
            app_id = s.scalar(select(EmailMessage.application_id).where(
                EmailMessage.rfc822_message_id == ref, EmailMessage.application_id.is_not(None)))
            if app_id:
                break
    if not app_id:
        return None
    app = s.get(Application, app_id)
    # Only the application's own contact address may act within its thread.
    if app and app.reply_to_addr and app.reply_to_addr == em.from_addr:
        return app
    return None


def _is_website_brevo_relay(sender: str) -> bool:
    s = (sender or "").strip().lower()
    return s.endswith(("@brevosend.com", "@brevo.com")) or ".brevosend.com" in s or ".brevo.com" in s


def _extract_website_application_fields(em: EmailMessage) -> dict[str, str]:
    """Parse candidate fields from website career application emails (e.g. sent via Brevo)."""
    body = em.body_text or ""
    if not (_is_website_brevo_relay(em.from_addr) or re.search(r"(?im)^\s*new career application\b", body)):
        return {}
    out: dict[str, str] = {}
    m_email = re.search(
        r"(?im)^\s*email\s*(?:[:\-]\s*|\s+)([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})\b",
        body,
    )
    if m_email:
        out["email"] = m_email.group(1).strip().lower()
    m_name = re.search(r"(?im)^\s*candidate(?:\s+name)?\s*[:\-]\s*(.+)$", body)
    if m_name:
        val = m_name.group(1).strip()
        if val and val.lower() not in ("not provided", "n/a", "-"):
            out["name"] = val
    m_role = re.search(r"(?im)^\s*(?:role|position|applied role)\s*[:\-]\s*(.+)$", body)
    if m_role:
        val = m_role.group(1).strip()
        if val:
            out["role"] = val
    m_phone = re.search(r"(?im)^\s*phone\s*[:\-]\s*(.+)$", body)
    if m_phone:
        val = m_phone.group(1).strip()
        if val and val.lower() not in ("not provided", "n/a", "-"):
            out["phone"] = val
    return out


def handle_inbound(ctx: AppContext, s: Session, task: AgentTask) -> None:
    em = s.get(EmailMessage, task.payload["email_id"])
    if em is None or em.processing_status != "NEW":
        return
    atts = s.scalars(select(EmailAttachment).where(EmailAttachment.email_message_id == em.id)).all()
    web_fields = _extract_website_application_fields(em)
    from app.agents.communication import trusted_recruiter_addresses
    recruiter_addrs = trusted_recruiter_addresses(ctx)
    web_cand_email = web_fields.get("email", "")
    if web_cand_email and (web_cand_email in recruiter_addrs or _is_website_brevo_relay(web_cand_email)):
        web_cand_email = ""
    linked = None if web_cand_email else _linked_application(s, em)
    lookup_email = web_cand_email or em.from_addr
    known = s.scalar(select(Candidate).where(Candidate.email == lookup_email))
    is_forwarder = (em.from_addr in ctx.settings.forwarder_allowlist) or (em.from_addr in recruiter_addrs)

    # Phase 2: scheduling replies (admin availability, candidate slot answers, scheduling commands) are
    # handled by the Scheduling Agent before Phase 1 intent classification.
    # Phase 4: evaluation decision replies, onboarding replies/bounces (Follow-up Agent) are routed first.
    # Company policy replies ("YES, I AM INTERESTED" / "NO, I AM NOT INTERESTED") come before those: they are
    # applied only for a candidate with a pending policy request and a strict sender + thread/Application ID match.
    from app.agents.policy_acceptance import route_policy_reply
    if route_policy_reply(ctx, s, em, atts):
        return

    from app.agents.followup import route_onboarding_inbound
    if route_onboarding_inbound(ctx, s, em, atts):
        return

    from app.scheduling.agent import route_inbound
    if route_inbound(ctx, s, em, atts):
        return

    # Pre-AI check: if email has attachments but none look like a resume (and not from an approver/linked thread),
    # skip before calling Gemini or creating candidate records.
    if atts and linked is None and not is_forwarder and em.from_addr not in ctx.settings.approver_allowlist:
        has_any_resume = False
        for a in atts:
            if a.storage_path and a.original_filename.lower().endswith((".pdf", ".doc", ".docx")):
                data = ctx.storage.get(a.storage_path)
                vres = validate_attachment(a.original_filename, data, ctx.settings, ctx.scanner)
                if vres.valid:
                    ext = extract_text(vres.detected_type, data, ctx.settings, ctx.ocr)
                    if ext.quality != "NONE" and resume_likelihood(ext.text, a.original_filename) >= 0.4:
                        has_any_resume = True
                        break
        if not has_any_resume:
            em.processing_status = "SKIPPED_NON_RESUME"
            emit_activity("RESUME", "Unrelated email skipped (non-resume attachment)", "SKIPPED", level="INFO")
            return

    dec = intent_mod.classify(em, [a.original_filename for a in atts], settings=ctx.settings, llm=ctx.llm,
                              linked_application=linked is not None, known_candidate=known is not None,
                              is_forwarder=is_forwarder)
    em.intent = dec.intent.value if dec.intent else None
    em.intent_confidence = dec.confidence
    em.intent_reasons = dec.reasons
    if dec.intent in (EmailIntent.UNRELATED_EMAIL, EmailIntent.SPAM_OR_SUSPICIOUS):
        log.debug("Intent: %s (confidence %.2f) - %s", em.intent, dec.confidence, "; ".join(dec.reasons)[:200])
    else:
        log.info("Intent: %s (confidence %.2f) - %s", em.intent, dec.confidence, "; ".join(dec.reasons)[:200])
    if dec.manual_review:
        em.processing_status = "MANUAL_REVIEW"
        record_event(s, "EMAIL_MANUAL_REVIEW", application_id=linked.id if linked else None,
                     source="GMAIL", source_message_id=em.provider_message_id,
                     payload={"intent": em.intent, "confidence": dec.confidence, "reasons": dec.reasons})
        has_doc = any(a.original_filename.lower().endswith((".pdf", ".doc", ".docx")) for a in atts)
        if has_doc or linked is not None or em.from_addr in ctx.settings.approver_allowlist:
            operator_alert(s, ctx, "Email needs manual review",
                           f"Message could not be routed with confidence (intent={em.intent}, confidence={dec.confidence:.2f}).",
                           key=f"manual:{em.id}")
        else:
            emit_activity("RESUME", "Resume skipped: not a candidate resume email", "SKIPPED", level="INFO")
        return
    if linked:
        em.application_id = linked.id
        em.candidate_id = linked.candidate_id
    I = EmailIntent
    route = {
        I.NEW_APPLICATION: intake_new_application,
        I.RESUME_OR_DOCUMENT_SUBMISSION: handle_candidate_message,
        I.CANDIDATE_REPLY: handle_candidate_message,
        I.APPLICATION_STATUS_QUERY: handle_status_query,
        I.WITHDRAWAL_REQUEST: handle_withdrawal,
        I.JOB_ROLE_QUERY: handle_job_query,
        I.ADMIN_RECRUITMENT_INSTRUCTION: handle_admin_instruction,
        I.INTERVIEW_SCHEDULING_REPLY: handle_scheduling_reply,
    }.get(dec.intent)
    if route is None:
        em.processing_status = "IGNORED_SPAM" if dec.intent == I.SPAM_OR_SUSPICIOUS else "IGNORED"
        emit_activity("RESUME", "Resume skipped: unrelated message", "SKIPPED", level="DEBUG")
        return
    with log_context(application_id=linked.id if linked else None):
        route(ctx, s, em, linked, atts)
    if em.processing_status == "NEW":
        em.processing_status = "PROCESSED"


def _touch_conversation(s: Session, app: Application, em: EmailMessage, note: str) -> None:
    conv = s.scalar(select(ConversationContext).where(ConversationContext.application_id == app.id))
    if conv is None:
        conv = ConversationContext(application_id=app.id, thread_id=em.thread_id, summary=[])
        s.add(conv)
    conv.last_inbound_email_id = em.id
    conv.thread_id = em.thread_id
    conv.summary = (conv.summary or []) + [f"{utcnow():%Y-%m-%d %H:%M} IN {note}"]
    s.flush()


# =============================================================================== new application
def intake_new_application(ctx: AppContext, s: Session, em: EmailMessage, linked, atts) -> None:
    from app.agents.communication import trusted_recruiter_addresses
    recruiter_addrs = trusted_recruiter_addresses(ctx)
    forwarded = (em.from_addr in ctx.settings.forwarder_allowlist) or (em.from_addr in recruiter_addrs)
    web_fields = _extract_website_application_fields(em)
    web_cand_email = web_fields.get("email", "")
    if web_cand_email and (web_cand_email in recruiter_addrs or _is_website_brevo_relay(web_cand_email)):
        web_cand_email = ""
    cand_email = web_cand_email or ("" if forwarded else em.from_addr)
    candidate = None
    if cand_email:
        candidate = s.scalar(select(Candidate).where(Candidate.email == cand_email))
        cand_name = safe_name(web_fields.get("name")) if web_fields.get("name") else (
            safe_name(em.from_name) if (em.from_name and not web_cand_email) else None
        )
        if candidate is None:
            candidate = Candidate(
                id=new_id("CAN"),
                email=cand_email,
                full_name=cand_name,
                phone=web_fields.get("phone"),
                name_source="WEBSITE_FORM" if web_cand_email else "EMAIL_HEADER",
            )
            s.add(candidate)
            s.flush()
            log.info("Candidate created %s", candidate.id)
        else:
            if cand_name and not candidate.full_name:
                candidate.full_name = cand_name
            if web_fields.get("phone") and not candidate.phone:
                candidate.phone = web_fields["phone"]
        new_text, _ = split_reply(em.body_text)
        signals = [("subject", em.subject), ("body", new_text)]
        if web_fields.get("role"):
            signals.insert(0, ("website_role", web_fields["role"]))
        early = match_job(s, signals)
        if early.status == "MATCHED":
            existing = s.scalar(select(Application).where(
                Application.candidate_id == candidate.id, Application.job_id == early.job.id,
                Application.state.in_([st.value for st in ACTIVE_STATES])))
            if existing:
                log.info("Repeat application for same role -> attached to existing %s", existing.id)
                record_event(s, "APPLICATION_DUPLICATE_DETECTED", application=existing, source="GMAIL",
                             source_message_id=em.provider_message_id,
                             payload={"kind": "repeat_application_email", "email_id": em.id})
                em.application_id = existing.id
                em.candidate_id = candidate.id
                handle_candidate_message(ctx, s, em, existing, atts)
                return
    app = Application(
        id=new_id("APP"), candidate_id=candidate.id if candidate else None,
        job_hint=(web_fields.get("role") or em.subject)[:500],
        state=S.APPLICATION_RECEIVED.value,
        source="WEBSITE_BREVO" if web_cand_email else ("FORWARDED" if forwarded else "GMAIL"),
        source_message_id=em.provider_message_id, thread_id=em.thread_id,
        reply_to_addr=candidate.email if candidate else "",
    )
    s.add(app)
    s.flush()
    em.application_id = app.id
    em.candidate_id = app.candidate_id
    _touch_conversation(s, app, em, "NEW_APPLICATION")
    with log_context(application_id=app.id):
        record_event(s, "APPLICATION_RECEIVED", application=app, source="GMAIL",
                     source_message_id=em.provider_message_id, to_state=app.state,
                     payload={"email_id": em.id, "thread_id": em.thread_id, "forwarded": forwarded,
                              "attachments": len(atts)},
                     idempotency_key=f"app_received:{em.provider_message_id}")
        log.info("Application created %s (candidate %s)", app.id, app.candidate_id or "pending - forwarded")
        enqueue_task(s, "PROCESS_DOCUMENTS", {"application_id": app.id, "email_id": em.id},
                     idempotency_key=f"docs:{app.id}:{em.id}", application_id=app.id,
                     max_attempts=ctx.settings.task_max_attempts)


# =============================================================================== documents
def register_documents(ctx: AppContext, s: Session, app: Application, em: EmailMessage) -> dict:
    """Validate + extract each attachment of `em` into candidate_documents. Idempotent by hash."""
    atts = s.scalars(select(EmailAttachment).where(EmailAttachment.email_message_id == em.id)).all()
    out = {"new_valid": [], "invalid": [], "duplicates": [], "skipped": [], "total": len(atts)}
    for i, att in enumerate(atts):
        dup = s.scalar(select(CandidateDocument).where(CandidateDocument.application_id == app.id,
                                                       CandidateDocument.sha256 == att.sha256))
        if dup:
            out["duplicates"].append(dup)
            record_event(s, "APPLICATION_DUPLICATE_DETECTED", application=app,
                         payload={"kind": "repeated_attachment", "document_id": dup.id, "sha256": att.sha256[:12]})
            log.info("Repeated attachment '%s' (same content as %s) - not reprocessed", att.original_filename, dup.id)
            continue
        if i >= ctx.settings.max_attachments_per_email:
            out["skipped"].append(att.original_filename)
            continue
        if not att.storage_path:
            errors = ["FILE_TOO_LARGE" if att.size_bytes > ctx.settings.max_attachment_mb * 1048576
                      else "UNSUPPORTED_FILE_TYPE (blocked)"]
            data, vres = b"", None
        else:
            data = ctx.storage.get(att.storage_path)
            vres = validate_attachment(att.original_filename, data, ctx.settings, ctx.scanner)
            errors = list(vres.errors)
        doc = CandidateDocument(
            id=new_id("DOC"), application_id=app.id, candidate_id=app.candidate_id, attachment_id=att.id,
            original_filename=att.original_filename, detected_type=vres.detected_type if vres else "unknown",
            size_bytes=att.size_bytes, sha256=att.sha256, storage_path=att.storage_path,
            page_count=vres.page_count if vres else None, validation_status="INVALID",
            validation_errors=errors + (vres.warnings if vres else []),
            malware_scan=vres.malware_scan if vres else "NOT_SCANNED",
        )
        if not errors:
            ext = extract_text(vres.detected_type, data, ctx.settings, ctx.ocr)
            doc.text_source, doc.text_quality = ext.source, ext.quality
            doc.validation_errors = vres.warnings + ext.warnings
            if ext.quality == "NONE":
                doc.validation_errors = ["UNREADABLE (no extractable text)"] + doc.validation_errors
            else:
                doc.extracted_text = ext.text
                doc.resume_likelihood = resume_likelihood(ext.text, att.original_filename)
                if doc.resume_likelihood < 0.4:
                    doc.validation_errors = ["NOT_A_RESUME (low resume likelihood)"] + doc.validation_errors
                else:
                    doc.validation_status = "VALID"
        s.add(doc)
        s.flush()
        if doc.validation_status == "VALID":
            out["new_valid"].append(doc)
            log.info("Document VALID: '%s' %s, %s pages, text=%s/%s, resume-likelihood=%.2f",
                     att.original_filename, doc.detected_type.upper(), doc.page_count or "-", doc.text_source,
                     doc.text_quality, doc.resume_likelihood)
        else:
            out["invalid"].append(doc)
            log.warning("Document INVALID: '%s' -> %s", att.original_filename, "; ".join(doc.validation_errors)[:200])
    return out


def _contact_known(app: Application) -> bool:
    return bool(app.reply_to_addr)


def _cand_name(s: Session, app: Application) -> str:
    c = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    return safe_name(c.full_name if c else None)


def _job_title(s: Session, app: Application) -> str:
    j = s.get(JobOpening, app.job_id) if app.job_id else None
    return j.title if j else ""


def handle_documents(ctx: AppContext, s: Session, task: AgentTask) -> None:
    app = s.get(Application, task.payload["application_id"])
    em = s.get(EmailMessage, task.payload["email_id"])
    allowed = {S.APPLICATION_RECEIVED, S.DOCUMENTS_PENDING, S.DOCUMENTS_INVALID, S.CLARIFICATION_PENDING}
    if AppState(app.state) not in allowed:
        log.info("Documents task skipped: application is %s", app.state)
        return
    prev_state = AppState(app.state)
    transition(s, app, S.DOCUMENTS_PENDING, reason="documents received for validation",
               source_message_id=em.provider_message_id)
    res = register_documents(ctx, s, app, em)
    valid = sorted(res["new_valid"], key=lambda d: (d.resume_likelihood, d.text_quality == "GOOD"), reverse=True)
    st = ctx.settings
    vars_base = {"candidate_name": _cand_name(s, app), "application_ref": app.id, "max_mb": f"{st.max_attachment_mb:g}"}

    if valid:
        primary = valid[0]
        s.execute(update(CandidateDocument).where(CandidateDocument.application_id == app.id)
                  .values(is_primary_resume=False))
        primary.is_primary_resume = True
        app.primary_document_id = primary.id
        transition(s, app, S.DOCUMENTS_VALIDATED, reason=f"resume '{primary.original_filename}' validated",
                   event_type="DOCUMENTS_EXTRACTED",
                   payload={"primary_document_id": primary.id, "valid": [d.id for d in valid],
                            "invalid": [d.id for d in res["invalid"]], "text_source": primary.text_source})
        emit_activity("RESUME", f"Resume Validated: '{primary.original_filename}'", "SUCCESS",
                      level="SUCCESS", app_id=app.id, candidate=_cand_name(s, app))
        publish_status(stage="Resume Processing", message=f"Resume '{primary.original_filename}' validated",
                       level="SUCCESS", application_id=app.id, candidate_name=_cand_name(s, app),
                       status=unified_status(app.state))
        if st.send_acknowledgement and prev_state == S.APPLICATION_RECEIVED and _contact_known(app):
            enqueue_email(s, ctx, template_key="acknowledgement", to_addr=app.reply_to_addr,
                          variables={**vars_base, "job_suffix": ""}, idempotency_key=f"ack:{app.id}",
                          category="CANDIDATE_INFO", application=app)
        enqueue_task(s, "EXTRACT_PROFILE", {"application_id": app.id}, idempotency_key=f"profile:{app.id}:{primary.id}",
                     application_id=app.id, max_attempts=st.task_max_attempts)
        return

    if res["total"] == 0:
        record_event(s, "DOCUMENTS_INVALID", application=app, payload={"reason": "MISSING_RESUME"})
        log.warning("No resume attached - requesting one from the candidate")
        if _contact_known(app):
            enqueue_email(s, ctx, template_key="missing_resume", to_addr=app.reply_to_addr, variables=vars_base,
                          idempotency_key=f"missing:{app.id}:{em.id}", category="CANDIDATE_REQUEST", application=app)
        else:
            operator_alert(s, ctx, "Forwarded application without resume",
                           f"{app.id} was forwarded by {em.from_addr} without a resume.", key=f"fwdmissing:{app.id}")
        return  # stays DOCUMENTS_PENDING, waiting for a resume

    if res["duplicates"] and not res["invalid"] and not res["new_valid"]:
        prior_primary = [d for d in res["duplicates"] if d.validation_status == "VALID"]
        if prior_primary:
            app.primary_document_id = prior_primary[0].id
            transition(s, app, S.DOCUMENTS_VALIDATED, reason="previously validated resume re-sent",
                       event_type="DOCUMENTS_EXTRACTED")
            enqueue_task(s, "EXTRACT_PROFILE", {"application_id": app.id},
                         idempotency_key=f"profile:{app.id}:{prior_primary[0].id}:{em.id}", application_id=app.id)
            return
        transition(s, app, S.DOCUMENTS_INVALID, reason="same invalid document re-sent", event_type="DOCUMENTS_INVALID")
        return

    problems = "\n".join(f"- {d.original_filename}: {friendly(d.validation_errors)}" for d in res["invalid"])
    if res["skipped"]:
        problems += f"\n- {len(res['skipped'])} additional attachment(s) were not processed (limit per email)"
    emit_activity("RESUME", "Resume skipped: invalid or non-resume attachment", "SKIPPED",
                  level="WARNING", app_id=app.id, candidate=_cand_name(s, app))
    transition(s, app, S.DOCUMENTS_INVALID, reason="no valid resume document", event_type="DOCUMENTS_INVALID",
               payload={"invalid": [{"doc": d.id, "errors": d.validation_errors[:3]} for d in res["invalid"]]})
    if _contact_known(app):
        enqueue_email(s, ctx, template_key="invalid_resume", to_addr=app.reply_to_addr,
                      variables={**vars_base, "problems": problems}, idempotency_key=f"invalid:{app.id}:{em.id}",
                      category="CANDIDATE_REQUEST", application=app)
    else:
        operator_alert(s, ctx, "Forwarded application with invalid resume", f"{app.id}: {problems}",
                       key=f"fwdinvalid:{app.id}:{em.id}")


# =============================================================================== profile
def _names_compatible(a: str | None, b: str | None) -> bool:
    if not a or not b:
        return True
    ta = {t for t in norm(a).split() if len(t) > 1}
    tb = {t for t in norm(b).split() if len(t) > 1}
    return bool(ta & tb)


def handle_profile(ctx: AppContext, s: Session, task: AgentTask) -> None:
    app = s.get(Application, task.payload["application_id"])
    if app.state != S.DOCUMENTS_VALIDATED.value:
        log.info("Profile task skipped: application is %s", app.state)
        return
    transition(s, app, S.PROFILE_EXTRACTION_PENDING, reason="extracting candidate profile")
    doc = s.get(CandidateDocument, app.primary_document_id)
    profile = extract_profile(doc.extracted_text, ctx.llm)
    profile.source_document_ids = [doc.id]
    src_email = s.scalar(select(EmailMessage).where(EmailMessage.provider_message_id == app.source_message_id))
    if src_email:
        profile.security_flags += [f"(email) {f}" for f in detect_injection(src_email.body_text or "")]
    if doc.text_source == "OCR":
        profile.extraction_warnings.append("Resume text came from OCR")
    review: str | None = None

    if app.candidate_id is None:  # forwarded application: identity only from the resume
        emails = profile.all_emails_in_resume
        if len(emails) != 1:
            review = f"Forwarded application: resume contains {len(emails)} email addresses; cannot identify candidate"
        else:
            cand = s.scalar(select(Candidate).where(Candidate.email == emails[0]))
            if cand is None:
                cand = Candidate(id=new_id("CAN"), email=emails[0], name_source="RESUME",
                                 full_name=profile.candidate_name)
                s.add(cand)
                s.flush()
            app.candidate_id = cand.id
            app.reply_to_addr = cand.email
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    if cand and review is None:
        others = [e for e in profile.all_emails_in_resume if e != cand.email]
        for e in others:
            other = s.scalar(select(Candidate).where(Candidate.email == e))
            if other and other.id != cand.id:
                review = f"Resume email belongs to a different existing candidate ({other.id})"
        if profile.all_emails_in_resume and cand.email not in profile.all_emails_in_resume and review is None:
            profile.extraction_warnings.append("Sender address differs from the email written in the resume")
        if cand.name_source == "RESUME" and not _names_compatible(cand.full_name, profile.candidate_name):
            review = (f"Same sender address but different person name on resume "
                      f"('{cand.full_name}' vs '{profile.candidate_name}')")
    app.profile_snapshot = {**(app.profile_snapshot or {}), "profile": profile.model_dump()}
    if review:
        app.review_reason = review
        transition(s, app, S.IDENTITY_REVIEW, reason=review, event_type="IDENTITY_REVIEW_REQUIRED")
        operator_alert(s, ctx, "Candidate identity needs review",
                       f"{app.id}: {review}.\nResolve by emailing the agent from an allowlisted approver address:\n"
                       f"COMMAND: CONFIRM_IDENTITY {app.id}   (or)   COMMAND: CLOSE {app.id}",
                       key=f"identity:{app.id}")
        return
    if cand:
        if profile.candidate_name and cand.name_source != "RESUME":
            cand.full_name = profile.candidate_name
            cand.name_source = "RESUME"
        if profile.phone and not cand.phone:
            cand.phone = profile.phone
        cand.profile = profile.model_dump()
    transition(s, app, S.PROFILE_EXTRACTED, reason=f"profile extracted ({profile.extraction_method})",
               event_type="CANDIDATE_PROFILE_CREATED",
               payload={"missing": profile.missing_information, "warnings": profile.extraction_warnings[:10],
                        "security_flags": profile.security_flags})
    cand_label = _cand_name(s, app)
    emit_activity("PROFILE", f"Candidate Details Extracted ({len(profile.technical_skills)} skills)", "SUCCESS",
                  level="SUCCESS", app_id=app.id, candidate=cand_label)
    publish_status(stage="Candidate Details Extracted", message=f"Extracted {len(profile.technical_skills)} skills",
                   level="SUCCESS", application_id=app.id, candidate_name=cand_label, status=unified_status(app.state))
    if profile.security_flags:
        log.warning("Security flags in application content: %s", profile.security_flags)
    enqueue_task(s, "MATCH_JOB", {"application_id": app.id}, idempotency_key=f"match:{app.id}:{app.version}",
                 application_id=app.id, max_attempts=ctx.settings.task_max_attempts)


# =============================================================================== job match
def handle_match(ctx: AppContext, s: Session, task: AgentTask) -> None:
    app = s.get(Application, task.payload["application_id"])
    if app.state not in (S.PROFILE_EXTRACTED.value, S.JOB_MATCH_REVIEW.value):
        log.info("Match task skipped: application is %s", app.state)
        return
    transition(s, app, S.JOB_MATCH_PENDING, reason="matching application to approved job opening")
    src = s.scalar(select(EmailMessage).where(EmailMessage.provider_message_id == app.source_message_id))
    texts = [("subject", src.subject if src else app.job_hint)]
    if src:
        texts.append(("body", split_reply(src.body_text)[0]))
    if task.payload.get("extra_text"):
        texts.insert(0, ("candidate reply", task.payload["extra_text"]))
    if app.job_id:  # assigned by an authorized admin command
        job = s.get(JobOpening, app.job_id)
        result_status, source = ("MATCHED" if job.status == "ACTIVE" else "INACTIVE"), "admin assignment"
        candidates = [job.id]
    else:
        m = match_job(s, texts)
        job, result_status, source, candidates = m.job, m.status, m.source, m.candidates
        if result_status == "NONE":
            doc = s.get(CandidateDocument, app.primary_document_id) if app.primary_document_id else None
            prof = (app.profile_snapshot or {}).get("profile", {})
            titles = [prof.get("current_role") or ""] + [
                (e.get("title") or "") for e in prof.get("employment_history", []) if isinstance(e, dict)
            ]
            from app.services.role_kb import identify_role_from_kb
            kb_job, kb_reason, kb_conf = identify_role_from_kb(
                s,
                subject=src.subject if src else app.job_hint,
                body=split_reply(src.body_text)[0] if src else "",
                resume_text=doc.extracted_text if doc else "",
                experience_years=prof.get("total_experience_years"),
                job_titles=titles,
            )
            if kb_job is not None:
                job = kb_job
                result_status = "MATCHED"
                source = f"role_kb_ai ({kb_conf:.2f}: {kb_reason})"
                candidates = [kb_job.id]
    vars_base = {"candidate_name": _cand_name(s, app), "application_ref": app.id}

    if result_status == "MATCHED":
        dup = s.scalar(select(Application).where(
            Application.candidate_id == app.candidate_id, Application.job_id == job.id, Application.id != app.id,
            Application.state.in_([st.value for st in ACTIVE_STATES])))
        if dup:
            app.duplicate_of = dup.id
            transition(s, app, S.CLOSED, reason=f"duplicate of active application {dup.id}",
                       event_type="APPLICATION_DUPLICATE_DETECTED", payload={"duplicate_of": dup.id})
            record_event(s, "ADDITIONAL_DOCUMENT_RECEIVED", application=dup,
                         payload={"from_application": app.id, "document_id": app.primary_document_id})
            return
        app.job_id = job.id
        record_event(s, "JOB_MATCH_COMPLETED", application=app, payload={"job_id": job.id, "matched_on": source})
        cand_label = _cand_name(s, app)
        emit_activity("JOB_MATCH", f"Job Role Identified: {job.title}", "SUCCESS",
                      level="INFO", app_id=app.id, candidate=cand_label)
        publish_status(stage="Job Role Identified", message=f"Role matched: {job.title}",
                       level="INFO", application_id=app.id, candidate_name=cand_label, status=unified_status(app.state))
        transition(s, app, S.SCREENING_IN_PROGRESS, reason="job matched; screening started")
        enqueue_task(s, "SCREEN_APPLICATION", {"application_id": app.id},
                     idempotency_key=f"screen:{app.id}:{app.version}", application_id=app.id)
        return

    if result_status == "INACTIVE":
        app.review_reason = f"Role {job.id} '{job.title}' is {job.status}"
        transition(s, app, S.JOB_MATCH_REVIEW, reason=app.review_reason, event_type="JOB_MATCH_REVIEW_REQUIRED")
        operator_alert(s, ctx, f"Application for {job.status.lower()} role",
                       f"{app.id} applied for '{job.title}' ({job.status}). Decide by emailing from an approver "
                       f"address: COMMAND: ASSIGN_JOB {app.id} <JOB-ID>  or  COMMAND: CLOSE {app.id}",
                       key=f"inactive:{app.id}")
        return

    app.review_reason = ("Role is ambiguous: " + ", ".join(candidates)) if result_status == "AMBIGUOUS" \
        else "Role Not Identified"
    transition(s, app, S.JOB_MATCH_REVIEW, reason=app.review_reason, event_type="JOB_MATCH_REVIEW_REQUIRED")
    if _contact_known(app):
        enqueue_email(s, ctx, template_key="job_clarification", to_addr=app.reply_to_addr,
                      variables={**vars_base, "open_roles": open_roles_text(s)},
                      idempotency_key=f"jobclar:{app.id}:{app.version}", category="CANDIDATE_REQUEST", application=app)


# =============================================================================== screening
def handle_screen(ctx: AppContext, s: Session, task: AgentTask) -> None:
    import time
    t0 = time.monotonic()
    app = s.get(Application, task.payload["application_id"])
    if app.state != S.SCREENING_IN_PROGRESS.value:
        log.info("Screening task skipped: application is %s", app.state)
        return
    cand_label = _cand_name(s, app)
    job = s.get(JobOpening, app.job_id)
    reqs = requirements_for(s, job)
    if not reqs:
        raise RuntimeError(f"No approved requirements for {job.id} rubric {job.rubric_version}")
    emit_activity("SCREENING", f"AI Screening Started ({job.title})", "PROCESSING",
                  level="INFO", app_id=app.id, candidate=cand_label)
    publish_status(stage="AI Screening Started", message=f"Screening against {job.title}",
                   level="INFO", application_id=app.id, candidate_name=cand_label, status="Processing")
    doc = s.get(CandidateDocument, app.primary_document_id)
    profile = CandidateProfile.model_validate(app.profile_snapshot.get("profile", {}))
    extra = "\n".join(app.profile_snapshot.get("clarifications", []))
    from app.services.role_kb import get_role_kb
    role_kb = get_role_kb(s, job.id)
    report = screen(
        app.id,
        job,
        reqs,
        doc.extracted_text,
        profile,
        doc.text_quality,
        extra_evidence=extra,
        role_kb=role_kb,
        llm=ctx.llm,
        form_submission=(app.profile_snapshot or {}).get("form_submission"),
    )
    s.execute(update(ScreeningResult).where(ScreeningResult.application_id == app.id).values(superseded=True))
    sr = ScreeningResult(id=new_id("SCR"), application_id=app.id, job_id=job.id, rubric_version=job.rubric_version,
                         report=report.model_dump(), weighted_score=report.weighted_score,
                         suggested_outcome=report.suggested_outcome)
    s.add(sr)
    s.flush()
    rs = report.role_screening or {}
    category = rs.get("category") or "Partial Match"
    score_val = rs.get("resume_matching_score") if rs else report.weighted_score
    dur_ms = int((time.monotonic() - t0) * 1000)

    transition(s, app, S.SCREENING_REVIEW, reason="screening report created", event_type="SCREENING_REPORT_CREATED",
               payload={"screening_result_id": sr.id, "rubric_version": job.rubric_version,
                        "suggested_outcome": report.suggested_outcome, "category": category, "score": score_val})

    base = {"candidate_name": cand_label, "application_ref": app.id, "job_title": job.title}
    if category in ("Perfect Match", "Partial Match"):
        transition(s, app, S.SHORTLIST_APPROVED, reason=f"auto-approved: {category}",
                   actor="ai_screening", event_type="SHORTLIST_APPROVED", source="AI_SCREENING",
                   payload={"screening_result_id": sr.id, "score": score_val, "category": category})
        enqueue_email(s, ctx, template_key="shortlist", to_addr=app.reply_to_addr, variables=base,
                      idempotency_key=f"outcome:{app.id}", category="CANDIDATE_OUTCOME", application=app,
                      on_sent_action="MARK_SHORTLIST_SENT")
        emit_activity("SCREENING", f"{category} {score_val}% -> Next Stage Started", "SUCCESS",
                      level="SUCCESS", app_id=app.id, candidate=cand_label, duration_ms=dur_ms)
        publish_status(stage=f"{category} -> Next Stage Started",
                       message=f"Score {score_val}/100 — Auto-approved & moved to next stage (no approver email sent)",
                       level="SUCCESS", application_id=app.id, candidate_name=cand_label,
                       status=unified_status(app.state, rs), score=score_val, duration_ms=dur_ms)
    elif category == "No Match":
        transition(s, app, S.REJECTION_APPROVED, reason="auto-rejected: No Match",
                   actor="ai_screening", event_type="REJECTION_APPROVED", source="AI_SCREENING",
                   payload={"screening_result_id": sr.id, "score": score_val, "category": category})
        enqueue_email(s, ctx, template_key="not_proceeding", to_addr=app.reply_to_addr, variables=base,
                      idempotency_key=f"outcome:{app.id}", category="CANDIDATE_OUTCOME", application=app,
                      on_sent_action="MARK_REJECTION_SENT")
        emit_activity("SCREENING", f"No Match {score_val}% -> Rejected", "WARNING",
                      level="WARNING", app_id=app.id, candidate=cand_label, duration_ms=dur_ms)
        publish_status(stage="No Match -> Rejected",
                       message=f"Score {score_val}/100 — Rejected (no approver email sent)",
                       level="WARNING", application_id=app.id, candidate_name=cand_label,
                       status=unified_status(app.state, rs), score=score_val, duration_ms=dur_ms)
    else:
        app.review_reason = "Manual review required after screening"
        emit_activity("SCREENING", f"{category} ({score_val}%) -> Manual Review Required", "WARNING",
                      level="WARNING", app_id=app.id, candidate=cand_label, duration_ms=dur_ms)
        publish_status(stage="Manual Review Required",
                       message=f"Score {score_val}/100 — Flagged for manual review (no approver email sent)",
                       level="WARNING", application_id=app.id, candidate_name=cand_label,
                       status="Manual Review Required", score=score_val, duration_ms=dur_ms)


# =============================================================================== approval request
def handle_request_approval(ctx: AppContext, s: Session, task: AgentTask) -> None:
    app = s.get(Application, task.payload["application_id"])
    if app.state != S.SCREENING_REVIEW.value:
        log.info("Approval request skipped: application is %s", app.state)
        return
    sr = s.get(ScreeningResult, task.payload["screening_result_id"])
    if sr.superseded:
        log.info("Approval request skipped: screening %s superseded", sr.id)
        return
    job = s.get(JobOpening, app.job_id)
    reviewers = [r for r in job.authorized_reviewers if r in ctx.settings.approver_allowlist]
    if not reviewers:
        app.review_reason = "No authorized reviewer configured for this job"
        operator_alert(s, ctx, "No authorized reviewer", f"{app.id} ({job.id}) cannot be sent for approval: "
                       "add reviewers to config/jobs.json and APPROVER_ALLOWLIST.", key=f"noreviewer:{app.id}")
        return
    prev = s.scalars(select(ApprovalRequest).where(ApprovalRequest.application_id == app.id,
                                                   ApprovalRequest.status == "PENDING")).all()
    reissues = max([p.reissue_count for p in prev] + [task.payload.get("reissue_count", 0)])
    for p in prev:
        p.status = "SUPERSEDED"
    apr_id = new_id("APR")
    expires = utcnow() + timedelta(hours=ctx.settings.approval_expiry_hours)
    token = sign_token(ctx.settings.approval_secret, apr_id, app.id, expires)
    s.add(ApprovalRequest(id=apr_id, application_id=app.id, screening_result_id=sr.id, job_id=job.id,
                          reviewers=reviewers, token_hash=token_hash(token), policy_version=job.policy_version,
                          rubric_version=job.rubric_version, expires_at=expires, reissue_count=reissues))
    s.flush()
    rep = ScreeningReport.model_validate(sr.report)
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    prof = (app.profile_snapshot or {}).get("profile") or (cand.profile if cand else {}) or {}
    rs = rep.role_screening or {}
    src_em = s.scalar(select(EmailMessage).where(EmailMessage.provider_message_id == app.source_message_id))
    hist = prof.get("employment_history") or []
    cur_comp = next((h.get("company") for h in hist if isinstance(h, dict) and h.get("company")), "") or "Not Available"
    edu_list = [
        ", ".join(x for x in (e.get("degree"), e.get("institution"), e.get("year")) if x)
        for e in (prof.get("education") or [])
        if isinstance(e, dict)
    ]
    edu_text = "; ".join(e for e in edu_list if e) or "Not Available"
    yrs = rs.get("total_experience_years") if rs else prof.get("total_experience_years")
    exp_text = f"{yrs:g} yrs" if yrs is not None else "Not Available"
    matching_sk = ", ".join(m.get("skill", "") for m in rs.get("matching_skills", []) if m.get("skill")) or "none"
    missing_sk = ", ".join(m.get("skill", "") for m in rs.get("missing_skills", []) if m.get("skill")) or "none"
    skills_text = ", ".join(prof.get("technical_skills") or []) or "Not Available"
    doc = s.get(CandidateDocument, app.primary_document_id) if app.primary_document_id else None
    base_url = ctx.settings.app_base_url.rstrip("/")
    resume_view_url = f"{base_url}/documents/{doc.id}/view" if doc else ""
    resume_download_url = f"{base_url}/documents/{doc.id}/download" if doc else ""
    dashboard_url = f"{base_url}/dashboard/{app.id}"
    bullet = lambda xs: "\n".join(f"- {x}" for x in xs) if xs else "- none"  # noqa: E731
    variables = {
        "application_ref": app.id,
        "candidate_name": _cand_name(s, app),
        "candidate_email": (cand.email if cand else app.reply_to_addr) or "Not Available",
        "candidate_phone": (cand.phone if cand and cand.phone else prof.get("phone")) or "Not Available",
        "candidate_location": prof.get("location") or "Not Available",
        "current_company": cur_comp,
        "education": edu_text,
        "experience_years": exp_text,
        "experience_level": rs.get("candidate_experience_level") or "Not Available",
        "technical_skills": skills_text,
        "resume_filename": doc.original_filename if doc else "Not Available",
        "resume_view_url": resume_view_url,
        "resume_download_url": resume_download_url,
        "dashboard_url": dashboard_url,
        "received_at": f"{src_em.received_at:%Y-%m-%d %H:%M} UTC" if src_em else f"{app.created_at:%Y-%m-%d %H:%M} UTC",
        "job_title": job.title,
        "job_id": job.id,
        "rubric_version": job.rubric_version,
        "policy_version": job.policy_version,
        "screening_ref": sr.id,
        "approval_ref": apr_id,
        "expires_at": f"{expires:%Y-%m-%d %H:%M}",
        "suggested_outcome": rep.suggested_outcome,
        "screening_status": rs.get("screening_status") or rep.suggested_outcome,
        "matching_score": f"{rs['resume_matching_score']}/100" if rs.get("resume_matching_score") is not None else "n/a",
        "matching_skills": matching_sk,
        "missing_skills": missing_sk,
        "relevant_projects": bullet(rs.get("relevant_projects", [])),
        "ai_summary": rs.get("ai_screening_summary") or "See criteria table below.",
        "score_text": (f"{rep.weighted_score:g}/100 over {rep.known_weight_coverage * 100:.0f}% of rubric weight "
                       f"(threshold {job.shortlist_threshold:g})") if rep.weighted_score is not None else "n/a",
        "criteria_table": criteria_table(rep),
        "strengths": bullet(rep.strengths),
        "gaps": bullet(rep.gaps),
        "unknowns": bullet(rep.unknowns),
        "clarifications": bullet(rep.clarification_required),
        "flags": bullet(rep.security_flags + rep.extraction_warnings),
        "token": token,
    }
    for r in reviewers:
        rev_tok = sign_review_token(ctx.settings.approval_secret, apr_id, app.id, r, expires)
        app_tok = sign_action_token(ctx.settings.approval_secret, apr_id, app.id, r, "SHORTLIST", expires)
        rej_tok = sign_action_token(ctx.settings.approval_secret, apr_id, app.id, r, "REJECT", expires)
        per_reviewer_vars = {
            **variables,
            "review_url": f"{base_url}/approvals/review?token={rev_tok}",
            "approve_url": f"{base_url}/approvals/decide?token={app_tok}",
            "reject_url": f"{base_url}/approvals/decide?token={rej_tok}",
        }
        enqueue_email(s, ctx, template_key="approval_request", to_addr=r, variables=per_reviewer_vars,
                      idempotency_key=f"aprmail:{apr_id}:{r}", category="APPROVAL", application=app,
                      on_sent_action="MARK_APPROVAL_SENT", approval_request_id=apr_id)
    transition(s, app, S.APPROVAL_PENDING, reason=f"approval requested from {len(reviewers)} reviewer(s)",
               event_type="APPROVAL_REQUESTED",
               payload={"approval_request_id": apr_id, "reviewers": reviewers, "expires_at": str(expires)})


# =============================================================================== admin instructions
def _admin_reply(s, ctx, em, template, variables, key):
    enqueue_email(s, ctx, template_key=template, to_addr=em.from_addr, variables=variables, idempotency_key=key,
                  category="ADMIN_REPLY", reply_to=em, use_application_thread=True)


def _reject_instruction(s, ctx, em, reason: str, app_id: str | None = None) -> None:
    log.warning("Admin instruction REJECTED: %s", reason)
    record_event(s, "APPROVAL_REJECTED_INVALID", application_id=app_id, source="GMAIL",
                 source_message_id=em.provider_message_id, actor=em.from_addr, payload={"reason": reason})
    audit(s, "approval", "instruction_rejected", "SKIPPED", application_id=app_id, detail={"reason": reason})
    em.processing_status = "REJECTED_INSTRUCTION"
    _admin_reply(s, ctx, em, "approval_error", {"reason": reason}, key=f"aprerr:{em.id}")


def handle_admin_instruction(ctx: AppContext, s: Session, em: EmailMessage, linked, atts) -> None:
    st = ctx.settings
    if em.from_addr not in st.approver_allowlist:  # defence in depth
        em.processing_status = "REJECTED_INSTRUCTION"
        log.warning("Instruction from non-allowlisted sender ignored")
        return
    if st.require_sender_auth and not sender_authenticated(em.auth_results, em.from_addr):
        em.processing_status = "REJECTED_INSTRUCTION"
        record_event(s, "APPROVAL_REJECTED_INVALID", source="GMAIL", source_message_id=em.provider_message_id,
                     actor=em.from_addr, payload={"reason": "sender authentication (DKIM/SPF/DMARC) failed"})
        operator_alert(s, ctx, "Unauthenticated approver email", f"Email claiming to be from {em.from_addr} failed "
                       "DKIM/SPF/DMARC checks and was ignored.", key=f"unauth:{em.id}")
        return  # do not reply to a possibly spoofed address
    p = parse_admin_reply(em.body_text or "")
    if p.errors:
        return _reject_instruction(s, ctx, em, "; ".join(p.errors))
    if p.commands and p.decisions:
        return _reject_instruction(s, ctx, em, "Send DECISION and COMMAND instructions in separate emails")
    if p.commands:
        return _handle_commands(ctx, s, em, p.commands)
    if not p.decisions:
        return _reject_instruction(s, ctx, em, "No 'DECISION: <...>' line found at the top of the reply")
    if not p.tokens:
        return _reject_instruction(s, ctx, em, "APPROVAL-TOKEN missing (reply to the approval email, keep quoted text)")
    info = verify_token(st.approval_secret, p.tokens[0])
    if info is None:
        return _reject_instruction(s, ctx, em, "APPROVAL-TOKEN signature invalid")
    apr = s.get(ApprovalRequest, info.approval_id)
    if apr is None or apr.token_hash != token_hash(p.tokens[0]) or apr.application_id != info.application_id:
        return _reject_instruction(s, ctx, em, "APPROVAL-TOKEN does not match any approval request")
    app = s.get(Application, apr.application_id)
    with log_context(application_id=app.id):
        if apr.status != "PENDING":
            return _reject_instruction(s, ctx, em, f"Approval {apr.id} is already {apr.status}"
                                       f"{' (' + apr.decision + ' by ' + apr.decided_by + ')' if apr.decision else ''}"
                                       " - replayed or conflicting decisions are not accepted", app.id)
        if utcnow() > apr.expires_at:
            return _reject_instruction(s, ctx, em, f"Approval {apr.id} expired at {apr.expires_at:%Y-%m-%d %H:%M} UTC",
                                       app.id)
        if em.from_addr not in apr.reviewers:
            return _reject_instruction(s, ctx, em, "You are not an authorized reviewer for this job", app.id)
        if app.state != S.APPROVAL_PENDING.value:
            return _reject_instruction(s, ctx, em, f"Application is in state {app.state}, not awaiting approval",
                                       app.id)
        decision = p.decision
        em.application_id = app.id
        em.approval_request_id = apr.id
        job = s.get(JobOpening, app.job_id)
        result_vars = {"application_ref": app.id, "job_title": job.title, "candidate_name": _cand_name(s, app),
                       "decision": decision.value, "decided_at": f"{utcnow():%Y-%m-%d %H:%M}"}
        if decision == Decision.HUMAN_REVIEW:
            apr.human_review_note = (p.note or "taken for offline human review")[:2000]
            record_event(s, "HUMAN_REVIEW_REQUESTED", application=app, actor=em.from_addr,
                         payload={"approval_request_id": apr.id})
            _admin_reply(s, ctx, em, "approval_result",
                         {**result_vars, "action_text": "Application remains pending. Reply again to the approval "
                          f"email with SHORTLIST / REJECT / REQUEST_MORE_INFORMATION before {apr.expires_at:%Y-%m-%d %H:%M} UTC."},
                         key=f"aprres:{em.id}")
            return
        if decision == Decision.REQUEST_MORE_INFORMATION and not p.question:
            return _reject_instruction(s, ctx, em, "REQUEST_MORE_INFORMATION requires a 'QUESTION: <text>' line "
                                       "(this text is sent to the candidate)", app.id)
        claimed = s.execute(update(ApprovalRequest).where(ApprovalRequest.id == apr.id,
                                                          ApprovalRequest.status == "PENDING")
                            .values(status="DECIDED", decision=decision.value, decided_by=em.from_addr,
                                    decided_at=utcnow(), decision_source_message_id=em.provider_message_id,
                                    decision_note=p.note, candidate_question=p.question)).rowcount
        if claimed != 1:
            return _reject_instruction(s, ctx, em, "Approval was decided concurrently by another reviewer", app.id)
        evidence = {"approval_request_id": apr.id, "approver": em.from_addr, "policy_version": apr.policy_version,
                    "rubric_version": apr.rubric_version, "screening_result_id": apr.screening_result_id,
                    "decided_at": str(utcnow())}
        base = {"candidate_name": _cand_name(s, app), "application_ref": app.id, "job_title": job.title}
        if decision == Decision.SHORTLIST:
            transition(s, app, S.SHORTLIST_APPROVED, reason="authorized shortlist decision", actor=em.from_addr,
                       event_type="SHORTLIST_APPROVED", source="GMAIL", source_message_id=em.provider_message_id,
                       payload=evidence)
            enqueue_email(s, ctx, template_key="shortlist", to_addr=app.reply_to_addr, variables=base,
                          idempotency_key=f"outcome:{app.id}", category="CANDIDATE_OUTCOME", application=app,
                          on_sent_action="MARK_SHORTLIST_SENT")
            action = "Shortlist email queued to the candidate. Application will wait at SHORTLISTED_AWAITING_SCHEDULING."
        elif decision == Decision.REJECT:
            transition(s, app, S.REJECTION_APPROVED, reason="authorized rejection decision", actor=em.from_addr,
                       event_type="REJECTION_APPROVED", source="GMAIL", source_message_id=em.provider_message_id,
                       payload=evidence)
            enqueue_email(s, ctx, template_key="not_proceeding", to_addr=app.reply_to_addr, variables=base,
                          idempotency_key=f"outcome:{app.id}", category="CANDIDATE_OUTCOME", application=app,
                          on_sent_action="MARK_REJECTION_SENT")
            action = "Not-proceeding email queued to the candidate."
        else:
            transition(s, app, S.CLARIFICATION_PENDING, reason="reviewer requested more information",
                       actor=em.from_addr, event_type="CLARIFICATION_REQUESTED", source="GMAIL",
                       source_message_id=em.provider_message_id, payload=evidence)
            enqueue_email(s, ctx, template_key="clarification_request", to_addr=app.reply_to_addr,
                          variables={**base, "question": p.question}, idempotency_key=f"clar:{apr.id}",
                          category="CANDIDATE_REQUEST", application=app)
            action = "Clarification request sent to the candidate; the application will be re-screened on reply."
        log.info("AUTHORIZED DECISION %s by %s", decision.value, em.from_addr)
        _admin_reply(s, ctx, em, "approval_result", {**result_vars, "action_text": action}, key=f"aprres:{em.id}")


def _handle_commands(ctx: AppContext, s: Session, em: EmailMessage, commands: list[str]) -> None:
    for i, raw in enumerate(commands):
        parts = raw.split()
        cmd = parts[0].upper() if parts else ""
        result, detail = "REJECTED", ""
        app = s.get(Application, parts[1]) if len(parts) > 1 else None
        try:
            if app is None:
                detail = "Unknown or missing application id"
            elif cmd == "ASSIGN_JOB" and len(parts) == 3:
                job = s.get(JobOpening, parts[2])
                if app.state != S.JOB_MATCH_REVIEW.value:
                    detail = f"Application is {app.state}, expected JOB_MATCH_REVIEW"
                elif not job or job.status != "ACTIVE":
                    detail = "Job not found or not ACTIVE"
                else:
                    app.job_id = job.id
                    record_event(s, "JOB_ASSIGNED_BY_ADMIN", application=app, actor=em.from_addr,
                                 payload={"job_id": job.id})
                    enqueue_task(s, "MATCH_JOB", {"application_id": app.id},
                                 idempotency_key=f"match:{app.id}:admin:{em.id}", application_id=app.id)
                    result, detail = "ACCEPTED", f"{app.id} assigned to {job.id}; screening will start"
            elif cmd == "CONFIRM_IDENTITY" and len(parts) == 2:
                if app.state != S.IDENTITY_REVIEW.value:
                    detail = f"Application is {app.state}, expected IDENTITY_REVIEW"
                elif not app.candidate_id:
                    detail = "Forwarded application has no identifiable candidate email; use CLOSE"
                else:
                    transition(s, app, S.PROFILE_EXTRACTED, reason="identity confirmed by admin", actor=em.from_addr,
                               event_type="IDENTITY_CONFIRMED")
                    enqueue_task(s, "MATCH_JOB", {"application_id": app.id},
                                 idempotency_key=f"match:{app.id}:{app.version}", application_id=app.id)
                    result, detail = "ACCEPTED", "Identity confirmed; job matching continues"
            elif cmd == "CLOSE" and len(parts) == 2:
                transition(s, app, S.CLOSED, reason="closed by admin", actor=em.from_addr, event_type="CLOSED_BY_ADMIN")
                for apr in s.scalars(select(ApprovalRequest).where(ApprovalRequest.application_id == app.id,
                                                                   ApprovalRequest.status == "PENDING")):
                    apr.status = "CANCELLED"
                result, detail = "ACCEPTED", f"{app.id} closed (no candidate email sent)"
            elif cmd == "REISSUE_APPROVAL" and len(parts) == 2:
                sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == app.id,
                                                            ScreeningResult.superseded.is_(False)))
                if app.state != S.SCREENING_REVIEW.value or not sr:
                    detail = f"Application is {app.state}, expected SCREENING_REVIEW"
                else:
                    enqueue_task(s, "REQUEST_APPROVAL", {"application_id": app.id, "screening_result_id": sr.id},
                                 idempotency_key=f"approval:{sr.id}:reissue:{em.id}", application_id=app.id)
                    result, detail = "ACCEPTED", "New approval request will be sent"
            else:
                detail = ("Unknown command. Supported: ASSIGN_JOB <APP> <JOB>, CONFIRM_IDENTITY <APP>, CLOSE <APP>, "
                          "REISSUE_APPROVAL <APP>")
        except Exception as e:  # invalid transition etc.
            detail = f"{type(e).__name__}: {e}"
        log.info("Admin command '%s' -> %s (%s)", raw, result, detail)
        audit(s, "admin_command", cmd or "?", "OK" if result == "ACCEPTED" else "SKIPPED",
              application_id=app.id if app else None, detail={"by": em.from_addr, "detail": detail})
        _admin_reply(s, ctx, em, "admin_command_result", {"command": raw, "result": result, "detail": detail},
                     key=f"cmd:{em.id}:{i}")


# =============================================================================== candidate messages
def handle_candidate_message(ctx: AppContext, s: Session, em: EmailMessage, app: Application | None, atts) -> None:
    if app is None:
        em.processing_status = "MANUAL_REVIEW"
        operator_alert(s, ctx, "Candidate message without application",
                       f"Reply from {em.from_addr} ('{em.subject}') could not be linked to an application.",
                       key=f"unlinked:{em.id}")
        return
    em.application_id = app.id
    _touch_conversation(s, app, em, em.intent or "REPLY")
    state = AppState(app.state)
    has_docs = bool(atts)
    new_text = split_reply(em.body_text or "")[0].strip()
    if has_docs and state in (S.APPLICATION_RECEIVED, S.DOCUMENTS_PENDING, S.DOCUMENTS_INVALID, S.CLARIFICATION_PENDING):
        if state == S.CLARIFICATION_PENDING and new_text:
            _store_clarification(app, new_text)
        enqueue_task(s, "PROCESS_DOCUMENTS", {"application_id": app.id, "email_id": em.id},
                     idempotency_key=f"docs:{app.id}:{em.id}", application_id=app.id)
        log.info("Additional document(s) received for %s - reprocessing documents", app.id)
        return
    if has_docs:
        res = register_documents(ctx, s, app, em)
        record_event(s, "ADDITIONAL_DOCUMENT_RECEIVED", application=app,
                     payload={"new_valid": [d.id for d in res["new_valid"]], "state": app.state,
                              "note": "stored; current review continues with the screened resume"})
        log.info("Additional document stored for %s (state %s unchanged)", app.id, app.state)
        return
    if state == S.JOB_MATCH_REVIEW and new_text:
        enqueue_task(s, "MATCH_JOB", {"application_id": app.id, "extra_text": new_text[:2000]},
                     idempotency_key=f"match:{app.id}:reply:{em.id}", application_id=app.id)
        return
    if state == S.CLARIFICATION_PENDING and new_text:
        _store_clarification(app, new_text)
        transition(s, app, S.SCREENING_IN_PROGRESS, reason="candidate provided clarification",
                   event_type="CLARIFICATION_RECEIVED", source_message_id=em.provider_message_id)
        enqueue_task(s, "SCREEN_APPLICATION", {"application_id": app.id},
                     idempotency_key=f"screen:{app.id}:{app.version}", application_id=app.id)
        return
    if state in (S.DOCUMENTS_PENDING, S.DOCUMENTS_INVALID):
        record_event(s, "CANDIDATE_REPLY_RECEIVED", application=app, payload={"note": "reply without resume"})
        return
    record_event(s, "CANDIDATE_REPLY_RECEIVED", application=app, source_message_id=em.provider_message_id)
    log.info("Candidate reply recorded for %s (no automatic action in state %s)", app.id, app.state)


def _store_clarification(app: Application, text: str) -> None:
    snap = dict(app.profile_snapshot or {})
    snap["clarifications"] = list(snap.get("clarifications", [])) + [text[:5000]]
    app.profile_snapshot = snap


def _candidate_apps(s: Session, email: str) -> list[Application]:
    return s.scalars(select(Application).where(Application.reply_to_addr == email)
                     .order_by(Application.created_at)).all()


def handle_status_query(ctx: AppContext, s: Session, em: EmailMessage, linked, atts) -> None:
    apps = [linked] if linked else _candidate_apps(s, em.from_addr)
    cand = s.scalar(select(Candidate).where(Candidate.email == em.from_addr))
    name = safe_name(cand.full_name if cand else em.from_name)
    if not apps:
        enqueue_email(s, ctx, template_key="no_application_found", to_addr=em.from_addr,
                      variables={"candidate_name": name}, idempotency_key=f"status:{em.id}",
                      category="CANDIDATE_INFO", reply_to=em, use_application_thread=True)
        return
    lines = "\n".join(f"- {a.id} - {_job_title(s, a) or 'role to be confirmed'}: "
                      f"{PUBLIC_STATUS[AppState(a.state)]}" for a in apps)
    enqueue_email(s, ctx, template_key="application_status", to_addr=em.from_addr,
                  variables={"candidate_name": name, "status_lines": lines}, idempotency_key=f"status:{em.id}",
                  category="CANDIDATE_INFO", reply_to=em, use_application_thread=True)


def handle_job_query(ctx: AppContext, s: Session, em: EmailMessage, linked, atts) -> None:
    enqueue_email(s, ctx, template_key="job_role_info", to_addr=em.from_addr,
                  variables={"candidate_name": safe_name(em.from_name), "open_roles": open_roles_text(s)},
                  idempotency_key=f"jobinfo:{em.id}", category="CANDIDATE_INFO", reply_to=em,
                  use_application_thread=True)


def handle_withdrawal(ctx: AppContext, s: Session, em: EmailMessage, linked, atts) -> None:
    cand = s.scalar(select(Candidate).where(Candidate.email == em.from_addr))
    name = safe_name(cand.full_name if cand else em.from_name)
    if linked:
        target = linked
    else:
        active = [a for a in _candidate_apps(s, em.from_addr) if AppState(a.state) not in TERMINAL_STATES]
        ref = re.search(r"APP-\d{8}-[A-F0-9]{8}", f"{em.subject} {em.body_text}")
        chosen = [a for a in active if ref and a.id == ref.group(0)]
        if chosen:
            target = chosen[0]
        elif len(active) == 1:
            target = active[0]
        elif not active:
            enqueue_email(s, ctx, template_key="no_application_found", to_addr=em.from_addr,
                          variables={"candidate_name": name}, idempotency_key=f"withdraw:{em.id}",
                          category="CANDIDATE_INFO", reply_to=em, use_application_thread=True)
            return
        else:
            lines = "\n".join(f"- {a.id} - {_job_title(s, a) or 'role to be confirmed'}" for a in active)
            enqueue_email(s, ctx, template_key="withdrawal_which", to_addr=em.from_addr,
                          variables={"candidate_name": name, "status_lines": lines},
                          idempotency_key=f"withdraw:{em.id}", category="CANDIDATE_REQUEST", reply_to=em,
                          use_application_thread=True)
            return
    em.application_id = target.id
    with log_context(application_id=target.id):
        if AppState(target.state) in TERMINAL_STATES:
            log.info("Withdrawal requested but application already %s", target.state)
            handle_status_query(ctx, s, em, target, atts)
            return
        transition(s, target, S.WITHDRAWN, reason="candidate requested withdrawal", actor=em.from_addr,
                   event_type="APPLICATION_WITHDRAWN", source="GMAIL", source_message_id=em.provider_message_id)
        for apr in s.scalars(select(ApprovalRequest).where(ApprovalRequest.application_id == target.id,
                                                           ApprovalRequest.status == "PENDING")):
            apr.status = "CANCELLED"
        s.execute(update(EmailOutbox).where(EmailOutbox.application_id == target.id,
                                            EmailOutbox.status == "PENDING")
                  .values(status="CANCELLED", last_error="application withdrawn"))
        from app.scheduling.agent import on_application_withdrawn  # Phase 2: stop scheduling, cancel bookings
        on_application_withdrawn(ctx, s, target, actor=em.from_addr)
        title = _job_title(s, target)
        enqueue_email(s, ctx, template_key="withdrawal_ack", to_addr=target.reply_to_addr,
                      variables={"candidate_name": name, "application_ref": target.id,
                                 "job_suffix": f" for the {title} position" if title else ""},
                      idempotency_key=f"withdrawn:{target.id}", category="CANDIDATE_OUTCOME", application=target)


def handle_scheduling_reply(ctx: AppContext, s: Session, em: EmailMessage, linked, atts) -> None:
    """Scheduling-type email that the Scheduling Agent router did not claim (no active scheduling for the
    sender). Record it and let the recruitment owner see it."""
    em.processing_status = "MANUAL_REVIEW"
    record_event(s, "SCHEDULING_REPLY_UNMATCHED", application_id=linked.id if linked else None,
                 source_message_id=em.provider_message_id,
                 payload={"note": "no active scheduling request for this sender"})
    log.info("Scheduling-related email without an active scheduling request - stored for manual review")
