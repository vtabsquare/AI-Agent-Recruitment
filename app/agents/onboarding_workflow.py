"""Role-Based Recruitment Approval, Document Verification & Automated Onboarding Workflow.

Synchronizes Admin/Recruiter Dashboard, Candidate Document Portal, Candidate Status Portal,
EmailOutbox (with idempotency & retry), and private storage without breaking Phase 1-4 constraints.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.agents.communication import dispatch_outbox, enqueue_email, safe_name
from app.agents.p4_common import authorized_admins, link
from app.agents.policy_acceptance import (
    POLICY_ACCEPTED, POLICY_DECLINED, POLICY_PENDING, policy_attachments, policy_list_text,
)
from app.agents.policy_agreement import get_policy_agreement_attachment
from app.context import AppContext
from app.db.models import Application, Candidate, EmailOutbox, JobOpening, utcnow
from app.services.approvals import sign_p4_token, verify_p4_token
from app.services.events_bus import publish_status
from app.services.role_kb import get_role_kb
from app.services.workflow import record_event

REQUIRED_DOCUMENTS: tuple[dict[str, Any], ...] = (
    {"key": "aadhaar_card", "label": "Aadhaar Card", "required": True},
    {"key": "marksheet_10_12", "label": "10th / 12th Marksheet", "required": True},
    {"key": "degree_certificate", "label": "Degree / Graduation Certificate", "required": True},
)
DOC_LABELS: dict[str, str] = {d["key"]: d["label"] for d in REQUIRED_DOCUMENTS}
REQUIRED_DOC_KEYS: tuple[str, ...] = tuple(d["key"] for d in REQUIRED_DOCUMENTS if d["required"])

ALLOWED_DOC_EXTS: dict[str, str] = {
    ".pdf": "application/pdf",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
}
MAX_DOC_BYTES = 10 * 1024 * 1024  # 10 MB

JOINING_STATUSES: tuple[str, ...] = (
    "Onboarded",
    "Joined",
)

ONBOARDING_STATUSES: tuple[str, ...] = (
    "Selected",
    "Documents Pending",
    "Policy Accepted",
    "Not Interested",
    "Awaiting Policy Acceptance",
    "Documents Submitted",
    "Offer Letter Preparation",
    "Offer Sent",
    "Offer Accepted",
    "Offer Rejected",
    "Onboarding Details",
    "Onboarded",
    "Joining Instructions Sent",
    "Joining Confirmed",
    "Joined",
    "Rejected",
)

STATUS_NEXT_STEPS: dict[str, str] = {
    "Selected": "Congratulations on being selected! Please check your email for the document verification link.",
    "Documents Pending": "Please upload and submit all required verification documents through your secure Candidate Document Portal, and reply to the Document Verification email to accept the company policy.",
    "Policy Accepted": "Thank you for accepting the company policy. Please upload and submit your verification documents through your secure Candidate Document Portal.",
    "Not Interested": "You told us you are not interested in continuing. Your onboarding for this role has been closed.",
    "Awaiting Policy Acceptance": "Your documents are verified. Please reply \"YES, I AM INTERESTED\" to the Document Verification email to accept the company policy and complete your onboarding.",
    "Documents Submitted": "Thank you for submitting your documents. Our recruiter is currently reviewing and verifying them.",
    "Offer Letter Preparation": "Your documents have been approved! Our recruiter is preparing your Offer Letter.",
    "Offer Sent": "Your documents have been verified and your personalized Offer Letter has been sent to your email. Please review and click ACCEPT OFFER or REJECT OFFER.",
    "Offer Accepted": "Thank you for accepting the offer! Your official onboarding confirmation is being finalized.",
    "Offer Rejected": "You have rejected the offer. Your onboarding process for this role has been closed.",
    "Onboarding Details": "Your documents have been verified! Our HR team is finalizing your onboarding schedule and joining details.",
    "Onboarded": "Congratulations! You are officially onboarded. Our team will share joining instructions shortly.",
    "Joining Instructions Sent": "Please review your joining instructions and confirm your attendance for Day 1.",
    "Joining Confirmed": "Your joining is confirmed! We look forward to welcoming you on your joining date.",
    "Joined": "Welcome aboard! Your joining formalities are complete and you are officially part of the team.",
    "Rejected": "Thank you for interviewing with us. Unfortunately, we are not moving forward at this time.",
}


def get_workflow_state(app: Application) -> dict[str, Any]:
    snap = app.profile_snapshot or {}
    wf = snap.get("onboarding_workflow")
    return dict(wf) if isinstance(wf, dict) else {}


def _save_workflow_state(s: Session, app: Application, wf: dict[str, Any]) -> None:
    snap = dict(app.profile_snapshot or {})
    snap["onboarding_workflow"] = wf
    app.profile_snapshot = snap
    flag_modified(app, "profile_snapshot")
    s.flush()


def candidate_portal_token(ctx: AppContext, app: Application) -> str:
    exp = utcnow() + timedelta(days=90)
    return sign_p4_token(
        ctx.settings.approval_secret,
        kind="CAND_PORTAL",
        ref_id=app.id,
        application_id=app.id,
        actor=(app.reply_to_addr or "candidate").lower(),
        action="VIEW",
        version=1,
        expires_at=exp,
    )


def verify_candidate_portal_token(ctx: AppContext, token: str, app_id: str) -> bool:
    info = verify_p4_token(ctx.settings.approval_secret, token, check_expiry=True)
    return info is not None and info.kind == "CAND_PORTAL" and info.application_id == app_id


def candidate_portal_url(ctx: AppContext, app: Application) -> str:
    return link(ctx, f"/candidate/status/{app.id}", candidate_portal_token(ctx, app))


def candidate_documents_url(ctx: AppContext, app: Application) -> str:
    return link(ctx, f"/candidate/documents/{app.id}", candidate_portal_token(ctx, app))


def _base_vars(s: Session, ctx: AppContext, app: Application) -> dict[str, str]:
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    admins = authorized_admins(ctx)
    hr_contact = (admins[0] if admins else "") or ctx.settings.mailbox or "hr@vtabsquare.com"
    role_title = job.title if job else (app.job_id or "Open Role")
    return {
        "candidate_name": safe_name(cand.full_name if cand else None),
        "candidate_email": (cand.email if cand and cand.email else app.reply_to_addr) or "",
        "application_ref": app.id,
        "job_title": role_title,
        "designation": role_title,
        "hr_contact_email": hr_contact,
        "portal_url": candidate_portal_url(ctx, app),
        "upload_url": candidate_documents_url(ctx, app),
    }


def _ensure_not_declined(wf: dict[str, Any]) -> None:
    """Spec 3 & Offer Gate: a candidate who declined the policy or rejected the offer is locked out of further onboarding."""
    if wf.get("policy_status") == POLICY_DECLINED or wf.get("onboarding_locked"):
        raise ValueError("The candidate declined the company policy (Not Interested). "
                         "Document verification and onboarding are closed for this application.")
    if wf.get("offer_rejected_at") or wf.get("offer_status") == "REJECTED":
        raise ValueError("The candidate rejected the offer letter. "
                         "Onboarding workflow has been terminated for this application.")


def _dispatch_best_effort(ctx: AppContext, outbox_id: str | None = None) -> None:
    if not outbox_id:
        return
    try:
        dispatch_outbox(ctx, limit=10)
    except Exception:
        pass


def _recruiter_recipients(s: Session, ctx: AppContext, app: Application) -> list[str]:
    allowed = authorized_admins(ctx)
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    job_revs = [r.strip().lower() for r in (job.authorized_reviewers or []) if r and r.strip()] if job else []
    targets = [r for r in job_revs if r in allowed] or allowed
    return list(dict.fromkeys(targets))


def _notify_recruiter_status(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    status_label: str,
    joining_date: str = "",
    updated_at: str = "",
    job_title_override: str = "",
) -> list[str]:
    vars_ = _base_vars(s, ctx, app)
    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    vars_.update({
        "job_title": job_title_override or vars_["job_title"],
        "updated_status": status_label,
        "joining_date": joining_date or "Not specified",
        "updated_at": updated_at or utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        "dashboard_url": f"{base}/dashboard/{app.id}",
    })
    outbox_ids: list[str] = []
    for to in _recruiter_recipients(s, ctx, app):
        row = enqueue_email(
            s, ctx, template_key="recruiter_status_notification", to_addr=to, variables=vars_,
            idempotency_key=f"rec-status:{app.id}:{status_label}:{to}",
            category="EVALUATION", application=app, use_application_thread=True,
        )
        if row is not None:
            outbox_ids.append(row.id)
    return outbox_ids


def _append_history(wf: dict[str, Any], status: str, actor: str, note: str, outbox_id: str | None = None) -> None:
    history = list(wf.get("history") or [])
    history.append({
        "status": status,
        "at": utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        "by": actor,
        "note": note,
        "outbox_id": outbox_id,
    })
    wf["history"] = history


# --------------------------------------------------------------------------- Step 1: Recruiter Approve / Reject
def _resolve_policy_attachments(ctx: AppContext, s: Session, app: Application) -> list[dict[str, Any]]:
    from app.agents.policy_agreement import auto_generate_policy_agreement_from_profile

    personal = get_policy_agreement_attachment(ctx, s, app.id)
    if personal:
        return [personal]
    try:
        auto_generate_policy_agreement_from_profile(ctx, s, app, actor="system")
        personal = get_policy_agreement_attachment(ctx, s, app.id)
        if personal:
            return [personal]
    except Exception:
        pass
    return policy_attachments(ctx)


def send_document_verification_email(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    actor: str = "system",
) -> EmailOutbox | None:
    """Send Document Verification email with upload link (called automatically once policy is accepted)."""
    wf = get_workflow_state(app)
    if wf.get("not_interested_at") or wf.get("onboarding_locked"):
        return None
    if wf.get("doc_req_outbox_id"):
        return s.get(EmailOutbox, wf["doc_req_outbox_id"])
    now = utcnow()
    doc_deadline = wf.get("doc_deadline") or (now + timedelta(days=5)).strftime("%Y-%m-%d")
    vars_ = _base_vars(s, ctx, app)
    vars_["doc_deadline"] = doc_deadline
    policy_atts = _resolve_policy_attachments(ctx, s, app)
    vars_["policy_list"] = policy_list_text(policy_atts)
    to_addr = (app.reply_to_addr or vars_["candidate_email"]).strip().lower()
    if not to_addr:
        return None
    doc_row = enqueue_email(
        s, ctx, template_key="candidate_doc_verification", to_addr=to_addr, variables=vars_,
        idempotency_key=f"cand-doc-req:{app.id}", category="CANDIDATE_ONBOARDING", application=app,
        attachments=policy_atts or None,
    )
    wf["doc_req_outbox_id"] = doc_row.id if doc_row else None
    wf["doc_deadline"] = doc_deadline
    if wf.get("status") in ("Awaiting Policy Acceptance", "Policy Accepted", "Selected", ""):
        wf["status"] = "Documents Pending"
    _append_history(wf, "Documents Pending", actor, f"Document verification requested (due {doc_deadline})",
                    doc_row.id if doc_row else None)
    _save_workflow_state(s, app, wf)
    return doc_row


def select_candidate(
    s: Session,
    ctx: AppContext,
    app_id: str,
    *,
    actor: str = "recruiter",
    note: str = "",
) -> dict[str, Any]:
    """Approve candidate -> Selected + Policy Acceptance email (with Yes/Not Interested buttons & mockup PDF)."""
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    if app.state in ("REJECTED", "WITHDRAWN", "CLOSED"):
        raise ValueError(f"Cannot select candidate in state {app.state}.")

    wf = get_workflow_state(app)
    if wf.get("rejected_at"):
        raise ValueError("Candidate has already been rejected.")
    if wf.get("selected_at"):
        return {
            "status": wf.get("status", "Awaiting Policy Acceptance"),
            "already_selected": True,
            "outbox_ids": [x for x in (wf.get("selection_outbox_id"), wf.get("policy_offer_outbox_id"), wf.get("doc_req_outbox_id")) if x],
        }

    now = utcnow()
    now_iso = now.strftime("%Y-%m-%d %H:%M UTC")
    doc_deadline = (now + timedelta(days=5)).strftime("%Y-%m-%d")
    vars_ = _base_vars(s, ctx, app)
    vars_["note"] = note.strip()
    vars_["doc_deadline"] = doc_deadline
    policy_atts = _resolve_policy_attachments(ctx, s, app)
    vars_["policy_list"] = policy_list_text(policy_atts)
    from app.agents.policy_acceptance import ACCEPT, DECLINE, policy_decision_token
    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    vars_["policy_accept_url"] = f"{base}/candidate/policy/respond?token={policy_decision_token(ctx, app, ACCEPT)}"
    vars_["policy_decline_url"] = f"{base}/candidate/policy/respond?token={policy_decision_token(ctx, app, DECLINE)}"

    to_addr = (app.reply_to_addr or vars_["candidate_email"]).strip().lower()
    sel_row: EmailOutbox | None = None
    pol_row: EmailOutbox | None = None
    if to_addr:
        sel_row = enqueue_email(
            s, ctx, template_key="candidate_selected", to_addr=to_addr, variables=vars_,
            idempotency_key=f"cand-selected:{app.id}", category="CANDIDATE_ONBOARDING", application=app,
        )
        pol_row = enqueue_email(
            s, ctx, template_key="candidate_policy_offer", to_addr=to_addr, variables=vars_,
            idempotency_key=f"cand-policy-offer:{app.id}", category="CANDIDATE_ONBOARDING", application=app,
            attachments=policy_atts or None,
        )

    _append_history(wf, "Selected", actor, note.strip() or "Candidate approved by Recruiter", sel_row.id if sel_row else None)
    _append_history(wf, "Awaiting Policy Acceptance", actor, "Policy document sent for candidate acceptance",
                    pol_row.id if pol_row else None)
    wf.update({
        "status": "Awaiting Policy Acceptance",
        "selected_at": now_iso,
        "selected_by": actor,
        "selection_outbox_id": sel_row.id if sel_row else None,
        "policy_offer_outbox_id": pol_row.id if pol_row else None,
        "doc_req_outbox_id": None,
        "doc_deadline": doc_deadline,
        "policy_status": POLICY_PENDING,
        "policy_requested_at": now_iso,
        "policy_request_message_id": pol_row.rfc822_message_id if pol_row else None,
        "policy_documents": [a["filename"] for a in policy_atts],
        "documents": wf.get("documents") or {},
    })
    _save_workflow_state(s, app, wf)
    record_event(
        s, "CANDIDATE_SELECTED", application_id=app.id, actor=actor,
        payload={"status": "Awaiting Policy Acceptance", "selection_outbox_id": sel_row.id if sel_row else None,
                 "policy_offer_outbox_id": pol_row.id if pol_row else None, "note": note[:300]},
    )
    try:
        publish_status(app.id, "Awaiting Policy Acceptance", stage="SELECTION",
                       detail="Candidate selected; policy acceptance requested")
    except Exception:
        pass
    outbox_ids = [x.id for x in (sel_row, pol_row) if x is not None]
    return {"status": "Awaiting Policy Acceptance", "already_selected": False, "outbox_ids": outbox_ids}


def reject_candidate(
    s: Session,
    ctx: AppContext,
    app_id: str,
    *,
    actor: str = "recruiter",
    note: str = "",
) -> dict[str, Any]:
    """Reject candidate after interview -> Rejected + professional rejection email; locks onboarding."""
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    wf = get_workflow_state(app)
    if wf.get("selected_at"):
        raise ValueError("Candidate has already been selected; cannot reject via post-interview selection.")
    if wf.get("rejected_at"):
        return {"status": "Rejected", "already_rejected": True, "outbox_id": wf.get("rejection_outbox_id")}

    now_iso = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    vars_ = _base_vars(s, ctx, app)
    vars_["note"] = note.strip()
    to_addr = (app.reply_to_addr or vars_["candidate_email"]).strip().lower()
    rej_row: EmailOutbox | None = None
    if to_addr:
        rej_row = enqueue_email(
            s, ctx, template_key="candidate_rejected", to_addr=to_addr, variables=vars_,
            idempotency_key=f"cand-rejected:{app.id}", category="CANDIDATE_INFO", application=app,
        )

    _append_history(wf, "Rejected", actor, note.strip() or "Candidate rejected after interview", rej_row.id if rej_row else None)
    wf.update({
        "status": "Rejected",
        "rejected_at": now_iso,
        "rejected_by": actor,
        "rejection_outbox_id": rej_row.id if rej_row else None,
    })
    _save_workflow_state(s, app, wf)
    record_event(
        s, "CANDIDATE_REJECTED_POST_INTERVIEW", application_id=app.id, actor=actor,
        payload={"status": "Rejected", "outbox_id": rej_row.id if rej_row else None, "note": note[:300]},
    )
    try:
        publish_status(app.id, "Rejected", stage="SELECTION", detail="Candidate rejected after interview")
    except Exception:
        pass
    return {"status": "Rejected", "already_rejected": False, "outbox_id": rej_row.id if rej_row else None}


# --------------------------------------------------------------------------- Step 2 & 3: Document Upload & Verification
def _validate_doc_bytes(filename: str, data: bytes) -> tuple[str, str]:
    import os
    ext = os.path.splitext((filename or "").strip())[1].lower()
    if ext not in ALLOWED_DOC_EXTS:
        raise ValueError("Invalid file type. Only PDF, JPG, and PNG files are allowed.")
    if not data:
        raise ValueError("Uploaded file is empty.")
    if len(data) > MAX_DOC_BYTES:
        raise ValueError("File exceeds maximum allowed size of 10 MB.")
    if ext == ".pdf" and not data.lstrip().startswith(b"%PDF"):
        raise ValueError("Invalid PDF file contents.")
    if ext in (".jpg", ".jpeg") and not data.startswith(b"\xff\xd8\xff"):
        raise ValueError("Invalid JPG/JPEG file contents.")
    if ext == ".png" and not data.startswith(b"\x89PNG"):
        raise ValueError("Invalid PNG file contents.")
    return ext, ALLOWED_DOC_EXTS[ext]


def upload_candidate_document(
    s: Session,
    ctx: AppContext,
    app_id: str,
    doc_key: str,
    filename: str,
    data: bytes,
) -> dict[str, Any]:
    """Validate and securely store a candidate verification document in private storage."""
    if doc_key not in DOC_LABELS:
        raise ValueError(f"Unknown document type '{doc_key}'.")
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    wf = get_workflow_state(app)
    if not wf.get("selected_at") or wf.get("rejected_at"):
        raise ValueError("Document upload is only available for selected candidates.")
    _ensure_not_declined(wf)
    if wf.get("documents_verified"):
        raise ValueError("Documents have already been verified.")

    ext, mime = _validate_doc_bytes(filename, data)
    safe_orig = "".join(ch for ch in (filename or f"{doc_key}{ext}") if ch.isalnum() or ch in "._- ")[:120] or f"{doc_key}{ext}"
    storage_key = f"candidate_docs/{app.id}/{doc_key}_{uuid.uuid4().hex[:10]}{ext}"
    ctx.storage.put(storage_key, data, mime)

    docs = dict(wf.get("documents") or {})
    docs[doc_key] = {
        "key": doc_key,
        "label": DOC_LABELS[doc_key],
        "filename": safe_orig,
        "storage_key": storage_key,
        "mime": mime,
        "size_bytes": len(data),
        "status": "UPLOADED",
        "uploaded_at": utcnow().strftime("%Y-%m-%d %H:%M UTC"),
        "note": "",
    }
    wf["documents"] = docs
    _save_workflow_state(s, app, wf)
    record_event(
        s, "CANDIDATE_DOCUMENT_UPLOADED", application_id=app.id, actor="candidate",
        payload={"doc_key": doc_key, "filename": safe_orig, "size_bytes": len(data)},
    )
    out = dict(docs[doc_key])
    all_uploaded = all((docs.get(k) or {}).get("status") in ("UPLOADED", "VERIFIED") for k in REQUIRED_DOC_KEYS)
    if all_uploaded and not wf.get("documents_submitted"):
        sub_res = submit_candidate_documents(s, ctx, app_id)
        out["auto_submitted"] = True
        out["outbox_ids"] = sub_res.get("outbox_ids") or []
    return out


def submit_candidate_documents(s: Session, ctx: AppContext, app_id: str) -> dict[str, Any]:
    """Finalize candidate document submission, set Documents Submitted, and notify recruiter."""
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    wf = get_workflow_state(app)
    if not wf.get("selected_at") or wf.get("rejected_at"):
        raise ValueError("Document submission is only available for selected candidates.")
    _ensure_not_declined(wf)
    docs = dict(wf.get("documents") or {})
    missing = [DOC_LABELS[k] for k in REQUIRED_DOC_KEYS if not docs.get(k) or docs[k].get("status") == "CORRECTION_REQUIRED"]
    if missing:
        raise ValueError("Please upload all required documents before submitting: " + ", ".join(missing))
    if wf.get("documents_submitted"):
        return {"status": wf.get("status", "Documents Submitted"), "outbox_ids": [], "already_submitted": True}

    sub_count = int(wf.get("doc_submission_count") or 0) + 1
    now_iso = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    vars_ = _base_vars(s, ctx, app)
    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    vars_["dashboard_url"] = f"{base}/dashboard/{app.id}"
    vars_["doc_count"] = str(len(docs))

    admins = authorized_admins(ctx)
    outbox_ids: list[str] = []
    for to in admins:
        row = enqueue_email(
            s, ctx, template_key="recruiter_docs_submitted", to_addr=to, variables=vars_,
            idempotency_key=f"rec-docs-sub:{app.id}:v{sub_count}:{to}",
            category="EVALUATION", application=app, use_application_thread=True,
        )
        if row is not None:
            outbox_ids.append(row.id)

    wf["documents_submitted"] = True
    wf["documents_submitted_at"] = now_iso
    wf["doc_submission_count"] = sub_count
    wf["status"] = "Documents Submitted"
    _append_history(wf, "Documents Submitted", "candidate", f"Submitted {len(docs)} verification document(s)", outbox_ids[0] if outbox_ids else None)
    _save_workflow_state(s, app, wf)
    record_event(
        s, "CANDIDATE_DOCUMENTS_SUBMITTED", application_id=app.id, actor="candidate",
        payload={"submission_number": sub_count, "doc_count": len(docs), "outbox_ids": outbox_ids},
    )
    try:
        publish_status(app.id, "Documents Submitted", stage="DOCUMENTS", detail="Candidate submitted documents")
    except Exception:
        pass
    return {"status": "Documents Submitted", "outbox_ids": outbox_ids}


def verify_candidate_documents(
    s: Session,
    ctx: AppContext,
    app_id: str,
    action: str,
    *,
    actor: str = "recruiter",
    doc_key: str = "",
    correction_docs: list[str] | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Recruiter verifies submitted documents: APPROVE | APPROVE_ONE | REQUEST_CORRECTION | REJECT."""
    act = (action or "").strip().upper()
    if act not in ("APPROVE", "APPROVE_ONE", "REQUEST_CORRECTION", "REJECT"):
        raise ValueError("Invalid verification action.")
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    wf = get_workflow_state(app)
    _ensure_not_declined(wf)
    docs = dict(wf.get("documents") or {})
    all_uploaded = all((docs.get(k) or {}).get("status") in ("UPLOADED", "VERIFIED") for k in REQUIRED_DOC_KEYS)
    if not wf.get("documents_submitted"):
        if all_uploaded:
            wf["documents_submitted"] = True
        else:
            raise ValueError("Candidate has not submitted documents yet.")
    vars_ = _base_vars(s, ctx, app)
    vars_["note"] = note.strip()
    to_addr = (app.reply_to_addr or vars_["candidate_email"]).strip().lower()
    outbox_id: str | None = None

    if act == "APPROVE_ONE":
        if doc_key not in DOC_LABELS or doc_key not in docs:
            raise ValueError("Selected document has not been uploaded.")
        docs[doc_key]["status"] = "VERIFIED"
        docs[doc_key]["note"] = note.strip()
        wf["documents"] = docs
        all_verified = all((docs.get(k) or {}).get("status") == "VERIFIED" for k in REQUIRED_DOC_KEYS)
        if all_verified:
            wf["documents_verified"] = True
            wf["documents_verified_at"] = utcnow().strftime("%Y-%m-%d %H:%M UTC")
            wf["documents_verified_by"] = actor
            _save_workflow_state(s, app, wf)
            record_event(s, "DOCUMENTS_APPROVED", application_id=app.id, actor=actor, payload={"note": note[:300]})
            return complete_onboarding_if_ready(s, ctx, app, actor=actor)
        _save_workflow_state(s, app, wf)
        record_event(s, "DOCUMENT_APPROVED", application_id=app.id, actor=actor, payload={"doc_key": doc_key})
        return {"status": wf.get("status", "Documents Submitted"), "outbox_id": None}

    if act == "APPROVE":
        for k, d in docs.items():
            d["status"] = "VERIFIED"
        wf["documents"] = docs
        wf["documents_verified"] = True
        wf["documents_verified_at"] = utcnow().strftime("%Y-%m-%d %H:%M UTC")
        wf["documents_verified_by"] = actor
        _save_workflow_state(s, app, wf)
        record_event(s, "DOCUMENTS_APPROVED", application_id=app.id, actor=actor, payload={"note": note[:300]})
        return complete_onboarding_if_ready(s, ctx, app, actor=actor)

    if act == "REQUEST_CORRECTION":
        targets = [k for k in (correction_docs or []) if k in DOC_LABELS]
        if not targets:
            raise ValueError("Select at least one document that requires correction.")
        for k in targets:
            if k in docs:
                docs[k]["status"] = "CORRECTION_REQUIRED"
                docs[k]["note"] = note.strip()
            else:
                docs[k] = {"key": k, "label": DOC_LABELS[k], "filename": "", "status": "CORRECTION_REQUIRED", "note": note.strip()}
        wf["documents"] = docs
        wf["documents_submitted"] = False
        wf["documents_verified"] = False
        corr_num = int(wf.get("doc_correction_count") or 0) + 1
        wf["doc_correction_count"] = corr_num
        wf["status"] = "Documents Pending"
        doc_names = ", ".join(DOC_LABELS[k] for k in targets)
        vars_["correction_list"] = "\n".join(f"- {DOC_LABELS[k]}" for k in targets)
        vars_["correction_reason"] = note.strip() or "Please re-upload a clear, valid copy."
        if to_addr:
            row = enqueue_email(
                s, ctx, template_key="candidate_doc_correction", to_addr=to_addr, variables=vars_,
                idempotency_key=f"cand-doc-corr:{app.id}:v{corr_num}", category="CANDIDATE_ONBOARDING", application=app,
            )
            outbox_id = row.id if row else None
        _append_history(wf, "Documents Pending", actor, f"Correction requested for: {doc_names}", outbox_id)
        _save_workflow_state(s, app, wf)
        record_event(s, "DOCUMENTS_CORRECTION_REQUESTED", application_id=app.id, actor=actor,
                     payload={"documents": targets, "note": note[:300], "outbox_id": outbox_id})
        try:
            publish_status(app.id, "Documents Pending", stage="DOCUMENTS", detail="Document correction requested")
        except Exception:
            pass
        return {"status": "Documents Pending", "outbox_id": outbox_id}

    # REJECT
    for k, d in docs.items():
        d["status"] = "REJECTED"
    wf["documents"] = docs
    wf["documents_verified"] = False
    wf["rejected_at"] = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    wf["rejected_by"] = actor
    wf["status"] = "Rejected"
    if to_addr:
        row = enqueue_email(
            s, ctx, template_key="candidate_rejected", to_addr=to_addr, variables=vars_,
            idempotency_key=f"cand-doc-rej:{app.id}", category="CANDIDATE_INFO", application=app,
        )
        outbox_id = row.id if row else None
    _append_history(wf, "Rejected", actor, note.strip() or "Documents rejected during verification", outbox_id)
    _save_workflow_state(s, app, wf)
    record_event(s, "DOCUMENTS_REJECTED", application_id=app.id, actor=actor, payload={"note": note[:300], "outbox_id": outbox_id})
    try:
        publish_status(app.id, "Rejected", stage="DOCUMENTS", detail="Documents rejected")
    except Exception:
        pass
    return {"status": "Rejected", "outbox_id": outbox_id}


