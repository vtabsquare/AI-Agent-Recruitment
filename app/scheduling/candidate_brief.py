"""Recruiter confirmation brief (Interview Workflow Improvements - Phase 2).

Once an interview is confirmed the recruiter email carries a candidate profile summary and the candidate's
ORIGINAL resume file as an attachment:

* ``build_candidate_brief``      - name, email, role, total experience, education, technical skills, previous
                                   companies / experience and a short profile summary (Gemini when available,
                                   deterministic fallback otherwise - never blocks the confirmation email).
* ``primary_resume_attachment``  - the application's own primary ``CandidateDocument`` as an outbox attachment
                                   descriptor (served from LocalStorage or the private Supabase bucket).
"""
from __future__ import annotations

import re

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import Application, Candidate, CandidateDocument, JobOpening
from app.logging_setup import get_logger

log = get_logger("scheduling.brief")

_MIME = {"pdf": "application/pdf", "doc": "application/msword",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


class CandidateSummary(BaseModel):
    summary: str = Field(default="", max_length=1200)


def _profile(s: Session, app: Application) -> dict:
    snap = app.profile_snapshot if isinstance(app.profile_snapshot, dict) else {}
    # the parsed CandidateProfile is stored under profile_snapshot["profile"] (pipeline.extract_profile)
    prof = dict(snap.get("profile") or {}) if isinstance(snap.get("profile"), dict) else {}
    if not prof and app.candidate_id:
        cand = s.get(Candidate, app.candidate_id)
        prof = dict(cand.profile or {}) if cand and isinstance(cand.profile, dict) else {}
    return prof


def _years(prof: dict) -> str:
    y = prof.get("total_experience_years")
    try:
        y = float(y) if y is not None else None
    except (TypeError, ValueError):
        y = None
    if y is None:
        return "Not stated in resume"
    return f"{int(y) if y.is_integer() else round(y, 1)} year{'s' if y != 1 else ''}"


def _education(prof: dict) -> list[str]:
    out = []
    for e in prof.get("education") or []:
        if isinstance(e, dict):
            bits = [e.get("degree"), e.get("institution"), e.get("year")]
            line = " – ".join(str(b) for b in bits[:2] if b) + (f" ({bits[2]})" if bits[2] else "")
            if line.strip():
                out.append(line.strip())
        elif e:
            out.append(str(e))
    return out


def _clean(x) -> str:
    return re.sub(r"\s+", " ", str(x or "")).strip(" (|-–—,	")


def _split_title_company(title: str, company: str) -> tuple[str, str]:
    """The deterministic parser leaves 'Data Analyst - Acme Retail Analytics' in ``title`` - split it."""
    if title and not company:
        m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", title)
        if m:
            return _clean(m.group(1)), _clean(m.group(2))
    return title, company


def _employment(prof: dict) -> list[str]:
    out = []
    for e in prof.get("employment_history") or []:
        if not isinstance(e, dict):
            continue
        title, company = _split_title_company(_clean(e.get("title")), _clean(e.get("company")))
        period = " – ".join(_clean(x) for x in [e.get("start"), e.get("end")] if _clean(x))
        head = " at ".join(x for x in [title, company] if x)
        if not head:
            continue
        line = head + (f" ({period})" if period else "")
        if e.get("summary"):
            line += f": {str(e['summary']).strip()[:220]}"
        out.append(line)
    return out


def _skills(prof: dict) -> list[str]:
    raw = prof.get("technical_skills") or prof.get("skills") or []
    seen, out = set(), []
    for x in raw:
        k = str(x).strip()
        if k and k.lower() not in seen:
            seen.add(k.lower())
            out.append(k)
    return out


def deterministic_summary(name: str, role: str, prof: dict) -> str:
    skills = _skills(prof)
    jobs = _employment(prof)
    parts = [f"{name} is a candidate for the {role} role"]
    if prof.get("total_experience_years") is not None:
        parts[0] += f" with {_years(prof)} of stated experience"
    cur = _split_title_company(_clean(prof.get("current_role")), "")
    if cur[0]:
        parts.append(f"currently working as {cur[0]}" + (f" at {cur[1]}" if cur[1] else ""))
    elif jobs:
        parts.append(f"most recently {jobs[0].split(':')[0]}")
    text = ", ".join(parts) + "."
    if skills:
        text += f" Key technical skills: {', '.join(skills[:8])}."
    projects = [p.get("name") for p in (prof.get("projects") or []) if isinstance(p, dict) and p.get("name")]
    if projects:
        text += f" Notable projects: {', '.join(projects[:3])}."
    edu = _education(prof)
    if edu:
        text += f" Education: {edu[0]}."
    return text


def _ai_summary(ctx: AppContext, name: str, role: str, prof: dict) -> str | None:
    llm = getattr(ctx, "llm", None)
    if llm is None or not getattr(llm, "active", False):
        return None
    facts = {k: prof.get(k) for k in ("total_experience_years", "current_role", "employment_history",
                                       "technical_skills", "projects", "education", "certifications")}
    try:
        out = llm.generate_structured("candidate_summary_v1", f"ROLE: {role}\nCANDIDATE: {name}\nPROFILE: {facts}",
                                      CandidateSummary)
    except Exception as e:  # geo_blocked / quota / network: fall back, never block the email
        log.warning("AI candidate summary unavailable (%s); using deterministic summary", e)
        return None
    text = (out.summary if out else "").strip()
    return text or None


def build_candidate_brief(ctx: AppContext, s: Session, app: Application) -> dict:
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    prof = _profile(s, app)
    name = (cand.full_name if cand and cand.full_name else prof.get("candidate_name")) or "Candidate"
    role = job.title if job else (app.job_id or "the role")
    summary = _ai_summary(ctx, name, role, prof)
    source = "AI" if summary else "DETERMINISTIC"
    summary = summary or deterministic_summary(name, role, prof)
    jobs = _employment(prof)
    return {
        "name": name,
        "email": app.reply_to_addr or (cand.email if cand else ""),
        "role": role,
        "total_experience": _years(prof),
        "current_role": _split_title_company(_clean(prof.get("current_role")), "")[0],
        "education": _education(prof) or ["Not stated in resume"],
        "skills": _skills(prof) or ["Not stated in resume"],
        "previous_companies": [j.split(" at ", 1)[1].split(" (")[0].split(":")[0] for j in jobs if " at " in j],
        "experience_details": jobs or ["Not stated in resume"],
        "summary": summary,
        "summary_source": source,
    }


def brief_text(b: dict) -> str:
    """Plain-text block for the .txt email template."""
    lines = [
        f"Candidate name     : {b['name']}",
        f"Candidate email    : {b['email']}",
        f"Applied role       : {b['role']}",
        f"Total experience   : {b['total_experience']}",
        f"Education          : {'; '.join(b['education'])}",
        f"Technical skills   : {', '.join(b['skills'])}",
        "Previous experience:",
    ]
    lines += [f"  - {x}" for x in b["experience_details"]]
    lines += ["", f"Profile summary ({'AI-generated' if b['summary_source'] == 'AI' else 'auto-generated'}):",
              f"  {b['summary']}"]
    return "\n".join(lines)


def primary_resume_attachment(ctx: AppContext, s: Session, app: Application) -> dict | None:
    """The application's primary resume as an EmailOutbox attachment (strictly owned by ``app``)."""
    doc = None
    if app.primary_document_id:
        d = s.get(CandidateDocument, app.primary_document_id)
        if d is not None and d.application_id == app.id:
            doc = d
    if doc is None:
        doc = s.scalar(select(CandidateDocument).where(CandidateDocument.application_id == app.id,
                                                       CandidateDocument.is_primary_resume == True,  # noqa: E712
                                                       CandidateDocument.validation_status == "VALID")
                       .order_by(CandidateDocument.created_at.desc()))
    if doc is None or doc.application_id != app.id or not doc.storage_path:
        return None
    try:
        ctx.storage.get(doc.storage_path)  # verify the object exists before promising an attachment
    except Exception as e:
        log.warning("Primary resume %s for %s not retrievable from storage: %s", doc.id, app.id, e)
        return None
    ext = (doc.original_filename.rsplit(".", 1)[-1].lower() if "." in doc.original_filename else
           (doc.detected_type or "pdf").lower())
    return {"path": doc.storage_path, "storage_key": doc.storage_path, "filename": doc.original_filename,
            "mime": _MIME.get(ext, "application/octet-stream"), "document_id": doc.id,
            "application_id": app.id}
