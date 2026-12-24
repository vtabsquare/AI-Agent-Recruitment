"""Automated Offer Letter PDF generation, signed Accept/Reject workflow, and onboarding trigger."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.agents.communication import enqueue_email
from app.agents.policy_agreement import _build_pdf, _center_x, _pdf_esc, _wrap_text, get_active_policy_agreement
from app.context import AppContext
from app.db.models import Application, Candidate, CandidateOfferLetter, EmailOutbox, JobOpening, new_id
from app.services.workflow import audit, record_event

OFFER_ACCEPT = "ACCEPT"
OFFER_REJECT = "REJECT"

STATUS_OFFER_PREP = "Offer Letter Preparation"
STATUS_OFFER_SENT = "Offer Sent"
STATUS_OFFER_ACCEPTED = "Offer Accepted"
STATUS_OFFER_REJECTED = "Offer Rejected"

_JOINING_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _clean(val: Any) -> str:
    return str(val or "").strip()


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _b64u_decode(s: str) -> bytes:
    pad = "=" * ((4 - len(s) % 4) % 4)
    return base64.urlsafe_b64decode(s + pad)


def sign_offer_decision_token(
    ctx: AppContext,
    app_id: str,
    offer_id: str,
    decision: str,
    *,
    ttl_seconds: int | None = None,
) -> str:
    """Create an HMAC-signed token bound to application_id, offer_id, and decision."""
    ttl = ttl_seconds if ttl_seconds is not None else max(3600, int(ctx.settings.offer_expiry_hours) * 3600)
    payload = _b64u_encode(
        json.dumps(
            {
                "app_id": app_id,
                "offer_id": offer_id,
                "decision": decision,
                "exp": int(time.time()) + ttl,
            },
            separators=(",", ":"),
        ).encode()
    )
    sig = hmac.new(ctx.settings.approval_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_offer_decision_token(ctx: AppContext, token: str) -> tuple[str, str, str] | None:
    """Verify signed offer decision token -> (app_id, offer_id, decision) or None if invalid/expired."""
    if not token or "." not in token:
        return None
    payload, sig = token.split(".", 1)
    expected = hmac.new(ctx.settings.approval_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64u_decode(payload).decode())
    except Exception:
        return None
    app_id = _clean(data.get("app_id"))
    offer_id = _clean(data.get("offer_id"))
    decision = _clean(data.get("decision")).upper()
    exp = int(data.get("exp") or 0)
    if not app_id or not offer_id or decision not in (OFFER_ACCEPT, OFFER_REJECT):
        return None
    if exp < int(time.time()):
        return None
    return app_id, offer_id, decision


def resolve_offer_details(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    joining_date_override: str = "",
) -> dict[str, str]:
    """Assemble verified & HR-approved employment details for an offer letter without hardcoding."""
    from app.agents.onboarding_workflow import default_onboarding_form, get_workflow_state

    form = default_onboarding_form(s, ctx, app)
    wf = get_workflow_state(app)
    saved = dict(wf.get("onboarding_details") or {})
    snap = dict(app.profile_snapshot or {})
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    pa = get_active_policy_agreement(s, app.id)
    pa_terms = dict(pa.terms_json or {}) if pa else {}

    designation = (
        _clean(pa_terms.get("designation"))
        or _clean(saved.get("role_designation"))
        or _clean(form.get("role_designation"))
        or (job.title if job else "Selected Candidate")
    )
    emp_type = _clean(pa_terms.get("employment_type")) or _clean(saved.get("employment_type")) or "Full-Time"

    # Build compensation summary strictly from HR-approved policy terms or saved HR details
    comp_parts: list[str] = []
    if pa_terms:
        if emp_type == "Internship" and _clean(pa_terms.get("internship_compensation")):
            comp_parts.append(f"Internship: {pa_terms['internship_compensation']} ({pa_terms.get('internship_months', 0)} months)")
        if _clean(pa_terms.get("stipend")):
            comp_parts.append(f"Training Stipend: {pa_terms['stipend']}")
        if _clean(pa_terms.get("probation_salary")):
            comp_parts.append(f"Probation Salary: {pa_terms['probation_salary']}")
        if _clean(pa_terms.get("post_probation_salary")):
            comp_parts.append(f"Post-Probation Salary: {pa_terms['post_probation_salary']}")
    comp_summary = (
        _clean(saved.get("compensation_summary"))
        or (" | ".join(comp_parts) if comp_parts else "As per HR-approved employment terms")
    )

    candidate_name = _clean(form.get("candidate_name")) or _clean(cand.full_name if cand else "") or "Candidate"
    candidate_email = _clean(form.get("candidate_email")) or _clean(app.reply_to_addr)
    candidate_address = (
        _clean(saved.get("candidate_address"))
        or _clean(snap.get("address"))
        or _clean(snap.get("location"))
        or candidate_email
    )

    return {
        "candidate_name": candidate_name,
        "candidate_email": candidate_email,
        "candidate_address": candidate_address,
        "designation": designation,
        "employment_type": emp_type,
        "joining_date": _clean(joining_date_override) or _clean(wf.get("offer_joining_date")) or _clean(saved.get("joining_date")) or _clean(form.get("joining_date")),
        "work_location": _clean(pa_terms.get("work_location")) or _clean(saved.get("work_location")) or _clean(form.get("work_location")),
        "reporting_manager": _clean(saved.get("reporting_manager")) or _clean(form.get("reporting_manager")),
        "compensation_summary": comp_summary,
        "hr_contact_email": _clean(saved.get("hr_contact_email")) or _clean(form.get("hr_contact_email")),
        "authorized_signatory_name": _clean(saved.get("authorized_signatory_name")) or "Authorized Signatory",
        "authorized_signatory_title": _clean(saved.get("authorized_signatory_title")) or "Director",
        "issue_date": _utcnow().strftime("%d-%m-%Y"),
    }


def generate_offer_letter_pdf(
    *,
    application_id: str,
    offer_id: str,
    details: dict[str, str],
) -> bytes:
    """Render a 3-page VTAB Square / Siroco Offer Letter PDF modeled on the master reference."""
    cand_name = details.get("candidate_name") or "Candidate"
    cand_addr = details.get("candidate_address") or details.get("candidate_email") or ""
    designation = details.get("designation") or "Selected Role"
    emp_type = details.get("employment_type") or "Full-Time"
    joining_date = details.get("joining_date") or ""
    reporting_mgr = details.get("reporting_manager") or "HR / Reporting Manager"
    work_loc = details.get("work_location") or "Remote"
    comp = details.get("compensation_summary") or ""
    hr_email = details.get("hr_contact_email") or "hr@vtabsquare.com"
    sig_name = details.get("authorized_signatory_name") or "Authorized Signatory"
    sig_title = details.get("authorized_signatory_title") or "Director"
    issue_date = details.get("issue_date") or _utcnow().strftime("%d-%m-%Y")

    def _chrome(page_no: int) -> list[str]:
        ops = [
            "0.039 0.141 0.345 rg 0 712 612 80 re f",
            "BT /F1 8.5 Tf 1 1 1 rg 48 770 Td (www.sirocotech.com) Tj ET",
            "BT /F1 8.5 Tf 1 1 1 rg 48 757 Td (sales@sirocotech.com) Tj ET",
            "BT /F1 8.5 Tf 1 1 1 rg 48 744 Td (US: (844) 708-0008) Tj ET",
            "BT /F1 8.5 Tf 1 1 1 rg 48 731 Td (IND: (996) 258-7975) Tj ET",
            "BT /F2 9.5 Tf 1 1 1 rg 460 760 Td (VTAB SQUARE) Tj ET",
            "BT /F1 7.5 Tf 0.96 0.65 0.25 rg 460 747 Td (NOW PART OF SIROCO) Tj ET",
            "0.039 0.141 0.345 rg 0 0 612 38 re f",
            "BT /F2 8.5 Tf 1 1 1 rg 48 15 Td (SIROCO  |  Technology for Smarter Life  -  VTAB Square Pvt Ltd) Tj ET",
            f"BT /F2 9 Tf 1 1 1 rg 554 15 Td ({page_no}) Tj ET",
        ]
        return ops

    page_streams: list[str] = []

    # ---- PAGE 1: COVER PAGE ----
    p1 = [
        "0.039 0.141 0.345 rg 0 112 612 680 re f",
        "BT /F1 9 Tf 1 1 1 rg 48 756 Td (www.sirocotech.com) Tj ET",
        "BT /F1 9 Tf 1 1 1 rg 48 742 Td (sales@sirocotech.com) Tj ET",
        "BT /F1 9 Tf 1 1 1 rg 48 728 Td (US: (844) 708-0008) Tj ET",
        "BT /F1 9 Tf 1 1 1 rg 48 714 Td (IND: (996) 258-7975) Tj ET",
        "1 1 1 rg 456 716 108 52 re f",
        "0.039 0.141 0.345 rg 460 720 100 44 re f",
        f"BT /F2 9.5 Tf 1 1 1 rg {_center_x('VTAB SQUARE', 9.5, bold=True, box_x=460, box_w=100)} 743 Td (VTAB SQUARE) Tj ET",
        f"BT /F1 7 Tf 0.96 0.65 0.25 rg {_center_x('NOW PART OF SIROCO', 7, box_x=460, box_w=100)} 729 Td (NOW PART OF SIROCO) Tj ET",
        f"BT /F2 13 Tf 1 1 1 rg {_center_x('Prepared for', 13, bold=True)} 470 Td (Prepared for) Tj ET",
        "0.65 0.76 0.95 RG 0.8 w 160 455 m 452 455 l S",
        f"BT /F2 18 Tf 1 1 1 rg {_center_x(cand_name, 18, bold=True)} 424 Td ({_pdf_esc(cand_name)}) Tj ET",
        f"BT /F1 12 Tf 0.85 0.91 1 rg {_center_x(designation + ' (' + emp_type + ')', 12)} 400 Td ({_pdf_esc(designation + ' (' + emp_type + ')')}) Tj ET",
        f"BT /F1 10 Tf 0.80 0.87 0.98 rg {_center_x('Application ID: ' + application_id + '  |  Offer ID: ' + offer_id, 10)} 380 Td ({_pdf_esc('Application ID: ' + application_id + '  |  Offer ID: ' + offer_id)}) Tj ET",
        f"BT /F2 13 Tf 1 1 1 rg {_center_x('Offer Letter', 13, bold=True)} 340 Td (Offer Letter) Tj ET",
        "1 1 1 rg 0 0 612 112 re f",
        "BT /F2 10.5 Tf 0.039 0.141 0.345 rg 48 82 Td (Statement of Confidentiality) Tj ET",
    ]
    conf_lines = _wrap_text(
        "This offer letter has been distributed on a confidential basis for your information only. By "
        "accepting it, you agree not to disseminate it to any other person or entity and to use it "
        "solely for your onboarding relationship with VTAB Square Pvt Ltd (Now Part of Siroco).",
        92,
    )
    y = 66
    for ln in conf_lines:
        p1.append(f"BT /F1 8.5 Tf 0.25 0.29 0.35 rg 48 {y} Td ({_pdf_esc(ln)}) Tj ET")
        y -= 12
    page_streams.append("\n".join(p1))

    # ---- PAGE 2: EMPLOYMENT OFFER & JOINING CONFIRMATION ----
    p2 = _chrome(2)
    p2.append("BT /F2 14 Tf 0.039 0.141 0.345 rg 48 680 Td (Employment Offer & Joining Confirmation) Tj ET")
    p2.append(f"BT /F2 10 Tf 0.12 0.15 0.22 rg 48 648 Td ({_pdf_esc('Date: ' + issue_date)}) Tj ET")
    p2.append(f"BT /F1 9 Tf 0.40 0.45 0.52 rg 420 648 Td ({_pdf_esc('Offer Ref: ' + offer_id)}) Tj ET")

    p2.append("BT /F1 10 Tf 0.12 0.15 0.22 rg 48 616 Td (To) Tj ET")
    p2.append(f"BT /F2 10.5 Tf 0.12 0.15 0.22 rg 48 601 Td ({_pdf_esc(cand_name)}) Tj ET")
    y = 586
    for addr_ln in _wrap_text(cand_addr, 72)[:3]:
        p2.append(f"BT /F1 10 Tf 0.20 0.24 0.30 rg 48 {y} Td ({_pdf_esc(addr_ln)}) Tj ET")
        y -= 14

    y -= 10
    p2.append(
        f"BT /F2 10.5 Tf 0.039 0.141 0.345 rg 48 {y} Td ({_pdf_esc('Subject: Offer of Employment & Confirmation of Joining - ' + designation)}) Tj ET"
    )
    y -= 22
    p2.append(f"BT /F2 10 Tf 0.12 0.15 0.22 rg 48 {y} Td ({_pdf_esc('Dear ' + cand_name + ',')}) Tj ET")
    y -= 20

    paragraphs = [
        f"We are pleased to offer you the position of {designation} ({emp_type}) at VTAB Square Pvt Ltd with a scheduled joining date of {joining_date}.",
        f"You will be reporting to {reporting_mgr} and your work location is {work_loc}.",
        f"Approved Compensation Terms: {comp}.",
        "We are pleased to have you as part of our team and look forward to your contributions toward the growth and success of the organization. Upon your acceptance, this letter serves as official proof of your offer and employment with VTAB Square Pvt Ltd effective from your joining date.",
        f"Should you require any additional information or documentation, please feel free to contact the HR department at {hr_email}.",
    ]
    for para in paragraphs:
        for ln in _wrap_text(para, 88):
            p2.append(f"BT /F1 10 Tf 0.12 0.15 0.22 rg 48 {y} Td ({_pdf_esc(ln)}) Tj ET")
            y -= 14
        y -= 8

    y -= 6
    p2.append(f"BT /F1 10 Tf 0.12 0.15 0.22 rg 48 {y} Td (Sincerely,) Tj ET")
    y -= 34
    p2.append(f"0.45 0.50 0.58 RG 0.8 w 48 {y + 10} m 230 {y + 10} l S")
    p2.append(f"BT /F2 10 Tf 0.12 0.15 0.22 rg 48 {y - 4} Td ({_pdf_esc(sig_name)}) Tj ET")
    p2.append(f"BT /F1 9.5 Tf 0.25 0.29 0.35 rg 48 {y - 18} Td ({_pdf_esc(sig_title)}) Tj ET")
    p2.append(f"BT /F1 9.5 Tf 0.25 0.29 0.35 rg 48 {y - 32} Td (VTAB Square Pvt Ltd) Tj ET")
    page_streams.append("\n".join(p2))

    # ---- PAGE 3: CONTACT US ----
    p3 = _chrome(3)
    p3.append("BT /F2 14 Tf 0.039 0.141 0.345 rg 48 680 Td (Contact Us) Tj ET")
    blocks = [
        ("USA - Corporate & Regional Offices", [
            "6800 Weiskopf Avenue, Suite 150 McKinney, TX 75070 USA | Phone: (844) 708-0008",
            "Email: sales@sirocollc.com | Regional: Atlanta, Houston, Jacksonville, San Diego, Orland Park",
        ]),
        ("India - Development Innovation & IT Centers", [
            "Kerala: Module 12, Thejaswini Building, Technopark, Kovalam - 695581 | +91 80868 00199 | info@sirocotech.com",
            "Coimbatore: 17/99, 5th Street 2nd Floor, Iyappan Nagar, Kuniamuthur, Coimbatore 641008 | information@vtabsquare.com",
        ]),
        ("MENA - Regional Office", [
            "Amman, Jordan | Phone: +962 65373421 | Email: sales@sirocomena.com",
        ]),
    ]
    y = 640
    for title, lines in blocks:
        p3.append(f"BT /F2 11 Tf 0.039 0.141 0.345 rg 48 {y} Td ({_pdf_esc(title)}) Tj ET")
        y -= 18
        for item in lines:
            for ln in _wrap_text(item, 86):
                p3.append(f"BT /F1 9.5 Tf 0.15 0.19 0.25 rg 58 {y} Td ({_pdf_esc(ln)}) Tj ET")
                y -= 14
        y -= 14
    page_streams.append("\n".join(p3))

    return _build_pdf(page_streams)


def get_active_offer_letter(s: Session, app_id: str) -> CandidateOfferLetter | None:
    return s.scalar(
        select(CandidateOfferLetter)
        .where(
            CandidateOfferLetter.application_id == app_id,
            CandidateOfferLetter.status.in_(("SENT", "ACCEPTED", "REJECTED")),
        )
        .order_by(CandidateOfferLetter.offer_version.desc())
    )


def get_offer_letter_attachment(ctx: AppContext, s: Session, app_id: str) -> list[dict[str, Any]]:
    row = get_active_offer_letter(s, app_id)
    if row is None or not row.storage_key:
        return []
    return [{
        "path": row.storage_key,
        "storage_key": row.storage_key,
        "filename": row.filename or f"Offer_Letter_{app_id}.pdf",
        "mime": "application/pdf",
        "application_id": app_id,
        "offer_id": row.id,
    }]


def resend_offer_letter(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    actor: str = "recruiter",
) -> dict[str, Any]:
    """Re-send the active SENT Offer Letter email to the candidate's registered email."""
    from app.agents.onboarding_workflow import _base_vars

    offer = get_active_offer_letter(s, app.id)
    if offer is None or offer.status != "SENT":
        raise ValueError("No active sent Offer Letter found to resend.")
    details = dict(offer.details_json or {})
    to_addr = (app.reply_to_addr or details.get("candidate_email") or "").strip().lower()
    if not to_addr:
        raise ValueError("Candidate email address is missing.")

    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    accept_tok = sign_offer_decision_token(ctx, app.id, offer.id, OFFER_ACCEPT)
    reject_tok = sign_offer_decision_token(ctx, app.id, offer.id, OFFER_REJECT)
    vars_ = _base_vars(s, ctx, app)
    vars_.update({
        "offer_id": offer.id,
        "job_title": details.get("designation") or vars_["job_title"],
        "employment_type": details.get("employment_type") or "Full-Time",
        "joining_date": details.get("joining_date") or "",
        "work_location": details.get("work_location") or "Remote",
        "reporting_manager": details.get("reporting_manager") or "HR / Reporting Manager",
        "compensation_summary": details.get("compensation_summary") or "",
        "hr_contact_email": details.get("hr_contact_email") or vars_["hr_contact_email"],
        "expires_at": offer.expires_at.strftime("%Y-%m-%d %H:%M UTC") if offer.expires_at else "",
        "offer_accept_url": f"{base}/candidate/offer/respond?token={accept_tok}",
        "offer_reject_url": f"{base}/candidate/offer/respond?token={reject_tok}",
    })
    outbox_row = enqueue_email(
        s,
        ctx,
        template_key="candidate_offer_letter",
        to_addr=to_addr,
        variables=vars_,
        attachments=[{
            "path": offer.storage_key,
            "storage_key": offer.storage_key,
            "filename": offer.filename or f"Offer_Letter_{app.id}.pdf",
            "mime": "application/pdf",
            "application_id": app.id,
            "offer_id": offer.id,
        }],
        idempotency_key=f"cand-offer-resend:{app.id}:{offer.id}:{int(time.time() // 60)}",
        category="CANDIDATE_ONBOARDING",
        application=app,
    )
    audit(s, "offer_letter", "OFFER_LETTER_RESENT", application_id=app.id, detail={"offer_id": offer.id, "actor": actor})
    return {"offer_id": offer.id, "outbox_id": outbox_row.id if outbox_row else None}