# --------------------------------------------------------------------------- Step 4 & 6: Onboarding Form & Final Approval
def default_onboarding_form(s: Session, ctx: AppContext, app: Application) -> dict[str, str]:
    """Auto-populate onboarding form fields from Candidate, JobOpening, Role KB, and saved details."""
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    wf = get_workflow_state(app)
    saved = dict(wf.get("onboarding_details") or {})
    role_title = job.title if job else (app.job_id or "Open Role")
    kb = get_role_kb(s, app.job_id) if app.job_id else None
    dept = (kb.department if kb and getattr(kb, "department", None) else "") or "Engineering & Technology"
    admins = authorized_admins(ctx)
    hr_email = (admins[0] if admins else "") or ctx.settings.mailbox or "hr@vtabsquare.com"
    now = utcnow()

    defaults = {
        "candidate_name": safe_name(cand.full_name if cand else None),
        "candidate_email": (cand.email if cand and cand.email else app.reply_to_addr) or "",
        "application_id": app.id,
        "applied_role": role_title,
        "verified_doc_status": "Verified" if wf.get("documents_verified") else ("Submitted" if wf.get("documents_submitted") else "Pending"),
        "role_designation": saved.get("role_designation") or role_title,
        "department": saved.get("department") or dept,
        "joining_date": saved.get("joining_date") or (now + timedelta(days=14)).strftime("%Y-%m-%d"),
        "work_location": saved.get("work_location") or "Remote",
        "reporting_manager": saved.get("reporting_manager") or "HR / Reporting Manager",
        "reporting_manager_contact": saved.get("reporting_manager_contact") or hr_email,
        "required_documents": saved.get("required_documents") or "Aadhaar Card; 10th / 12th Marksheet; Degree / Graduation Certificate",
        "onboarding_instructions": saved.get("onboarding_instructions") or "Please report at 9:30 AM on your joining date for induction, badge issuance, and IT setup.",
        "document_submission_method": saved.get("document_submission_method") or "Submitted & Verified via VTAB Candidate Document Portal",
        "hr_contact_email": saved.get("hr_contact_email") or hr_email,
        "document_submission_deadline": saved.get("document_submission_deadline") or wf.get("doc_deadline") or (now + timedelta(days=5)).strftime("%Y-%m-%d"),
        "candidate_response_deadline": saved.get("candidate_response_deadline") or (now + timedelta(days=7)).strftime("%Y-%m-%d"),
    }
    return defaults


