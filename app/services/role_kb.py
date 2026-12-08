"""Job Role Knowledge Base & Experience-Level Classification service.

Stores role-specific keywords (mandatory & optional), responsibilities, experience ranges,
and configurable scoring weightages in `system_settings` (persisted in DB) and keeps
`JobOpening` / `JobRequirement` synchronized so web forms and email intake share one source of truth.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import PROJECT_ROOT, Settings
from app.db.models import JobOpening, JobRequirement
from app.logging_setup import emit_activity
from app.services.settings_store import get_setting, set_setting
from app.services.workflow import record_event

KB_SETTINGS_KEY = "role_knowledge_base"
KB_DELETED_KEY = "role_knowledge_base_deleted"
DEFAULT_KB_FILE = PROJECT_ROOT / "config" / "role_knowledge_base.json"

EXPERIENCE_LEVELS = ("Fresher", "Junior", "Mid-Level", "Senior", "Lead / Architect")
ExperienceLevel = Literal["Fresher", "Junior", "Mid-Level", "Senior", "Lead / Architect"]


class ScoreWeightages(BaseModel):
    technical_skills: int = Field(default=40, ge=0, le=100)
    relevant_experience: int = Field(default=25, ge=0, le=100)
    project_experience: int = Field(default=20, ge=0, le=100)
    role_responsibilities: int = Field(default=10, ge=0, le=100)
    education_certification: int = Field(default=5, ge=0, le=100)

    @model_validator(mode="after")
    def _check_total(self) -> "ScoreWeightages":
        total = (
            self.technical_skills
            + self.relevant_experience
            + self.project_experience
            + self.role_responsibilities
            + self.education_certification
        )
        if total != 100:
            raise ValueError(f"Weightages must total 100% (currently {total}%).")
        return self


class RoleKnowledgeEntry(BaseModel):
    job_id: str = Field(min_length=2, max_length=64)
    title: str = Field(min_length=2, max_length=200)
    aliases: list[str] = Field(default_factory=list)
    department: str = ""
    location: str = ""
    employment_type: str = "Full-time"
    status: Literal["ACTIVE", "PAUSED", "CLOSED"] = "ACTIVE"
    public_description: str = ""
    experience_level: ExperienceLevel = "Mid-Level"
    min_experience_years: float = Field(default=0.0, ge=0.0, le=40.0)
    max_experience_years: float = Field(default=5.0, ge=0.0, le=50.0)
    mandatory_skills: list[str] = Field(default_factory=list)
    optional_skills: list[str] = Field(default_factory=list)
    responsibilities: list[str] = Field(default_factory=list)
    weightages: ScoreWeightages = Field(default_factory=ScoreWeightages)
    verbal_question_count: int = Field(default=15, ge=1, le=50)
    coding_question_count: int = Field(default=5, ge=0, le=15)
    programming_languages: list[str] = Field(default_factory=lambda: ["python", "java"])
    sql_dialects: list[str] = Field(default_factory=lambda: ["postgresql", "mysql", "sqlserver"])

    @model_validator(mode="after")
    def _check_range(self) -> "RoleKnowledgeEntry":
        if self.max_experience_years < self.min_experience_years:
            raise ValueError("Max experience years must be >= min experience years.")
        return self

    @property
    def all_keywords(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for kw in [*self.mandatory_skills, *self.optional_skills]:
            k = kw.strip()
            if k and k.lower() not in seen:
                seen.add(k.lower())
                out.append(k)
        return out


def classify_experience_level(years: float | None) -> str:
    """Map numeric years of experience to the standard 5-tier classification."""
    if years is None:
        return "Unknown"
    if years < 1.0:
        return "Fresher"
    if years < 3.0:
        return "Junior"
    if years < 5.0:
        return "Mid-Level"
    if years < 8.0:
        return "Senior"
    return "Lead / Architect"


def _load_seed_entries(kb_file: Path = DEFAULT_KB_FILE) -> dict[str, dict]:
    if not kb_file.exists():
        return {}
    raw = json.loads(kb_file.read_text(encoding="utf-8"))
    entries: dict[str, dict] = {}
    for item in raw.get("roles", []):
        entry = RoleKnowledgeEntry.model_validate(item)
        entries[entry.job_id] = entry.model_dump()
    return entries


def ensure_kb_seeded(s: Session, kb_file: Path = DEFAULT_KB_FILE, settings: Settings | None = None) -> dict[str, RoleKnowledgeEntry]:
    """Load KB from DB `system_settings`, seeding any missing default roles from JSON."""
    stored = get_setting(s, KB_SETTINGS_KEY, default={})
    if not isinstance(stored, dict):
        stored = {}
    deleted = set(get_setting(s, KB_DELETED_KEY, default=[]) or [])
    seed = _load_seed_entries(kb_file)
    changed = False
    for jid, data in seed.items():
        if jid not in stored and jid not in deleted:
            stored[jid] = data
            changed = True
    if changed:
        set_setting(s, KB_SETTINGS_KEY, stored, updated_by="system_seed")
    entries = {jid: RoleKnowledgeEntry.model_validate(v) for jid, v in stored.items()}
    # Ensure any active KB role missing from job_openings is synced
    if settings is not None:
        for entry in entries.values():
            if s.get(JobOpening, entry.job_id) is None:
                save_role_kb(s, settings, entry, actor="system_seed", log_event=False)
    return entries


def list_role_kb(s: Session) -> list[RoleKnowledgeEntry]:
    entries = ensure_kb_seeded(s)
    return sorted(entries.values(), key=lambda r: r.title.lower())


def get_role_kb(s: Session, job_id: str | None) -> RoleKnowledgeEntry | None:
    if not job_id:
        return None
    entries = ensure_kb_seeded(s)
    if job_id in entries:
        return entries[job_id]
    # Fallback: construct from JobOpening + JobRequirement if added only via jobs.json
    job = s.get(JobOpening, job_id)
    if not job:
        return None
    reqs = s.scalars(
        select(JobRequirement).where(
            JobRequirement.job_id == job.id,
            JobRequirement.rubric_version == job.rubric_version,
        )
    ).all()
    mand = [r.name for r in reqs if r.required and r.category == "SKILL"]
    opt = [r.name for r in reqs if not r.required and r.category == "SKILL"]
    min_y = next((r.min_years for r in reqs if r.category == "EXPERIENCE" and r.min_years is not None), 0.0) or 0.0
    return RoleKnowledgeEntry(
        job_id=job.id,
        title=job.title,
        aliases=list(job.aliases or [job.title]),
        department=job.department,
        location=job.location,
        employment_type=job.employment_type or "Full-time",
        status=job.status,
        public_description=job.public_description,
        experience_level=classify_experience_level(min_y) if min_y > 0 else "Mid-Level",  # type: ignore[arg-type]
        min_experience_years=min_y,
        max_experience_years=max(min_y + 3.0, 5.0),
        mandatory_skills=mand,
        optional_skills=opt,
    )


def save_role_kb(
    s: Session,
    settings: Settings,
    entry: RoleKnowledgeEntry,
    *,
    actor: str = "admin",
    log_event: bool = True,
) -> RoleKnowledgeEntry:
    """Persist a role KB entry and synchronize its JobOpening & JobRequirement records."""
    entries = ensure_kb_seeded(s)
    is_update = entry.job_id in entries
    entries[entry.job_id] = entry
    set_setting(s, KB_SETTINGS_KEY, {k: v.model_dump() for k, v in entries.items()}, updated_by=actor)
    deleted = [x for x in (get_setting(s, KB_DELETED_KEY, default=[]) or []) if x != entry.job_id]
    set_setting(s, KB_DELETED_KEY, deleted, updated_by=actor)

    job = s.get(JobOpening, entry.job_id)
    if job is None:
        job = JobOpening(
            id=entry.job_id,
            rubric_version="v1",
            policy_version="policy-v1",
            template_version="templates-v1-draft",
            authorized_reviewers=list(settings.approver_allowlist),
        )
        s.add(job)
    job.title = entry.title
    job.aliases = entry.aliases or [entry.title]
    job.department = entry.department
    job.location = entry.location
    job.employment_type = entry.employment_type
    job.status = entry.status
    job.public_description = entry.public_description
    if not job.authorized_reviewers:
        job.authorized_reviewers = list(settings.approver_allowlist)
    s.flush()

    # Ensure JobRequirement rows exist for this job so handle_screen can run on newly added roles
    existing_reqs = s.scalars(
        select(JobRequirement).where(
            JobRequirement.job_id == job.id,
            JobRequirement.rubric_version == job.rubric_version,
        )
    ).all()
    if not existing_reqs:
        mand = entry.mandatory_skills or [entry.title]
        opt = entry.optional_skills
        # Build criteria summing to 100
        reqs_spec = [
            ("mandatory_skills", "Core Role Skills", "SKILL", True, 50, mand, None, "Core mandatory skills for the role."),
            ("optional_skills", "Preferred Role Skills", "SKILL", False, 20, opt or mand, None, "Preferred skills for the role."),
            ("experience", f"Relevant experience ({entry.min_experience_years:g}+ years)", "EXPERIENCE", True, 25, [], entry.min_experience_years, "Required experience range."),
            ("education", "Relevant Qualification", "EDUCATION", False, 5, ["Bachelor", "B.Tech", "B.E", "B.Sc", "Master", "M.Sc", "MCA", "Degree"], None, "Relevant academic qualification."),
        ]
        for key, name, cat, req_flag, weight, aliases, min_y, desc in reqs_spec:
            s.add(
                JobRequirement(
                    job_id=job.id,
                    criterion_key=key,
                    name=name,
                    category=cat,
                    required=req_flag,
                    weight=weight,
                    aliases=aliases,
                    min_years=min_y,
                    rubric_description=desc,
                    rubric_version=job.rubric_version,
                )
            )
        job.config_hash = hashlib.sha256(entry.model_dump_json().encode()).hexdigest()
        s.flush()
    if log_event:
        ev_type = "KNOWLEDGE_BASE_UPDATED" if is_update else "KNOWLEDGE_BASE_ADDED"
        record_event(
            s,
            ev_type,
            source="ADMIN_KB",
            actor=actor,
            payload={"job_id": entry.job_id, "title": entry.title, "status": entry.status},
        )
        emit_activity("ADMIN_KB", f"{'Updated' if is_update else 'Added'} Role: {entry.title} ({entry.job_id})", "SUCCESS",
                      level="SUCCESS", candidate=actor)
    return entry


def delete_role_kb(s: Session, job_id: str, *, actor: str = "admin") -> RoleKnowledgeEntry | None:
    """Remove a role from the Role Knowledge Base and close its JobOpening safely."""
    entries = ensure_kb_seeded(s)
    removed = entries.pop(job_id, None)
    if removed is None:
        return None
    set_setting(s, KB_SETTINGS_KEY, {k: v.model_dump() for k, v in entries.items()}, updated_by=actor)
    deleted = list(dict.fromkeys([*(get_setting(s, KB_DELETED_KEY, default=[]) or []), job_id]))
    set_setting(s, KB_DELETED_KEY, deleted, updated_by=actor)
    job = s.get(JobOpening, job_id)
    if job is not None:
        job.status = "CLOSED"
        s.flush()
    record_event(
        s,
        "KNOWLEDGE_BASE_DELETED",
        source="ADMIN_KB",
        actor=actor,
        payload={"job_id": job_id, "title": removed.title},
    )
    emit_activity("ADMIN_KB", f"Deleted Role: {removed.title} ({job_id})", "WARNING",
                  level="WARNING", candidate=actor)
    return removed


def identify_role_from_kb(
    s: Session,
    *,
    subject: str,
    body: str,
    resume_text: str,
    experience_years: float | None = None,
    job_titles: list[str] | None = None,
) -> tuple[JobOpening | None, str, float]:
    """Identify the best matching ACTIVE job role using email subject/body, resume skills, titles, and projects."""
    import re

    entries = ensure_kb_seeded(s)
    active_jobs = {j.id: j for j in s.scalars(select(JobOpening).where(JobOpening.status == "ACTIVE")).all()}
    if not active_jobs:
        return None, "Role Not Identified", 0.0

    subj_low = (subject or "").lower()
    body_low = (body or "").lower()
    res_low = (resume_text or "").lower()
    titles_low = " ".join(t.lower() for t in (job_titles or []) if t)

    scored: list[tuple[float, str, str]] = []
    for jid, job in active_jobs.items():
        kb = entries.get(jid)
        if not kb:
            continue
        score = 0.0
        reasons: list[str] = []

        # 1. Explicit title / alias in email subject, body, or previous job titles
        for alias in {kb.title, *kb.aliases}:
            al = alias.strip().lower()
            if len(al) < 3:
                continue
            pat = re.compile(r"(?<![a-z0-9])" + re.escape(al) + r"(?![a-z0-9])")
            if pat.search(subj_low):
                score += 50.0
                reasons.append(f"subject matched '{alias}'")
                break
            if pat.search(body_low):
                score += 35.0
                reasons.append(f"email body matched '{alias}'")
                break
            if pat.search(titles_low):
                score += 30.0
                reasons.append(f"previous title matched '{alias}'")
                break

        # 2. Resume skills & project experience match against KB keywords
        mand_hits = 0
        for sk in kb.mandatory_skills:
            parts = [p.strip().lower() for p in re.split(r"\s*/\s*", sk) if p.strip()]
            if any(re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", res_low) for p in parts):
                mand_hits += 1
        opt_hits = 0
        for sk in kb.optional_skills:
            parts = [p.strip().lower() for p in re.split(r"\s*/\s*", sk) if p.strip()]
            if any(re.search(r"(?<![a-z0-9])" + re.escape(p) + r"(?![a-z0-9])", res_low) for p in parts):
                opt_hits += 1

        if kb.mandatory_skills:
            mand_ratio = mand_hits / len(kb.mandatory_skills)
            score += mand_ratio * 40.0
            if mand_hits:
                reasons.append(f"{mand_hits}/{len(kb.mandatory_skills)} mandatory skills")
        if kb.optional_skills:
            score += (opt_hits / len(kb.optional_skills)) * 10.0

        # 3. Seniority alignment when experience_years is known
        if experience_years is not None:
            is_senior_role = kb.experience_level in ("Senior", "Lead / Architect")
            if is_senior_role and experience_years >= kb.min_experience_years:
                score += 8.0
            elif not is_senior_role and experience_years < 5.0:
                score += 8.0

        scored.append((score, jid, "; ".join(reasons)))

    scored.sort(key=lambda x: x[0], reverse=True)
    if not scored or scored[0][0] < 35.0:
        return None, "Role Not Identified", 0.0
    best_score, best_id, best_reason = scored[0]
    confidence = min(1.0, round(best_score / 100.0, 2))
    return active_jobs[best_id], best_reason or "role_kb_ai", confidence