def _validate_joining_date(joining_date: str) -> str:
    jd = _clean(joining_date)
    if not jd or not _JOINING_DATE_RE.fullmatch(jd):
        raise ValueError("Please select a valid Joining Date (YYYY-MM-DD).")
    return jd


def prepare_offer_letter(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    actor: str = "recruiter",
) -> dict[str, Any]:
    """Enter Offer Letter Preparation stage immediately after document verification approval."""
    from app.agents.onboarding_workflow import (
        _append_history,
        _ensure_not_declined,
        _save_workflow_state,
        get_workflow_state,
        policy_gate_open,
    )

    wf = get_workflow_state(app)
    if not wf.get("documents_verified"):
        raise ValueError("Documents must be approved before preparing the Offer Letter.")
    _ensure_not_declined(wf)
    if wf.get("onboarded_at"):
        return {"status": wf.get("status", "Onboarded"), "already_onboarded": True}
    if not policy_gate_open(ctx, wf):
        if wf.get("status") != "Awaiting Policy Acceptance":
            wf["status"] = "Awaiting Policy Acceptance"
            _append_history(
                wf,
                "Awaiting Policy Acceptance",
                actor,
                "Documents verified - offer letter preparation will unlock once candidate accepts the company policy",
            )
            _save_workflow_state(s, app, wf)
        return {"status": "Awaiting Policy Acceptance", "awaiting_policy": True}

    if wf.get("offer_status") in ("PREPARATION", "PREVIEW", "SENT", "ACCEPTED", "REJECTED"):
        return {"status": wf.get("status", STATUS_OFFER_PREP), "offer_status": wf.get("offer_status")}

    wf["status"] = STATUS_OFFER_PREP
    wf["offer_status"] = "PREPARATION"
    _append_history(
        wf,
        STATUS_OFFER_PREP,
        actor,
        "Documents approved - Offer Letter Preparation opened (select Joining Date, preview, and send)",
    )
    _save_workflow_state(s, app, wf)
    record_event(s, "OFFER_LETTER_PREPARATION", application_id=app.id, actor=actor, payload={})
    audit(s, "offer_letter", "OFFER_LETTER_PREPARATION", application_id=app.id, detail={"actor": actor})
    return {"status": STATUS_OFFER_PREP, "offer_status": "PREPARATION"}