STATUS_AWAITING_POLICY = "Awaiting Policy Acceptance"


def policy_gate_open(ctx: AppContext, wf: dict[str, Any]) -> bool:
    """True when final onboarding may proceed as far as the company policy is concerned."""
    if wf.get("policy_status") == POLICY_DECLINED:
        return False
    if not ctx.settings.require_policy_acceptance or not wf.get("policy_status"):
        return True  # policy not required, or a selection made before the policy workflow existed
    return wf.get("policy_status") == POLICY_ACCEPTED


def complete_onboarding_if_ready(s: Session, ctx: AppContext, app: Application, *, actor: str) -> dict[str, Any]:
    """Automated Offer Letter Preparation after document verification (held until policy accepted), then onboarding on Offer Accept."""
    from app.agents.offer_letter import prepare_offer_letter

    wf = get_workflow_state(app)
    if wf.get("onboarded_at") or not wf.get("documents_verified"):
        return {"status": wf.get("status") or "", "outbox_id": None, "onboarded": bool(wf.get("onboarded_at"))}
    _ensure_not_declined(wf)
    if not policy_gate_open(ctx, wf):
        if wf.get("status") != STATUS_AWAITING_POLICY:
            wf["status"] = STATUS_AWAITING_POLICY
            _append_history(wf, STATUS_AWAITING_POLICY, actor,
                            "Documents verified - offer letter preparation will unlock once the candidate accepts "
                            "the company policy")
            _save_workflow_state(s, app, wf)
            record_event(s, "ONBOARDING_AWAITING_POLICY", application_id=app.id, actor=actor,
                         payload={"policy_status": wf.get("policy_status")})
        return {"status": STATUS_AWAITING_POLICY, "outbox_id": None, "awaiting_policy": True}
    if wf.get("offer_status") == "ACCEPTED":
        return approve_and_send_onboarding(s, ctx, app.id, default_onboarding_form(s, ctx, app), actor=actor)
    return prepare_offer_letter(s, ctx, app, actor=actor)


