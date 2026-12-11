"""Dynamic, versioned candidate-specific VTAB Square Policy Agreement PDF generator."""
from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import Application, Candidate, CandidatePolicyAgreement, JobOpening, new_id
from app.services.workflow import audit, record_event

MASTER_TEMPLATE_VERSION = "vtab-policy-master-v1"

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _clean_str(val: Any) -> str:
    return str(val or "").strip()


def _parse_int(val: Any, label: str, *, min_val: int = 0) -> int:
    s = _clean_str(val)
    if not s or not re.fullmatch(r"\d+", s):
        raise ValueError(f"{label} must be a whole number")
    n = int(s)
    if n < min_val:
        raise ValueError(f"{label} must be at least {min_val}")
    return n


def validate_policy_terms(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate HR-configured policy terms. Never invents missing salaries, durations, or penalties."""
    emp_type = _clean_str(raw.get("employment_type"))
    if emp_type not in ("Internship", "FTE"):
        raise ValueError("Employment Type must be 'Internship' or 'FTE'")

    missing: list[str] = []
    designation = _clean_str(raw.get("designation"))
    if not designation:
        missing.append("Designation")
    stipend = _clean_str(raw.get("stipend"))
    if not stipend:
        missing.append("Training Stipend")
    prob_sal = _clean_str(raw.get("probation_salary"))
    if not prob_sal:
        missing.append("Probation Salary")
    post_sal = _clean_str(raw.get("post_probation_salary"))
    if not post_sal:
        missing.append("Post-Probation Salary")
    w_start = _clean_str(raw.get("work_start_time"))
    w_end = _clean_str(raw.get("work_end_time"))
    if not w_start or not w_end:
        missing.append("Working Hours (Start & End Time)")
    w_loc = _clean_str(raw.get("work_location"))
    if not w_loc:
        missing.append("Work Location")
    leave_pol = _clean_str(raw.get("leave_policy"))
    if not leave_pol:
        missing.append("Work and Leave Policy")
    payout_day = _clean_str(raw.get("salary_payout_day"))
    if not payout_day:
        missing.append("Salary Payout Day")

    internship_comp = _clean_str(raw.get("internship_compensation"))
    if emp_type == "Internship" and not internship_comp:
        missing.append("Internship Compensation (e.g. Unpaid / Paid)")

    if missing:
        raise ValueError("Missing required HR policy configuration: " + ", ".join(missing))

    terms: dict[str, Any] = {
        "employment_type": emp_type,
        "designation": designation,
        "internship_months": _parse_int(raw.get("internship_months"), "Internship Period (months)", min_val=1)
        if emp_type == "Internship" else 0,
        "internship_compensation": internship_comp if emp_type == "Internship" else "Not Applicable",
        "training_months": _parse_int(raw.get("training_months"), "Training Period (months)", min_val=0),
        "stipend": stipend,
        "probation_months": _parse_int(raw.get("probation_months"), "Probation Period (months)", min_val=1),
        "probation_salary": prob_sal,
        "post_probation_months": _parse_int(raw.get("post_probation_months"), "Post-Probation Period (months)", min_val=1),
        "post_probation_salary": post_sal,
        "work_start_time": w_start,
        "work_end_time": w_end,
        "work_location": w_loc,
        "leave_policy": leave_pol,
        "salary_payout_day": payout_day,
        "resignation_threshold_months": _parse_int(
            raw.get("resignation_threshold_months"), "Early Resignation Threshold (months)", min_val=1
        ),
        "early_resignation_penalty_months": _parse_int(
            raw.get("early_resignation_penalty_months"), "Early Resignation Penalty (months)", min_val=0
        ),
        "notice_period_days": _parse_int(raw.get("notice_period_days"), "Notice Period (days)", min_val=1),
        "notice_failure_penalty_months": _parse_int(
            raw.get("notice_failure_penalty_months"), "Notice Failure Penalty (months)", min_val=0
        ),
    }
    return terms


def _wrap_text(text: str, max_chars: int = 86) -> list[str]:
    words = text.split()
    lines: list[str] = []
    cur: list[str] = []
    cur_len = 0
    for w in words:
        add = len(w) + (1 if cur else 0)
        if cur_len + add > max_chars and cur:
            lines.append(" ".join(cur))
            cur = [w]
            cur_len = len(w)
        else:
            cur.append(w)
            cur_len += add
    if cur:
        lines.append(" ".join(cur))
    return lines or [""]


def _pdf_esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def generate_policy_agreement_pdf(
    *,
    candidate_name: str,
    application_id: str,
    policy_version: int,
    terms: dict[str, Any],
    approved_by: str = "",
) -> bytes:
    """Render the 4-page VTAB Square Pvt Ltd (Now Part of Siroco) dynamic Policy Agreement PDF."""
    emp_type = terms["employment_type"]
    designation = terms["designation"]
    header_contact = [
        "www.sirocotech.com",
        "sales@sirocollc.com",
        "US: (844) 708-0008",
        "IND: (996) 258-7975",
    ]

    # Build content streams per page (Page 1..4)
    page_streams: list[str] = []

    # ---- PAGE 1: COVER ----
    p1 = [
        "0.039 0.141 0.345 rg 0 110 612 682 re f",  # Navy upper cover
        "1 1 1 rg 0 0 612 110 re f",  # White confidentiality footer
    ]
    y = 755
    for line in header_contact:
        p1.append(f"BT /F1 9.5 Tf 1 1 1 rg 48 {y} Td ({_pdf_esc(line)}) Tj ET")
        y -= 13
    # Right brand block
    p1.append("1 1 1 rg 465 715 98 54 re f")
    p1.append("0.039 0.141 0.345 rg 469 721 90 42 re f")
    p1.append("BT /F2 10 Tf 1 1 1 rg 476 742 Td (VTAB SQUARE) Tj ET")
    p1.append("BT /F1 7.5 Tf 0.98 0.75 0.14 rg 476 729 Td (NOW PART OF SIROCO) Tj ET")
    # Center cover text
    p1.append("BT /F2 13 Tf 1 1 1 rg 255 470 Td (Prepared for) Tj ET")
    p1.append("0.4 0.5 0.7 rg 160 454 292 1 re f")
    p1.append(f"BT /F2 17 Tf 1 1 1 rg 48 424 Td ({_pdf_esc(candidate_name)}) Tj ET")
    p1.append(
        f"BT /F1 12 Tf 0.88 0.92 1 rg 48 402 Td ({_pdf_esc(designation + ' (' + emp_type + ')')}) Tj ET"
    )
    p1.append(
        f"BT /F1 10.5 Tf 0.85 0.90 1 rg 48 382 Td ({_pdf_esc('Application ID: ' + application_id + '  |  Policy Version: v' + str(policy_version))}) Tj ET"
    )
    p1.append("BT /F2 13 Tf 1 1 1 rg 48 345 Td (Policy Agreement Document) Tj ET")
    # Confidentiality footer
    p1.append("BT /F2 10 Tf 0.039 0.141 0.345 rg 48 82 Td (Statement of Confidentiality) Tj ET")
    conf_text = (
        "This agreement has been distributed on a confidential basis for your information only. By accepting it, "
        "you agree not to disseminate it to any other person or entity and to use it solely for your onboarding "
        "relationship with VTAB Square Pvt Ltd (Now Part of Siroco)."
    )
    cy = 66
    for ln in _wrap_text(conf_text, 92):
        p1.append(f"BT /F1 8.5 Tf 0.25 0.30 0.38 rg 48 {cy} Td ({_pdf_esc(ln)}) Tj ET")
        cy -= 11
    page_streams.append("\n".join(p1))

    # Helper for standard inner page header/footer (Pages 2-4)
    def _chrome(page_no: int) -> list[str]:
        parts = [
            "0.039 0.141 0.345 rg 0 716 612 76 re f",
            "0.039 0.141 0.345 rg 0 0 612 36 re f",
            "BT /F2 9 Tf 1 1 1 rg 48 14 Td (SIROCO  |  Technology for Smarter Life  -  VTAB Square Pvt Ltd) Tj ET",
            f"BT /F2 9.5 Tf 1 1 1 rg 556 14 Td ({page_no}) Tj ET",
        ]
        hy = 772
        for line in header_contact:
            parts.append(f"BT /F1 8.5 Tf 1 1 1 rg 48 {hy} Td ({_pdf_esc(line)}) Tj ET")
            hy -= 11
        parts.append("BT /F2 9.5 Tf 1 1 1 rg 472 766 Td (VTAB SQUARE) Tj ET")
        parts.append("BT /F1 7.5 Tf 0.98 0.75 0.14 rg 472 753 Td (NOW PART OF SIROCO) Tj ET")
        return parts

    # ---- PAGE 2: DYNAMIC TERMS & RESIGNATION POLICY ----
    p2 = _chrome(2)
    title_p2 = f"{emp_type} and Salary Structure - Policy Agreement"
    p2.append(f"BT /F2 14 Tf 0.039 0.141 0.345 rg 48 686 Td ({_pdf_esc(title_p2)}) Tj ET")
    p2.append(
        f"BT /F1 9 Tf 0.35 0.42 0.52 rg 48 670 Td ({_pdf_esc('Application ID: ' + application_id + '  |  Designation: ' + designation + '  |  Version: v' + str(policy_version))}) Tj ET"
    )
    p2.append(f"BT /F2 11 Tf 0.1 0.12 0.18 rg 48 644 Td ({_pdf_esc('Dear ' + candidate_name + ',')}) Tj ET")

    clauses: list[tuple[str, str]] = []
    if emp_type == "Internship":
        clauses.append((
            "Internship Period:",
            f"Upon acceptance of the offer, the initial ({terms['internship_months']}) months shall constitute an {terms['internship_compensation'].lower()} internship.",
        ))
    clauses.extend([
        ("Training Period:", f"You will enter a ({terms['training_months']})-month training phase with a stipend of {terms['stipend']}."),
        ("Probation Period:", f"After training, you will proceed to a ({terms['probation_months']})-month probation period with a salary of {terms['probation_salary']}."),
        ("Post-Probation Period:", f"Upon successfully completing probation, your salary will increase to {terms['post_probation_salary']} for the following {terms['post_probation_months']} months."),
        ("Performance-Based Hike:", "After completing one year with the organization, a salary hike will be decided based on your performance."),
        ("Working Hours and Location:", f"Initially, your working hours will be from {terms['work_start_time']} to {terms['work_end_time']} ({terms['work_location']}); any changes will be communicated in advance."),
        ("Work and Leave Policy:", terms["leave_policy"]),
        ("Salary:", f"Salary will be credited to your preferred bank account on the {terms['salary_payout_day']}."),
    ])

    y = 618
    for idx, (heading, body) in enumerate(clauses, 1):
        wrapped = _wrap_text(f"{idx}. {heading} {body}", 88)
        for j, ln in enumerate(wrapped):
            font = "/F2" if j == 0 else "/F1"
            p2.append(f"BT {font} 9.5 Tf 0.12 0.15 0.22 rg 48 {y} Td ({_pdf_esc(ln)}) Tj ET")
            y -= 13
        y -= 4

    y -= 6
    p2.append(f"BT /F2 12 Tf 0.039 0.141 0.345 rg 48 {y} Td ({_pdf_esc(emp_type + ' Resignation Policy')}) Tj ET")
    y -= 18
    p2.append(
        f"BT /F2 9.5 Tf 0.12 0.15 0.22 rg 48 {y} Td ({_pdf_esc('Early Resignation (before ' + str(terms['resignation_threshold_months']) + ' months):')}) Tj ET"
    )
    y -= 15
    p2.append(
        f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 60 {y} Td ({_pdf_esc('- Must pay a penalty of ' + str(terms['early_resignation_penalty_months']) + ' months last drawn salary.')}) Tj ET"
    )
    y -= 13
    p2.append(
        f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 60 {y} Td ({_pdf_esc('- Must serve a ' + str(terms['notice_period_days']) + '-day notice period.')}) Tj ET"
    )
    page_streams.append("\n".join(p2))

    # ---- PAGE 3: RESIGNATION CONTD. & SIGNATORY ----
    p3 = _chrome(3)
    p3.append(f"BT /F2 14 Tf 0.039 0.141 0.345 rg 48 682 Td ({_pdf_esc(emp_type + ' Resignation Policy (contd.)')}) Tj ET")
    y = 646
    p3.append("BT /F2 10 Tf 0.12 0.15 0.22 rg 48 646 Td (Failure to Serve Notice Period:) Tj ET")
    y -= 16
    p3.append(
        f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 60 {y} Td ({_pdf_esc('- Failure to serve the full ' + str(terms['notice_period_days']) + '-day notice requires a penalty of ' + str(terms['notice_failure_penalty_months']) + ' months last drawn salary.')}) Tj ET"
    )
    y -= 14
    p3.append(f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 60 {y} Td (- Immediate relieving will be granted after payment.) Tj ET")
    y -= 26
    p3.append(f"BT /F2 10 Tf 0.12 0.15 0.22 rg 48 {y} Td (Example Cases:) Tj ET")
    y -= 16
    examples = [
        f"- Resigns after {terms['resignation_threshold_months']}+ months: Eligible, no penalty, standard resignation process.",
        f"- Resigns before {terms['resignation_threshold_months']} months, serves {terms['notice_period_days']}-day notice: {terms['early_resignation_penalty_months']} months salary penalty + {terms['notice_period_days']} days notice.",
        f"- Resigns before {terms['resignation_threshold_months']} months, refuses notice: {terms['notice_failure_penalty_months']} months salary penalty, immediate relief.",
    ]
    for ex in examples:
        for ln in _wrap_text(ex, 84):
            p3.append(f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 56 {y} Td ({_pdf_esc(ln)}) Tj ET")
            y -= 13
        y -= 3
    y -= 12
    p3.append(f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 48 {y} Td (Mandatory Verification Documents:) Tj ET")
    y -= 15
    for doc_line in ("- Aadhaar Card", "- 10th / 12th Marksheet", "- Degree / Graduation Certificate"):
        p3.append(f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 60 {y} Td ({_pdf_esc(doc_line)}) Tj ET")
        y -= 13
    y -= 22
    p3.append(f"BT /F1 9.5 Tf 0.12 0.15 0.22 rg 48 {y} Td (Regards,) Tj ET")
    y -= 14
    p3.append(f"BT /F2 10 Tf 0.039 0.141 0.345 rg 48 {y} Td (HR - Director) Tj ET")
    y -= 14
    p3.append(f"BT /F2 10 Tf 0.12 0.15 0.22 rg 48 {y} Td (VTAB Square Pvt Ltd (Now Part of Siroco)) Tj ET")
    if approved_by:
        y -= 14
        p3.append(f"BT /F1 8.5 Tf 0.4 0.45 0.55 rg 48 {y} Td ({_pdf_esc('Approved by: ' + approved_by)}) Tj ET")
    page_streams.append("\n".join(p3))

    # ---- PAGE 4: CONTACT US ----
    p4 = _chrome(4)
    p4.append("BT /F2 14 Tf 0.039 0.141 0.345 rg 48 682 Td (Contact Us) Tj ET")
    blocks = [
        ("USA - Corporate & Regional Offices", [
            "6800 Weiskopf Avenue, Suite 150 McKinney, TX 75070 USA  |  Phone: (844) 708-0008",
            "Email: sales@sirocollc.com  |  Regional: Atlanta, Houston, Jacksonville, San Diego, Orland Park",
        ]),
        ("India - Development Innovation & IT Centers", [
            "Kerala: Module 12, Thejaswini Building, Technopark, Kovalam - 695581  |  +91 80868 00199  |  info@sirocotech.com",
            "Coimbatore: 17/99, 5th Street 2nd Floor, Iyappan Nagar, Kuniamuthur, Coimbatore 641008  |  information@vtabsquare.com",
        ]),
        ("MENA - Regional Office", [
            "Amman, Jordan  |  Phone: +962 65373421  |  Email: sales@sirocomena.com",
        ]),
    ]
    y = 640
    for title, items in blocks:
        p4.append(f"BT /F2 10.5 Tf 0.039 0.141 0.345 rg 48 {y} Td ({_pdf_esc(title)}) Tj ET")
        y -= 16
        for it in items:
            for ln in _wrap_text(it, 86):
                p4.append(f"BT /F1 9 Tf 0.12 0.15 0.22 rg 56 {y} Td ({_pdf_esc(ln)}) Tj ET")
                y -= 13
        y -= 14
    page_streams.append("\n".join(p4))
    return _build_pdf(page_streams)


def _build_pdf(page_streams: list[str]) -> bytes:
    """Assemble multi-page PDF 1.4 bytes from a list of content stream strings."""
    n_pages = len(page_streams)
    kids = " ".join(f"{5 + i * 2} 0 R" for i in range(n_pages))
    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>\nendobj\n".encode(),
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n",
    ]
    for i, stream_str in enumerate(page_streams):
        p_id = 5 + i * 2
        c_id = p_id + 1
        stream_bytes = stream_str.encode("latin-1", errors="replace")
        objects.append(
            f"{p_id} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Contents {c_id} 0 R /Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> >>\nendobj\n".encode()
        )
        objects.append(
            f"{c_id} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode()
            + stream_bytes
            + b"\nendstream\nendobj\n"
        )

    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(pdf))
        pdf.extend(obj)
    xref_pos = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for off in offsets[1:]:
        pdf.extend(f"{off:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode())
    return bytes(pdf)


def approve_and_generate_policy_agreement(
    ctx: AppContext,
    s: Session,
    app_id: str,
    raw_terms: dict[str, Any],
    *,
    actor: str,
) -> CandidatePolicyAgreement:
    """Validate HR terms (never inventing missing values), freeze a new versioned PDF owned by app_id."""
    app = s.get(Application, app_id)
    if not app:
        raise ValueError("Application not found")
    cand = s.get(Candidate, app.candidate_id)
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    merged = {**raw_terms}
    if not _clean_str(merged.get("designation")) and job and job.title:
        merged["designation"] = job.title
    terms = validate_policy_terms(merged)

    existing = s.scalars(
        select(CandidatePolicyAgreement)
        .where(CandidatePolicyAgreement.application_id == app.id)
        .order_by(CandidatePolicyAgreement.policy_version.desc())
    ).all()
    next_version = (existing[0].policy_version + 1) if existing else 1
    for prev in existing:
        if prev.status == "APPROVED":
            prev.status = "SUPERSEDED"

    cand_name = (cand.full_name if cand else "") or "Candidate"
    safe_cand = _SAFE_NAME_RE.sub("_", cand_name).strip("_") or "Candidate"
    filename = f"Policy_Agreement_{safe_cand}_{app.id}_v{next_version}.pdf"
    pdf_bytes = generate_policy_agreement_pdf(
        candidate_name=cand_name,
        application_id=app.id,
        policy_version=next_version,
        terms=terms,
        approved_by=actor,
    )
    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    storage_key = ctx.storage.put(f"policies/{app.id}/{filename}", pdf_bytes, "application/pdf")

    row = CandidatePolicyAgreement(
        id=new_id("POL"),
        application_id=app.id,
        policy_version=next_version,
        master_template_version=MASTER_TEMPLATE_VERSION,
        employment_type=terms["employment_type"],
        status="APPROVED",
        terms_json=terms,
        storage_key=storage_key,
        filename=filename,
        sha256=sha256,
        approved_by=actor,
        approved_at=_utcnow(),
    )
    s.add(row)
    record_event(
        s,
        "POLICY_AGREEMENT_APPROVED",
        application_id=app.id,
        actor=actor,
        payload={"policy_agreement_id": row.id, "policy_version": next_version, "employment_type": terms["employment_type"]},
    )
    audit(s, "policy_agreement", "POLICY_AGREEMENT_APPROVED", application_id=app.id,
          detail={"policy_agreement_id": row.id, "version": next_version, "actor": actor})
    return row


def get_active_policy_agreement(s: Session, app_id: str) -> CandidatePolicyAgreement | None:
    """Return the latest APPROVED personalized policy agreement strictly belonging to app_id."""
    return s.scalar(
        select(CandidatePolicyAgreement)
        .where(CandidatePolicyAgreement.application_id == app_id, CandidatePolicyAgreement.status == "APPROVED")
        .order_by(CandidatePolicyAgreement.policy_version.desc())
    )


def get_policy_agreement_attachment(ctx: AppContext, s: Session, app_id: str) -> dict[str, Any] | None:
    """Return the email attachment descriptor for app_id's approved personalized policy PDF, if any."""
    ag = get_active_policy_agreement(s, app_id)
    if not ag or ag.application_id != app_id or not ag.storage_key:
        return None
    return {
        "path": ag.storage_key,
        "storage_key": ag.storage_key,
        "filename": ag.filename,
        "mime": "application/pdf",
        "application_id": app_id,
        "policy_agreement_id": ag.id,
        "policy_version": ag.policy_version,
    }