def preview_offer_letter(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    joining_date: str,
    actor: str = "recruiter",
) -> dict[str, Any]:
    """Generate and store a personalized Offer Letter PDF preview with the recruiter's selected Joining Date."""
    from app.agents.onboarding_workflow import (
        _ensure_not_declined,
        _save_workflow_state,
        get_workflow_state,
        policy_gate_open,
    )

    wf = get_workflow_state(app)
    if not wf.get("documents_verified"):
        raise ValueError("Offer letter cannot be previewed until candidate documents are approved.")
    _ensure_not_declined(wf)
    if not policy_gate_open(ctx, wf):
        raise ValueError("Candidate must accept the company policy before previewing the Offer Letter.")
    if wf.get("offer_status") in ("SENT", "ACCEPTED"):
        existing = get_active_offer_letter(s, app.id)
        return {
            "status": wf.get("status", STATUS_OFFER_SENT),
            "joining_date": (existing.details_json or {}).get("joining_date", "") if existing else _clean(wf.get("offer_joining_date")),
            "storage_key": existing.storage_key if existing else _clean(wf.get("offer_preview_storage_key")),
            "filename": existing.filename if existing else _clean(wf.get("offer_preview_filename")),
            "already_sent": True,
        }

    jd = _validate_joining_date(joining_date)
    details = resolve_offer_details(s, ctx, app, joining_date_override=jd)
    safe_cand = _SAFE_NAME_RE.sub("_", details["candidate_name"]).strip("_") or "Candidate"
    preview_fname = f"{safe_cand}_Offer_Letter_Preview.pdf"
    preview_key = f"offer_letters/{app.id}/preview/{preview_fname}"
    pdf_bytes = generate_offer_letter_pdf(application_id=app.id, offer_id="PREVIEW", details=details)
    ctx.storage.put(preview_key, pdf_bytes, "application/pdf")

    onb_details = dict(wf.get("onboarding_details") or {})
    onb_details["joining_date"] = jd
    wf["onboarding_details"] = onb_details
    wf["offer_joining_date"] = jd
    wf["offer_previewed"] = True
    wf["offer_preview_joining_date"] = jd
    wf["offer_preview_storage_key"] = preview_key
    wf["offer_preview_filename"] = preview_fname
    wf["offer_status"] = "PREVIEW"
    wf["status"] = STATUS_OFFER_PREP
    _save_workflow_state(s, app, wf)
    record_event(
        s,
        "OFFER_LETTER_PREVIEWED",
        application_id=app.id,
        actor=actor,
        payload={"joining_date": jd, "storage_key": preview_key},
    )
    return {
        "status": STATUS_OFFER_PREP,
        "offer_status": "PREVIEW",
        "joining_date": jd,
        "storage_key": preview_key,
        "filename": preview_fname,
    }