def approve_and_send_onboarding(
    s: Session,
    ctx: AppContext,
    app_id: str,
    form_data: dict[str, str],
    *,
    actor: str = "recruiter",
) -> dict[str, Any]:
    """Save onboarding details, mark Onboarded, and send 'Congratulations! You Are Officially Onboarded'."""
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    wf = get_workflow_state(app)
    if not wf.get("documents_verified"):
        raise ValueError("Documents must be verified before approving onboarding.")
    if wf.get("onboarded_at"):
        return {"status": wf.get("status", "Onboarded"), "already_onboarded": True, "outbox_id": wf.get("onboarded_outbox_id")}
    _ensure_not_declined(wf)
    # Spec 3 gating: no final onboarding without the candidate's policy acceptance. Selections made before the
    # policy workflow existed carry no policy_status and are not blocked.
    if not policy_gate_open(ctx, wf):
        raise ValueError(
            "The candidate has not accepted the company policy yet. Onboarding can be approved only after they "
            "reply \"YES, I AM INTERESTED\" (or a recruiter records their acceptance on this page)."
        )

    required = ("role_designation", "joining_date", "work_location", "reporting_manager", "onboarding_instructions", "hr_contact_email")
    missing = [k for k in required if not (form_data.get(k) or "").strip()]
    if missing:
        raise ValueError("Please fill all required onboarding fields: " + ", ".join(missing))

    details = {k: (form_data.get(k) or "").strip() for k in (
        "role_designation", "department", "joining_date", "work_location",
        "reporting_manager", "reporting_manager_contact", "required_documents",
        "onboarding_instructions", "document_submission_method", "hr_contact_email",
        "document_submission_deadline", "candidate_response_deadline",
    )}
    now_iso = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    vars_ = _base_vars(s, ctx, app)
    vars_.update(details)
    vars_["job_title"] = details["role_designation"] or vars_["job_title"]

    to_addr = (app.reply_to_addr or vars_["candidate_email"]).strip().lower()
    row: EmailOutbox | None = None
    if to_addr:
        from app.agents.offer_letter import get_offer_letter_attachment
        onb_attachments = _resolve_policy_attachments(ctx, s, app) + get_offer_letter_attachment(ctx, s, app.id)
        row = enqueue_email(
            s, ctx, template_key="candidate_officially_onboarded", to_addr=to_addr, variables=vars_,
            attachments=onb_attachments,
            idempotency_key=f"cand-onboarded:{app.id}", category="CANDIDATE_ONBOARDING", application=app,
        )
    rec_outbox_ids = _notify_recruiter_status(
        s, ctx, app, status_label="Onboarded", joining_date=details["joining_date"],
        updated_at=now_iso, job_title_override=details["role_designation"],
    )

    _append_history(wf, "Onboarded", actor, f"Onboarded for {details['role_designation']} (Joining: {details['joining_date']})", row.id if row else None)
    try:
        from sqlalchemy import update as _sa_update
        from app.db.models import SchedulingReminder
        s.execute(
            _sa_update(SchedulingReminder)
            .where(SchedulingReminder.application_id == app.id, SchedulingReminder.status == "PENDING")
            .values(status="SKIPPED")
        )
    except Exception:
        pass
    wf.update({
        "status": "Onboarded",
        "onboarding_details": details,
        "onboarding_initiated_at": now_iso,
        "onboarding_initiated_by": actor,
        "onboarded_at": now_iso,
        "onboarded_by": actor,
        "onboarded_outbox_id": row.id if row else None,
    })
    _save_workflow_state(s, app, wf)
    record_event(
        s, "CANDIDATE_ONBOARDED", application_id=app.id, actor=actor,
        payload={"status": "Onboarded", "joining_date": details["joining_date"], "outbox_id": row.id if row else None,
                 "recruiter_outbox_ids": rec_outbox_ids},
    )
    try:
        publish_status(app.id, "Onboarded", stage="ONBOARDING", detail="Candidate officially onboarded")
    except Exception:
        pass
    outbox_ids = ([row.id] if row else []) + rec_outbox_ids
    return {"status": "Onboarded", "already_onboarded": False, "outbox_id": row.id if row else None, "outbox_ids": outbox_ids}


