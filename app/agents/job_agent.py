"""Job Requirement Agent: syncs approved job records and deterministically matches applications to them.

The model never invents criteria or picks a job. Matching uses only approved titles/aliases.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import JobOpening, JobRequirement
from app.domain.schemas import JobConfig
from app.logging_setup import get_logger

log = get_logger("job_agent")


def sync_jobs(s: Session, settings: Settings) -> list[str]:
    """Load config/jobs.json into job_openings/job_requirements. Returns list of problems."""
    problems: list[str] = []
    data = json.loads(settings.jobs_config_file.read_text(encoding="utf-8"))
    for raw in data.get("jobs", []):
        try:
            cfg = JobConfig.model_validate(raw)
        except Exception as e:
            problems.append(f"Invalid job config {raw.get('job_id')}: {e}")
            continue
        total = sum(c.weight for c in cfg.criteria)
        if total != 100:
            problems.append(f"{cfg.job_id}: criterion weights total {total}, must be 100 - job not loaded")
            continue
        keys = [c.key for c in cfg.criteria]
        if len(keys) != len(set(keys)):
            problems.append(f"{cfg.job_id}: duplicate criterion keys - job not loaded")
            continue
        unauthorized = [r for r in cfg.authorized_reviewers if r not in settings.approver_allowlist]
        if unauthorized:
            problems.append(f"{cfg.job_id}: reviewers not in APPROVER_ALLOWLIST ignored: {unauthorized}")
        crit_hash = hashlib.sha256(json.dumps([c.model_dump() for c in cfg.criteria], sort_keys=True)
                                   .encode()).hexdigest()
        job = s.get(JobOpening, cfg.job_id)
        if job is None:
            job = JobOpening(id=cfg.job_id)
            s.add(job)
        elif job.rubric_version == cfg.rubric_version and job.config_hash and job.config_hash != crit_hash:
            problems.append(f"{cfg.job_id}: criteria changed but rubric_version '{cfg.rubric_version}' was not "
                            "bumped - keeping the previously approved rubric")
            crit_hash = job.config_hash
            cfg = cfg.model_copy(update={"criteria": []})
        job.title = cfg.title
        job.aliases = cfg.aliases
        job.department = cfg.department
        job.location = cfg.location
        job.employment_type = cfg.employment_type
        job.status = cfg.status
        job.public_description = cfg.public_description
        job.required_documents = cfg.required_documents
        job.authorized_reviewers = [r for r in cfg.authorized_reviewers if r in settings.approver_allowlist]
        job.rubric_version = cfg.rubric_version
        job.policy_version = cfg.policy_version
        job.template_version = cfg.template_version
        job.shortlist_threshold = cfg.shortlist_threshold
        job.config_hash = crit_hash
        s.flush()
        have = s.scalar(select(JobRequirement.id).where(JobRequirement.job_id == cfg.job_id,
                                                        JobRequirement.rubric_version == cfg.rubric_version))
        if not have and cfg.criteria:
            for c in cfg.criteria:
                s.add(JobRequirement(job_id=cfg.job_id, criterion_key=c.key, name=c.name, category=c.category,
                                     required=c.required, weight=c.weight, aliases=c.aliases, min_years=c.min_years,
                                     rubric_description=c.rubric, rubric_version=cfg.rubric_version))
        log.info("Job synced: %s '%s' [%s] rubric %s, reviewers=%d", cfg.job_id, cfg.title, cfg.status,
                 cfg.rubric_version, len(job.authorized_reviewers))
    for p in problems:
        log.error("Job config problem: %s", p)
    return problems


def _norm(t: str) -> str:
    t = t.lower().replace("–", " ").replace("—", " ")
    return " " + re.sub(r"[^a-z0-9+#]+", " ", t).strip() + " "


@dataclass
class MatchResult:
    status: str  # MATCHED | AMBIGUOUS | NONE | INACTIVE
    job: JobOpening | None = None
    candidates: list[str] = field(default_factory=list)
    source: str = ""


def _find(text: str, jobs: list[JobOpening]) -> dict[str, tuple[int, int]]:
    """Return {job_id: longest matched span} with spans contained in another job's span removed."""
    nt = _norm(text)
    spans: dict[str, tuple[int, int]] = {}
    for job in jobs:
        for alias in {job.title, *job.aliases}:
            na = _norm(alias)
            if len(na.strip()) < 3:
                continue
            idx = nt.find(na)
            while idx >= 0:
                span = (idx, idx + len(na))
                cur = spans.get(job.id)
                if cur is None or (span[1] - span[0]) > (cur[1] - cur[0]):
                    spans[job.id] = span
                idx = nt.find(na, idx + 1)
    result = {}
    for jid, (a, b) in spans.items():
        contained = any(o != jid and oa <= a and b <= ob and (ob - oa) > (b - a) for o, (oa, ob) in spans.items())
        if not contained:
            result[jid] = (a, b)
    return result


def match_job(s: Session, texts: list[tuple[str, str]]) -> MatchResult:
    """texts: ordered [(source_label, text)], e.g. subject first, then the sender's own body text."""
    jobs = s.scalars(select(JobOpening)).all()
    for label, text in texts:
        if not text:
            continue
        found = _find(text, jobs)
        if not found:
            continue
        if len(found) > 1:
            active_matches = [jid for jid in found if (j := s.get(JobOpening, jid)) and j.status == "ACTIVE"]
            if len(active_matches) == 1:
                job = s.get(JobOpening, active_matches[0])
                return MatchResult("MATCHED", job=job, candidates=[job.id], source=label)
            return MatchResult("AMBIGUOUS", candidates=sorted(found), source=label)
        job = s.get(JobOpening, next(iter(found)))
        if job.status != "ACTIVE":
            return MatchResult("INACTIVE", job=job, candidates=[job.id], source=label)
        return MatchResult("MATCHED", job=job, candidates=[job.id], source=label)
    return MatchResult("NONE")


def open_roles_text(s: Session) -> str:
    jobs = s.scalars(select(JobOpening).where(JobOpening.status == "ACTIVE").order_by(JobOpening.title)).all()
    if not jobs:
        return "- There are no open positions at the moment."
    return "\n".join(f"- {j.title} ({j.location})" if j.location else f"- {j.title}" for j in jobs)


def requirements_for(s: Session, job: JobOpening) -> list[JobRequirement]:
    return s.scalars(select(JobRequirement).where(JobRequirement.job_id == job.id,
                                                  JobRequirement.rubric_version == job.rubric_version)
                     .order_by(JobRequirement.id)).all()