def issue_offer_letter(
    s: Session,
    ctx: AppContext,
    app: Application,
    *,
    joining_date: str = "",
    require_preview: bool = True,
    actor: str = "recruiter",
) -> dict[str, Any]:
    """Generate and email a personalized Offer Letter PDF after document approval, Joining Date selection, and preview."""
    from app.agents.onboarding_workflow import (
        _append_history,
        _base_vars,
        _ensure_not_declined,
        _save_workflow_state,
        get_workflow_state,
        policy_gate_open,
    )

    wf = get_workflow_state(app)
    if not wf.get("documents_verified"):
        raise ValueError("Offer letter cannot be issued until candidate documents are approved.")
    _ensure_not_declined(wf)
    if wf.get("offer_rejected_at"):
        raise ValueError("Candidate has already rejected the offer.")
    if wf.get("onboarded_at"):
        return {"status": wf.get("status", "Onboarded"), "already_onboarded": True, "offer_id": wf.get("offer_id")}

    # Duplicate prevention: never re-send if an active offer already exists
    existing = s.scalar(
        select(CandidateOfferLetter)
        .where(
            CandidateOfferLetter.application_id == app.id,
            CandidateOfferLetter.status.in_(("SENT", "ACCEPTED")),
        )
        .order_by(CandidateOfferLetter.offer_version.desc())
    )
    if existing is not None:
        return {
            "status": wf.get("status", STATUS_OFFER_SENT),
            "offer_id": existing.id,
            "outbox_id": existing.outbox_id,
            "duplicate": True,
        }

    # Respect policy acceptance gate if required
    if not policy_gate_open(ctx, wf):
        if wf.get("status") != "Awaiting Policy Acceptance":
            wf["status"] = "Awaiting Policy Acceptance"
            _append_history(
                wf,
                "Awaiting Policy Acceptance",
                actor,
                "Documents verified - offer letter will be sent automatically once candidate accepts the company policy",
            )
            _save_workflow_state(s, app, wf)
        return {"status": "Awaiting Policy Acceptance", "awaiting_policy": True, "outbox_id": None}

    selected_jd = _validate_joining_date(joining_date or _clean(wf.get("offer_joining_date")))
    if require_preview:
        if not wf.get("offer_previewed") or _clean(wf.get("offer_preview_joining_date")) != selected_jd:
            raise ValueError("Please preview the Offer Letter for the selected Joining Date before sending.")

    onb_details = dict(wf.get("onboarding_details") or {})
    onb_details["joining_date"] = selected_jd
    wf["onboarding_details"] = onb_details
    wf["offer_joining_date"] = selected_jd

    prev = list(
        s.scalars(select(CandidateOfferLetter).where(CandidateOfferLetter.application_id == app.id)).all()
    )
    next_version = max((r.offer_version for r in prev), default=0) + 1
    offer_id = new_id("OFR")
    details = resolve_offer_details(s, ctx, app, joining_date_override=selected_jd)
    pdf_bytes = generate_offer_letter_pdf(application_id=app.id, offer_id=offer_id, details=details)

    safe_cand = _SAFE_NAME_RE.sub("_", details["candidate_name"]).strip("_") or "Candidate"
    filename = f"{safe_cand}_Offer_Letter_v{next_version}.pdf"
    storage_key = f"offer_letters/{app.id}/v{next_version}/{filename}"
    ctx.storage.put(storage_key, pdf_bytes, "application/pdf")
    digest = hashlib.sha256(pdf_bytes).hexdigest()

    now = _utcnow()
    expires_at = now + timedelta(hours=max(1, int(ctx.settings.offer_expiry_hours)))
    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    accept_tok = sign_offer_decision_token(ctx, app.id, offer_id, OFFER_ACCEPT)
    reject_tok = sign_offer_decision_token(ctx, app.id, offer_id, OFFER_REJECT)
    accept_url = f"{base}/candidate/offer/respond?token={accept_tok}"
    reject_url = f"{base}/candidate/offer/respond?token={reject_tok}"

    vars_ = _base_vars(s, ctx, app)
    vars_.update({
        "offer_id": offer_id,
        "job_title": details["designation"],
        "employment_type": details["employment_type"],
        "joining_date": details["joining_date"],
        "work_location": details["work_location"],
        "reporting_manager": details["reporting_manager"],
        "compensation_summary": details["compensation_summary"],
        "hr_contact_email": details["hr_contact_email"],
        "expires_at": expires_at.strftime("%Y-%m-%d %H:%M UTC"),
        "offer_accept_url": accept_url,
        "offer_reject_url": reject_url,
    })

    to_addr = (app.reply_to_addr or details["candidate_email"]).strip().lower()
    outbox_row: EmailOutbox | None = None
    if to_addr:
        outbox_row = enqueue_email(
            s,
            ctx,
            template_key="candidate_offer_letter",
            to_addr=to_addr,
            variables=vars_,
            attachments=[{
                "path": storage_key,
                "storage_key": storage_key,
                "filename": filename,
                "mime": "application/pdf",
                "application_id": app.id,
                "offer_id": offer_id,
            }],
            idempotency_key=f"cand-offer-letter:{app.id}:v{next_version}",
            category="CANDIDATE_ONBOARDING",
            application=app,
        )

    row = CandidateOfferLetter(
        id=offer_id,
        application_id=app.id,
        offer_version=next_version,
        status="SENT",
        details_json=details,
        storage_key=storage_key,
        filename=filename,
        sha256=digest,
        outbox_id=outbox_row.id if outbox_row else None,
        approved_by=actor,
        issued_at=now,
        expires_at=expires_at,
    )
    s.add(row)
    s.flush()

    wf["status"] = STATUS_OFFER_SENT
    wf["offer_id"] = offer_id
    wf["offer_version"] = next_version
    wf["offer_status"] = "SENT"
    wf["offer_sent_at"] = now.strftime("%Y-%m-%d %H:%M UTC")
    wf["offer_outbox_id"] = outbox_row.id if outbox_row else None
    _append_history(
        wf,
        STATUS_OFFER_SENT,
        actor,
        f"Personalized Offer Letter ({offer_id} v{next_version}) generated and sent to candidate",
        outbox_row.id if outbox_row else None,
    )
    _save_workflow_state(s, app, wf)

    record_event(
        s,
        "OFFER_LETTER_SENT",
        application_id=app.id,
        actor=actor,
        payload={"offer_id": offer_id, "offer_version": next_version, "outbox_id": outbox_row.id if outbox_row else None},
    )
    audit(
        s,
        "offer_letter",
        "OFFER_LETTER_SENT",
        application_id=app.id,
        detail={"offer_id": offer_id, "version": next_version, "actor": actor},
    )
    return {
        "status": STATUS_OFFER_SENT,
        "offer_id": offer_id,
        "offer_version": next_version,
        "outbox_id": outbox_row.id if outbox_row else None,
    }