def update_joining_status(
    s: Session,
    ctx: AppContext,
    app_id: str,
    new_status: str,
    *,
    actor: str = "recruiter",
    note: str = "",
) -> dict[str, Any]:
    """Update further joining progress (Onboarded -> Joining Instructions Sent -> Joining Confirmed -> Joined)."""
    if new_status not in JOINING_STATUSES:
        raise ValueError(f"Unsupported joining status: {new_status}")
    app = s.get(Application, app_id)
    if app is None:
        raise ValueError("Application not found.")
    wf = get_workflow_state(app)
    if not wf.get("onboarded_at"):
        raise ValueError("Candidate must be Onboarded before updating joining progress.")
    cur_status = wf.get("status")
    if cur_status == new_status:
        return {"status": new_status, "unchanged": True, "outbox_id": None}

    vars_ = _base_vars(s, ctx, app)
    details = wf.get("onboarding_details") or {}
    vars_["job_title"] = details.get("role_designation") or vars_["job_title"]
    vars_["status"] = new_status
    vars_["next_steps"] = STATUS_NEXT_STEPS.get(new_status, "Please check your candidate portal for updates.")
    vars_["note"] = note.strip()
    vars_["note_line"] = f"Note from HR   : {note.strip()}" if note.strip() else ""

    step_num = len(wf.get("history") or []) + 1
    now_iso = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    to_addr = (app.reply_to_addr or vars_["candidate_email"]).strip().lower()
    row: EmailOutbox | None = None
    if to_addr:
        row = enqueue_email(
            s, ctx, template_key="candidate_onboarding_status", to_addr=to_addr, variables=vars_,
            idempotency_key=f"cand-join-status:{app.id}:{step_num}:{new_status}",
            category="CANDIDATE_ONBOARDING", application=app,
        )
    rec_outbox_ids: list[str] = []
    if new_status in ("Onboarded", "Joined"):
        rec_outbox_ids = _notify_recruiter_status(
            s, ctx, app, status_label=new_status,
            joining_date=details.get("joining_date", ""),
            updated_at=now_iso,
            job_title_override=details.get("role_designation", ""),
        )

    _append_history(wf, new_status, actor, note.strip() or f"Joining status updated to {new_status}", row.id if row else None)
    wf["status"] = new_status
    _save_workflow_state(s, app, wf)
    record_event(
        s, "JOINING_STATUS_UPDATED", application_id=app.id, actor=actor,
        payload={"from": cur_status, "to": new_status, "outbox_id": row.id if row else None,
                 "recruiter_outbox_ids": rec_outbox_ids, "note": note[:300]},
    )
    try:
        publish_status(app.id, new_status, stage="JOINING", detail=f"Status updated to {new_status}")
    except Exception:
        pass
    outbox_ids = ([row.id] if row else []) + rec_outbox_ids
    return {"status": new_status, "unchanged": False, "outbox_id": row.id if row else None, "outbox_ids": outbox_ids}


