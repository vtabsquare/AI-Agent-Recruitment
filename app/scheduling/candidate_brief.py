"""Recruiter confirmation brief (Interview Workflow Improvements - Phase 2).

Once an interview is confirmed the recruiter email carries a candidate profile summary and the candidate's
ORIGINAL resume file as an attachment:

* ``build_candidate_brief``      - name, email, role, total experience, education, technical skills, previous
                                   companies / experience and a short profile summary (Gemini when available,
                                   deterministic fallback otherwise - never blocks the confirmation email).
* ``primary_resume_attachment``  - the application's own primary ``CandidateDocument`` as an outbox attachment
                                   descriptor (served from LocalStorage or the private Supabase bucket).

Review Update Part 1 / Section 2 - story-based summary. The brief now leads with a short, scannable narrative
(``headline`` + ``story``) and priority-ordered highlight sections that follow the Evaluation Priority Table:

    Technical Skills (Very High) > Work Experience (High) = Projects (High) = Problem-Solving (High)
    Education: NOT a summary focus (kept only as a de-emphasised reference field)
    Communication: lower priority (never part of the story)

``get_candidate_brief`` caches the brief on ``Application.profile_snapshot`` so the dashboard / confirmed page
never wait on Gemini more than once.
"""
from __future__ import annotations

import hashlib
import json
import re

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import Application, Candidate, CandidateDocument, JobOpening, JobRequirement
from app.logging_setup import get_logger

log = get_logger("scheduling.brief")