def apply_offer_decision(
    s: Session,
    ctx: AppContext,
    app: Application,
    offer_id: str,
    decision: str,
    *,
    actor: str = "candidate",
    note: str = "",
) -> dict[str, Any]:
    """Record candidate's ACCEPT or REJECT offer decision; trigger onboarding or terminate workflow."""
    from app.agents.onboarding_workflow import (
        _append_history,
        _base_vars,
        _recruiter_recipients,
        _save_workflow_state,
        approve_and_send_onboarding,
        default_onboarding_form,
        get_workflow_state,
    )

    act = (decision or "").strip().upper()
    if act not in (OFFER_ACCEPT, OFFER_REJECT):
        raise ValueError("Invalid offer decision.")

    offer = s.get(CandidateOfferLetter, offer_id)
    if offer is None or offer.application_id != app.id:
        raise ValueError("Offer letter not found for this application.")

    wf = get_workflow_state(app)

    # Safe handling of repeated clicks
    if offer.status == "ACCEPTED":
        return {"status": wf.get("status", "Onboarded"), "offer_status": "ACCEPTED", "duplicate": True, "outbox_ids": []}
    if offer.status == "REJECTED":
        return {"status": wf.get("status", STATUS_OFFER_REJECTED), "offer_status": "REJECTED", "duplicate": True, "outbox_ids": []}
    if offer.status == "SUPERSEDED":
        raise ValueError("This offer letter has been superseded by a newer offer.")

    now = _utcnow()
    if offer.status == "EXPIRED" or (offer.expires_at and offer.expires_at < now):
        offer.status = "EXPIRED"
        s.flush()
        raise ValueError("This offer link has expired. Please contact HR for an updated offer.")

    now_iso = now.strftime("%Y-%m-%d %H:%M UTC")
    outbox_ids: list[str] = []

    if act == OFFER_ACCEPT:
        offer.status = "ACCEPTED"
        offer.decided_at = now
        offer.decision_note = note.strip()
        wf["status"] = STATUS_OFFER_ACCEPTED
        wf["offer_status"] = "ACCEPTED"
        wf["offer_accepted_at"] = now_iso
        _append_history(wf, STATUS_OFFER_ACCEPTED, actor, f"Candidate accepted Offer Letter {offer.id}")
        _save_workflow_state(s, app, wf)
        record_event(
            s,
            "OFFER_ACCEPTED",
            application_id=app.id,
            actor=actor,
            payload={"offer_id": offer.id},
            idempotency_key=f"offer-accept:{app.id}:{offer.id}",
        )
        audit(s, "offer_letter", "OFFER_ACCEPTED", application_id=app.id, detail={"offer_id": offer.id})

        # Internships: add them to OfficeAgent360's intern section (queued in this same transaction, so an
        # accepted offer always gets its sync task; the task itself retries if OfficeAgent360 is down).
        from app.integrations.officehub import queue_intern_sync
        queue_intern_sync(ctx, s, app, offer)

        # Automatically trigger official onboarding confirmation email & Onboarded status
        form = default_onboarding_form(s, ctx, app)
        saved_details = dict(offer.details_json or {})
        if saved_details.get("designation"):
            form["role_designation"] = saved_details["designation"]
        if saved_details.get("joining_date"):
            form["joining_date"] = saved_details["joining_date"]
        if saved_details.get("work_location"):
            form["work_location"] = saved_details["work_location"]
        if saved_details.get("reporting_manager"):
            form["reporting_manager"] = saved_details["reporting_manager"]
        if saved_details.get("hr_contact_email"):
            form["hr_contact_email"] = saved_details["hr_contact_email"]

        onb_res = approve_and_send_onboarding(s, ctx, app.id, form, actor=actor)
        if onb_res.get("outbox_id"):
            outbox_ids.append(onb_res["outbox_id"])
        return {
            "status": onb_res.get("status", "Onboarded"),
            "offer_status": "ACCEPTED",
            "offer_id": offer.id,
            "onboarded": True,
            "outbox_ids": outbox_ids,
        }

    # REJECT OFFER -> terminate onboarding workflow immediately & notify recruiter
    offer.status = "REJECTED"
    offer.decided_at = now
    offer.decision_note = note.strip()
    wf["status"] = STATUS_OFFER_REJECTED
    wf["offer_status"] = "REJECTED"
    wf["offer_rejected_at"] = now_iso
    wf["rejected_at"] = now_iso
    wf["rejected_by"] = actor

    # Cancel any queued onboarding emails so nothing further goes out
    for row in s.scalars(
        select(EmailOutbox).where(
            EmailOutbox.application_id == app.id,
            EmailOutbox.status.in_(("QUEUED", "RETRYING")),
            EmailOutbox.template_key.in_((
                "candidate_officially_onboarded",
                "candidate_onboarding_status",
                "candidate_doc_correction",
                "p4_onboarding_invitation",
                "p4_onboarding_reminder",
            )),
        )
    ).all():
        row.status = "CANCELLED"
        row.last_error = f"Cancelled: candidate rejected offer {offer.id}"

    base = (ctx.settings.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    vars_ = _base_vars(s, ctx, app)
    vars_.update({
        "offer_id": offer.id,
        "offer_status": "Offer Rejected",
        "notice_title": "Rejected",
        "notice_body": f"Candidate {vars_['candidate_name']} has REJECTED Offer Letter {offer.id}. Onboarding has been terminated immediately.",
        "updated_at": now_iso,
        "dashboard_url": f"{base}/dashboard/{app.id}",
    })
    for rcpt in _recruiter_recipients(s, ctx, app):
        rec_row = enqueue_email(
            s,
            ctx,
            template_key="recruiter_offer_notice",
            to_addr=rcpt,
            variables=vars_,
            idempotency_key=f"rec-offer-rej:{app.id}:{offer.id}:{rcpt}",
            category="ADMIN_NOTIFICATION",
            application=app,
        )
        if rec_row:
            outbox_ids.append(rec_row.id)

    _append_history(
        wf,
        STATUS_OFFER_REJECTED,
        actor,
        f"Candidate rejected Offer Letter {offer.id}; onboarding workflow terminated",
        outbox_ids[0] if outbox_ids else None,
    )
    _save_workflow_state(s, app, wf)
    record_event(
        s,
        "OFFER_REJECTED",
        application_id=app.id,
        actor=actor,
        payload={"offer_id": offer.id, "outbox_ids": outbox_ids},
        idempotency_key=f"offer-reject:{app.id}:{offer.id}",
    )
    audit(s, "offer_letter", "OFFER_REJECTED", application_id=app.id, detail={"offer_id": offer.id})
    return {
        "status": STATUS_OFFER_REJECTED,
        "offer_status": "REJECTED",
        "offer_id": offer.id,
        "onboarded": False,
        "outbox_ids": outbox_ids,
    }