def retry_onboarding_email(s: Session, app_id: str, outbox_id: str, *, actor: str = "recruiter") -> bool:
    """Allow Recruiter/Admin to retry a DEAD or errored selection/onboarding email."""
    row = s.get(EmailOutbox, outbox_id)
    if row is None or row.application_id != app_id:
        return False
    if row.status != "DEAD" and not (row.status == "PENDING" and row.last_error):
        return False
    row.status = "PENDING"
    row.attempts = 0
    row.next_attempt_at = utcnow()
    row.last_error = None
    s.flush()
    record_event(s, "ONBOARDING_EMAIL_RETRIED", application_id=app_id, actor=actor, payload={"outbox_id": outbox_id})
    return True


def _offer_summary(s: Session, app: Application, wf: dict[str, Any]) -> dict[str, Any]:
    from app.agents.offer_letter import get_active_offer_letter, resolve_offer_details

    ofr = get_active_offer_letter(s, app.id)
    if ofr is None:
        ready_for_prep = bool(wf.get("documents_verified")) and not wf.get("rejected_at")
        return {
            "exists": False,
            "preparation": ready_for_prep,
            "previewed": bool(wf.get("offer_previewed")),
            "joining_date": wf.get("offer_joining_date") or (wf.get("onboarding_details") or {}).get("joining_date") or "",
            "preview_joining_date": wf.get("offer_preview_joining_date") or "",
            "status": wf.get("offer_status") or ("PREPARATION" if ready_for_prep else ""),
            "offer_id": "",
            "version": 0,
            "filename": wf.get("offer_preview_filename") or "",
            "details": {},
        }
    return {
        "exists": True,
        "preparation": False,
        "previewed": True,
        "joining_date": (ofr.details_json or {}).get("joining_date") or wf.get("offer_joining_date") or "",
        "preview_joining_date": (ofr.details_json or {}).get("joining_date") or "",
        "offer_id": ofr.id,
        "version": ofr.offer_version,
        "status": ofr.status,
        "filename": ofr.filename,
        "issued_at": ofr.issued_at.strftime("%Y-%m-%d %H:%M UTC") if ofr.issued_at else "",
        "expires_at": ofr.expires_at.strftime("%Y-%m-%d %H:%M UTC") if ofr.expires_at else "",
        "decided_at": ofr.decided_at.strftime("%Y-%m-%d %H:%M UTC") if ofr.decided_at else "",
        "details": dict(ofr.details_json or {}),
    }