_MIME = {"pdf": "application/pdf", "doc": "application/msword",
         "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


class CandidateSummary(BaseModel):
    summary: str = Field(default="", max_length=2500)


class CandidateStory(BaseModel):
    """Gemini output for the story-based recruiter summary (prompt ``candidate_story_v1``)."""
    headline: str = Field(default="", max_length=240)
    story: str = Field(default="", max_length=2500)
    technical_skills: list[str] = Field(default_factory=list)
    experience_highlights: list[str] = Field(default_factory=list)
    key_projects: list[str] = Field(default_factory=list)
    problem_solving: list[str] = Field(default_factory=list)
    role_relevance: str = Field(default="", max_length=600)


# Evaluation Priority Table (Review Section 2). Education is intentionally absent from the summary sections.
PRIORITY_SECTIONS = (
    ("technical_skills", "Technical Skills", "Very High"),
    ("experience_highlights", "Previous Work Experience", "High"),
    ("key_projects", "Project Experience", "High"),
    ("problem_solving", "Problem-Solving", "High"),
)
_PROBLEM_WORDS = ("optimi", "debug", "troubleshoot", "resolv", "fixed", "reduc", "improv", "automat", "migrat",
                  "scal", "performance", "latency", "bottleneck", "root cause", "refactor", "faster", "speed")
_GENERIC_REQ_WORDS = {"or", "and", "for", "the", "a", "an", "of", "tool", "tools", "analysis", "advanced",
                      "relevant", "experience", "years", "skills", "knowledge", "with", "in", "to", "visualisation",
                      "visualization", "framework", "frameworks", "degree", "bachelor's"}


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


def _first_name(name: str) -> str:
    first = (name or "").strip().split(" ")[0] if name else ""
    return first or "The candidate"


def _lower_first(x: str) -> str:
    x = x.strip().rstrip(".")
    if len(x) > 1 and x[0].isupper() and x[1].islower():
        return x[0].lower() + x[1:]
    return x


def _bullets(text: str) -> list[str]:
    """Split a parsed employment/project summary into clean statements."""
    out = []
    for part in re.split(r"\n|•|;|(?<=[.!?])\s+(?=[A-Z])|\s+-\s+(?=[A-Z])", str(text or "")):
        p = _clean(part.lstrip("-*• "))
        if len(p) >= 8:
            out.append(p.rstrip("."))
    return out


def _jobs(prof: dict) -> list[dict]:
    out = []
    for e in prof.get("employment_history") or []:
        if not isinstance(e, dict):
            continue
        title, company = _split_title_company(_clean(e.get("title")), _clean(e.get("company")))
        if not (title or company):
            continue
        period = " – ".join(_clean(x) for x in [e.get("start"), e.get("end")] if _clean(x))
        out.append({"title": title, "company": company, "period": period, "points": _bullets(e.get("summary"))})
    return out


def _projects(prof: dict) -> list[dict]:
    out = []
    for p in prof.get("projects") or []:
        if isinstance(p, dict) and (p.get("name") or p.get("description")):
            out.append({"name": _clean(p.get("name")) or "Project",
                        "desc": _bullets(p.get("description"))[:1],
                        "tech": [str(x).strip() for x in (p.get("technologies") or []) if str(x).strip()][:5]})
    return out


_SECTION_RE = re.compile(r"^(work experience|professional experience|experience|employment( history)?|projects?|"
                         r"key projects|academic projects|education|certifications?|skills|technical skills|"
                         r"professional summary|summary|achievements|languages|interests|declaration)\s*:?$", re.I)


def _resume_text(s: Session, app: Application) -> str:
    doc = s.get(CandidateDocument, app.primary_document_id) if app.primary_document_id else None
    if doc is None or doc.application_id != app.id:
        doc = s.scalar(select(CandidateDocument).where(CandidateDocument.application_id == app.id,
                                                       CandidateDocument.is_primary_resume == True)  # noqa: E712
                       .order_by(CandidateDocument.created_at.desc()))
    return (doc.extracted_text or "") if doc is not None and doc.application_id == app.id else ""


def enrich_from_resume(prof: dict, text: str) -> dict:
    """Fill missing job bullets / projects from the resume text (deterministic parser leaves them empty)."""
    if not text:
        return prof
    prof = dict(prof)
    jobs = [dict(e) for e in (prof.get("employment_history") or []) if isinstance(e, dict)]
    keys = [(_clean(e.get("title")).split(" - ")[0].split(" – ")[0].lower()[:40]) for e in jobs]
    section, cur, bullets = "", None, {i: [] for i in range(len(jobs))}
    projects: list[dict] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if _SECTION_RE.match(line):
            section, cur = line.lower(), None
            continue
        is_bullet = line[:1] in "-•*▪●"
        body = _clean(line.lstrip("-•*▪● "))
        if "experience" in section or "employment" in section:
            if not is_bullet:
                low = line.lower()
                cur = next((i for i, k in enumerate(keys) if k and low.startswith(k)), cur)
            elif cur is not None and body:
                bullets[cur].append(body)
        elif "project" in section and body:
            if not is_bullet or not projects:
                name, _, desc = body.partition(":")
                if not desc and " - " in body:
                    name, _, desc = body.partition(" - ")
                projects.append({"name": _clean(name)[:80], "description": _clean(desc), "technologies": []})
            else:
                projects[-1]["description"] = (projects[-1]["description"] + "; " + body).strip("; ")
    for i, e in enumerate(jobs):
        if not e.get("summary") and bullets.get(i):
            e["summary"] = "\n".join(bullets[i][:4])
    prof["employment_history"] = jobs
    if not prof.get("projects") and projects:
        prof["projects"] = projects[:4]
    return prof


def _role_skill_terms(s: Session | None, job: JobOpening | None) -> list[str]:
    """Lower-cased SKILL requirement terms of the job (for ordering skills + role relevance)."""
    if s is None or job is None:
        return []
    terms: list[str] = []
    try:
        reqs = s.scalars(select(JobRequirement).where(JobRequirement.job_id == job.id,
                                                      JobRequirement.category == "SKILL")).all()
    except Exception:  # pragma: no cover - never let the brief fail on a lookup
        return []
    for r in reqs:
        for tok in re.split(r"[^a-z0-9+#.]+", f"{r.name} {r.criterion_key}".lower().replace("_", " ")):
            if len(tok) >= 2 and tok not in _GENERIC_REQ_WORDS and tok not in terms:
                terms.append(tok)
    return terms


def _relevant(skill: str, terms: list[str]) -> bool:
    sk = skill.lower()
    words = set(re.split(r"[^a-z0-9+#.]+", sk))
    return any(t == sk or t in words or (len(t) >= 4 and t in sk) for t in terms)


def _story_parts(name: str, role: str, prof: dict, role_terms: list[str] | None = None) -> dict:
    """Deterministic story + priority sections built only from parsed resume facts."""
    role_terms = role_terms or []
    first = _first_name(name)
    skills = _skills(prof)
    rel = [x for x in skills if _relevant(x, role_terms)]
    ordered = rel + [x for x in skills if x not in rel]
    jobs = _jobs(prof)
    projects = _projects(prof)
    has_years = prof.get("total_experience_years") is not None
    cur_title, cur_co = _split_title_company(_clean(prof.get("current_role")), "")
    if not cur_title and jobs:
        cur_title, cur_co = jobs[0]["title"], jobs[0]["company"]

    # ---- headline: experience + current role + core stack
    head = []
    if has_years:
        head.append(f"{_years(prof)} experience")
    if cur_title:
        head.append(cur_title + (f" at {cur_co}" if cur_co else ""))
    if ordered:
        head.append("core stack: " + ", ".join(ordered[:4]))
    headline = " · ".join(head)

    # ---- story (technical skills lead, then experience, projects, problem solving, role fit)
    if not (cur_title or has_years or skills or jobs or projects):
        story = f"{name} is a candidate for the {role} role."
    else:
        opener = f"{first} is " + (f"a {cur_title}" if cur_title else f"a candidate for the {role} role")
        if has_years:
            opener += f" with {_years(prof)} of hands-on experience"
        if cur_title and cur_co:
            opener += f", currently at {cur_co}"
        sents = [opener + "."]
        if ordered:
            core = ordered[:6]
            sents.append("The core technical stack is " + (", ".join(core[:-1]) + f" and {core[-1]}"
                                                            if len(core) > 1 else core[0]) + ".")
        for i, j in enumerate(jobs[:3]):
            where = j["company"] or j["title"]
            if j["points"]:
                did = " and ".join(_lower_first(p) for p in j["points"][:3])
                lead = f"At {where}" if i == 0 else f"Earlier, as {j['title'] or 'a team member'} at {where}"
                when = f" ({j['period']})" if j["period"] else ""
                sents.append(f"{lead}{when}, {first} {did}.")
            elif i == 0 and len(jobs) > 1:
                sents.append(f"Previous roles include " + ", ".join(
                    " at ".join(x for x in [jj["title"], jj["company"]] if x) for jj in jobs[:3]) + ".")
                break
        if projects:
            proj_descs = []
            for p in projects[:3]:
                desc_part = f" where {first} {_lower_first(p['desc'][0])}" if p.get("desc") else ""
                tech_part = f" using {', '.join(p['tech'][:4])}" if p.get("tech") else ""
                proj_descs.append(f"{p['name']}{tech_part}{desc_part}")
            sents.append("Notable projects include " + "; ".join(proj_descs) + ".")
        story = " ".join(sents)

    # ---- priority sections
    exp_hl = []
    for j in jobs[:3]:
        head_j = " at ".join(x for x in [j["title"], j["company"]] if x)
        line = head_j + (f" ({j['period']})" if j["period"] else "")
        if j["points"]:
            line += f" – {j['points'][0]}"
        exp_hl.append(line)
    proj_hl = []
    for p in projects[:3]:
        line = p["name"]
        if p["tech"]:
            line += f" [{', '.join(p['tech'])}]"
        if p["desc"]:
            line += f" – {p['desc'][0]}"
        proj_hl.append(line)
    problem = []
    pool = [pt for j in jobs for pt in j["points"]] + [d for p in projects for d in p["desc"]]
    for pt in pool:
        low = pt.lower()
        if any(w in low for w in _PROBLEM_WORDS) and pt not in problem:
            problem.append(pt)
        if len(problem) >= 2:
            break
    if rel:
        relevance = (f"Hands-on with {', '.join(rel[:5])}, which match the key skills of the {role} role"
                     + (f", backed by {_years(prof)} of practical experience." if has_years else "."))
    elif jobs:
        relevance = (f"Practical experience as {jobs[0]['title'] or 'a professional'}"
                     + (f" at {jobs[0]['company']}" if jobs[0]["company"] else "")
                     + f"; check depth on the core skills of the {role} role in the interview.")
    else:
        relevance = f"Limited detail in the resume; verify hands-on experience for the {role} role in the interview."
    if story and relevance and (rel or jobs) and len(story) < 1800:
        story = story.rstrip() + " " + (f"For the {role} role, the most relevant practical experience includes "
                                        f"{', '.join(rel[:6])}." if rel else "")
        story = story.strip()
    return {"headline": headline, "story": story, "technical_skills": ordered[:8],
            "experience_highlights": exp_hl, "key_projects": proj_hl, "problem_solving": problem,
            "role_relevance": relevance, "relevant_skills": rel[:8]}


def deterministic_summary(name: str, role: str, prof: dict, role_terms: list[str] | None = None) -> str:
    """Story-based fallback summary (no education, technical skills first)."""
    return _story_parts(name, role, prof, role_terms)["story"]


def _no_education(text: str) -> bool:
    low = (text or "").lower()
    return not any(w in low for w in ("b.sc", "b.tech", "b.e.", "m.sc", "m.tech", "mba", "degree", "university",
                                      "college", "bachelor", "master's", "graduat"))


def _ai_story(ctx: AppContext, name: str, role: str, prof: dict, role_terms: list[str]) -> CandidateStory | None:
    llm = getattr(ctx, "llm", None)
    if llm is None or not getattr(llm, "active", False):
        return None
    # Education is deliberately NOT sent: it must not be part of the summary.
    facts = {k: prof.get(k) for k in ("total_experience_years", "current_role", "employment_history",
                                       "technical_skills", "projects", "certifications")}
    try:
        out = llm.generate_structured(
            "candidate_story_v1",
            f"ROLE: {role}\nROLE KEY SKILLS: {', '.join(role_terms) or '-'}\nCANDIDATE: {name}\nPROFILE: {facts}",
            CandidateStory)
    except Exception as e:  # geo_blocked / quota / network: fall back, never block the email
        log.warning("AI candidate story unavailable (%s); using deterministic story", e)
        return None
    if out is None or not (out.story or "").strip():
        return None
    return out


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
    role_terms = _role_skill_terms(s, job)
    try:
        prof = enrich_from_resume(prof, _resume_text(s, app))
    except Exception as e:  # pragma: no cover - enrichment is best-effort
        log.warning("Resume enrichment for brief failed (%s)", e)
    det = _story_parts(name, role, prof, role_terms)
    ai = _ai_story(ctx, name, role, prof, role_terms)
    story = dict(det)
    if ai is not None:
        for key in ("headline", "story", "role_relevance"):
            val = _clean(getattr(ai, key))
            if val and _no_education(val):
                story[key] = val
        for key in ("technical_skills", "experience_highlights", "key_projects", "problem_solving"):
            vals = [_clean(x) for x in getattr(ai, key) if _clean(x) and _no_education(str(x))][:8 if key ==
                                                                                             "technical_skills" else 3]
            if vals:
                story[key] = vals
    source = "AI" if ai is not None and story["story"] != det["story"] else "DETERMINISTIC"
    summary = story["story"]
    jobs = _employment(prof)
    sections = [{"key": k, "label": label, "priority": prio, "items": list(story.get(k) or [])}
                for k, label, prio in PRIORITY_SECTIONS]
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
        # ---- Review Update Part 1 / Section 2: story-based, priority-ordered summary card
        "headline": story["headline"],
        "story": summary,
        "story_sections": sections,
        "role_relevance": story["role_relevance"],
        "relevant_skills": story.get("relevant_skills") or [],
    }