def _officehub_sync_view(s: Session, app: Application) -> dict[str, Any] | None:
    from app.integrations.officehub import sync_view

    return sync_view(s, app)


def onboarding_view(s: Session, ctx: AppContext, app: Application, *, interview_completed: bool = False) -> dict[str, Any]:
    """Return synchronized 9-step state, documents, auto-populated form, and email history."""
    wf = get_workflow_state(app)
    docs_map = dict(wf.get("documents") or {})
    doc_items = []
    for d in REQUIRED_DOCUMENTS:
        uploaded = docs_map.get(d["key"]) or {}
        doc_items.append({
            "key": d["key"],
            "label": d["label"],
            "required": d["required"],
            "filename": uploaded.get("filename") or "",
            "storage_key": uploaded.get("storage_key") or "",
            "size_bytes": uploaded.get("size_bytes") or 0,
            "status": uploaded.get("status") or "PENDING",
            "uploaded_at": uploaded.get("uploaded_at") or "",
            "note": uploaded.get("note") or "",
        })

    # Determine 9-step UI progression (Policy Document -> Documents Pending -> Document Verification -> Offer Letter Release -> Onboarded)
    cur = wf.get("status") or ("Recruiter Approval Pending" if interview_completed else "")
    step_num = 1
    if wf.get("offer_rejected_at") or cur == "Offer Rejected":
        step_num = 8
    elif wf.get("rejected_at"):
        step_num = 3
    elif cur in ("Onboarded", "Joining Instructions Sent", "Joining Confirmed", "Joined") or wf.get("onboarded_at"):
        step_num = 9
    elif cur in ("Offer Letter Preparation", "Offer Sent", "Offer Accepted") or wf.get("documents_verified"):
        step_num = 8
    elif wf.get("documents_submitted") or cur == "Documents Submitted":
        step_num = 6
    elif wf.get("policy_status") == POLICY_ACCEPTED or cur == "Policy Accepted" or (wf.get("selected_at") and not wf.get("policy_status")):
        step_num = 5
    elif wf.get("selected_at") or cur in ("Selected", "Documents Pending"):
        step_num = 4
    elif interview_completed:
        step_num = 2

    nine_steps = [
        {"n": 1, "label": "Interview Completed"},
        {"n": 2, "label": "Manual Review" if cur == "Manual Review" or wf.get("ai_routed_session")
                          and (wf.get("ai_evaluation") or {}).get("manual_review_required")
         else "Recruiter Approval Pending"},
        {"n": 3, "label": "Rejected" if (wf.get("rejected_at") and not wf.get("offer_rejected_at")) else "Selected"},
        {"n": 4, "label": "Policy Document"},
        {"n": 5, "label": "Documents Pending"},
        {"n": 6, "label": "Documents Submitted"},
        {"n": 7, "label": "Document Verification"},
        {"n": 8, "label": "Offer Letter Release"},
        {"n": 9, "label": "Onboarded"},
    ]
    for st_item in nine_steps:
        if wf.get("offer_rejected_at") or cur == "Offer Rejected":
            if st_item["n"] < 8:
                st_item["state"] = "done"
            elif st_item["n"] == 8:
                st_item["state"] = "rejected"
            else:
                st_item["state"] = "locked"
        elif wf.get("rejected_at") and st_item["n"] > 3:
            st_item["state"] = "locked"
        elif st_item["n"] < step_num or (step_num >= 9 and st_item["n"] == 9):
            st_item["state"] = "done"
        elif st_item["n"] == step_num:
            st_item["state"] = "rejected" if (wf.get("rejected_at") and st_item["n"] == 3) else "active"
        else:
            st_item["state"] = "locked"

    emails = list(
        s.scalars(
            select(EmailOutbox)
            .where(
                EmailOutbox.application_id == app.id,
                EmailOutbox.template_key.in_((
                    "candidate_selected",
                    "candidate_rejected",
                    "candidate_doc_verification",
                    "candidate_doc_correction",
                    "recruiter_docs_submitted",
                    "recruiter_status_notification",
                    "candidate_officially_onboarded",
                    "candidate_onboarding_status",
                    "candidate_offer_letter",
                    "recruiter_offer_notice",
                    "recruiter_policy_notice",
                    "p4_onboarding_invitation",
                    "p4_onboarding_reminder",
                )),
            )
            .order_by(EmailOutbox.created_at.desc())
        ).all()
    )

    return {
        "status": wf.get("status") or ("Recruiter Approval Pending" if interview_completed else ""),
        "interview_completed": interview_completed,
        "selected": bool(wf.get("selected_at")),
        "rejected": bool(wf.get("rejected_at")),
        "documents_submitted": bool(wf.get("documents_submitted")),
        "all_docs_uploaded": all((docs_map.get(k) or {}).get("status") in ("UPLOADED", "VERIFIED") for k in REQUIRED_DOC_KEYS),
        "documents_verified": bool(wf.get("documents_verified")),
        "onboarded": bool(wf.get("onboarded_at")),
        "policy": {
            "status": wf.get("policy_status") or "",
            "required": bool(wf.get("policy_status")) and ctx.settings.require_policy_acceptance,
            "accepted": wf.get("policy_status") == POLICY_ACCEPTED,
            "declined": wf.get("policy_status") == POLICY_DECLINED,
            "pending": wf.get("policy_status") == POLICY_PENDING,
            "requested_at": wf.get("policy_requested_at") or "",
            "decided_at": wf.get("policy_accepted_at") or wf.get("policy_declined_at") or "",
            "decided_by": wf.get("policy_decided_by") or "",
            "source": wf.get("policy_decision_source") or "",
            "documents": list(wf.get("policy_documents") or []),
        },
        "not_interested": wf.get("policy_status") == POLICY_DECLINED,
        "offer": _offer_summary(s, app, wf),
        "officehub_sync": _officehub_sync_view(s, app),
        "doc_deadline": wf.get("doc_deadline") or "",
        "documents": doc_items,
        "form": default_onboarding_form(s, ctx, app),
        "onboarding_details": wf.get("onboarding_details") or {},
        "joining_statuses": list(JOINING_STATUSES),
        "nine_steps": nine_steps,
        "history": list(reversed(wf.get("history") or [])),
        "next_steps": STATUS_NEXT_STEPS.get(wf.get("status") or "", ""),
        "portal_url": candidate_portal_url(ctx, app),
        "upload_url": candidate_documents_url(ctx, app),
        "emails": [
            {
                "id": e.id,
                "template_key": e.template_key,
                "subject": e.subject,
                "to_addr": e.to_addr,
                "status": e.status,
                "attempts": e.attempts,
                "last_error": e.last_error or "",
                "created_at": e.created_at,
                "sent_at": e.sent_at,
            }
            for e in emails
        ],
    }