BRIEF_CACHE_KEY = "candidate_brief_v2"


def _profile_signature(app: Application, prof: dict, job: JobOpening | None) -> str:
    raw = json.dumps({"p": prof, "j": job.title if job else app.job_id}, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def get_candidate_brief(ctx: AppContext, s: Session, app: Application, *, persist: bool = True) -> dict:
    """The brief, cached on ``Application.profile_snapshot`` (rebuilt when the parsed profile changes)."""
    prof = _profile(s, app)
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    sig = _profile_signature(app, prof, job)
    snap = app.profile_snapshot if isinstance(app.profile_snapshot, dict) else {}
    cached = snap.get(BRIEF_CACHE_KEY)
    if isinstance(cached, dict) and cached.get("sig") == sig and isinstance(cached.get("brief"), dict):
        return cached["brief"]
    brief = build_candidate_brief(ctx, s, app)
    if persist:
        try:
            new_snap = dict(snap)
            new_snap[BRIEF_CACHE_KEY] = {"sig": sig, "brief": brief}
            app.profile_snapshot = new_snap  # reassign so the JSON column is flagged dirty
            s.flush()
        except Exception as e:  # caching is best-effort
            log.warning("Could not cache candidate brief for %s: %s", app.id, e)
    return brief


def brief_text(b: dict) -> str:
    """Plain-text block for the .txt email template."""
    lines = [f"Profile summary ({'AI-generated' if b['summary_source'] == 'AI' else 'auto-generated'}):"]
    if b.get("headline"):
        lines.append(f"  {b['headline']}")
    lines += [f"  {b['summary']}", ""]
    for sec in b.get("story_sections") or []:
        if sec["items"]:
            lines.append(f"{sec['label']} [{sec['priority']} priority]:")
            lines += [f"  - {x}" for x in sec["items"]]
    if b.get("role_relevance"):
        lines += [f"Role relevance: {b['role_relevance']}", ""]
    lines += [
        f"Candidate name     : {b['name']}",
        f"Candidate email    : {b['email']}",
        f"Applied role       : {b['role']}",
        f"Total experience   : {b['total_experience']}",
        f"Technical skills   : {', '.join(b['skills'])}",
        "Previous experience:",
    ]
    lines += [f"  - {x}" for x in b["experience_details"]]
    lines += [f"Education (reference only, not a summary focus): {'; '.join(b['education'])}"]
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
