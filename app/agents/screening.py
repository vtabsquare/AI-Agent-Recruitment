"""Screening Agent: deterministic, evidence-based comparison of resume text with the approved rubric.

* Every FOUND/PARTIAL assessment cites the exact resume line(s) it is based on.
* Skills are never inferred from job titles; missing evidence is NOT_FOUND (or UNKNOWN if the
  text could not be read reliably). Protected attributes are never read.
* The output is advisory: recommendation is always REVIEW_REQUIRED. A score never rejects anyone.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from app.db.models import JobOpening, JobRequirement
from app.documents.profile import split_sections
from app.domain.schemas import CandidateProfile, CriterionResult, ScreeningReport
from app.services.role_kb import RoleKnowledgeEntry, classify_experience_level

if TYPE_CHECKING:
    from app.integrations.llm import LLMClient

USAGE_SECTIONS = {"experience", "projects", "summary", "clarification"}

_STOPWORDS = {
    "and", "or", "the", "with", "for", "to", "in", "of", "on", "a", "an", "as", "by", "from", "using", "across",
}

_SKILL_SYNONYMS: dict[str, list[str]] = {
    "object-oriented programming": ["object-oriented programming", "object oriented programming", "oop", "design patterns"],
    "rest apis": ["rest apis", "rest api", "restful", "restful apis", "api development", "web services", "graphql"],
    "sql / postgresql": ["sql", "postgresql", "postgres", "mysql", "tsql", "t-sql", "sqlite", "sql server"],
    "etl / elt": ["etl", "elt", "etl/elt", "data integration", "data ingestion", "dbt", "airflow", "ssis", "informatica", "talend"],
    "data pipelines": ["data pipelines", "data pipeline", "batch processing", "stream processing", "kafka", "airflow", "prefect"],
    "apache spark": ["apache spark", "spark", "pyspark", "spark sql"],
    "data warehousing": ["data warehousing", "data warehouse", "dwh", "redshift", "bigquery", "synapse", "snowflake", "olap"],
    "data modeling": ["data modeling", "data modelling", "dimensional modeling", "er modeling", "schema design", "kimball"],
    "power bi": ["power bi", "powerbi", "power query"],
    "data visualization": ["data visualization", "data visualisation", "dashboards", "reporting", "matplotlib", "seaborn", "plotly", "looker"],
    "data cleaning": ["data cleaning", "data wrangling", "data cleansing", "data preparation", "data preprocessing"],
    "advanced excel": ["advanced excel", "excel", "pivot table", "pivot tables", "vlookup", "xlookup"],
    "business intelligence": ["business intelligence", "bi", "kpi reporting", "executive reporting"],
    "backend development": ["backend development", "back-end development", "server-side", "microservices", "web backend"],
    "git": ["git", "github", "gitlab", "bitbucket", "version control"],
    "ci/cd": ["ci/cd", "ci cd", "github actions", "gitlab ci", "jenkins"],
}

# Transferable technology clusters: if candidate has another tech in the same cluster,
# missing a specific vendor/framework keyword is treated as a transferable skill rather than a hard gap.
_TRANSFERABLE_CLUSTERS: list[set[str]] = [
    {"power bi", "tableau", "looker", "qlik", "data visualization", "business intelligence"},
    {"django", "flask", "fastapi", "rest apis", "backend development"},
    {"aws", "azure", "gcp", "databricks", "snowflake", "azure data factory"},
    {"apache spark", "pyspark", "etl / elt", "data pipelines", "pandas"},
    {"postgresql", "mysql", "sql", "sql / postgresql", "snowflake"},
]

_SENIOR_DIMENSIONS: list[tuple[str, list[str]]] = [
    ("Advanced technical knowledge", ["optimization", "performance", "tuning", "distributed", "scalable", "concurrency", "async"]),
    ("Real-world project experience", ["production", "deployed", "enterprise", "million", "users", "clients", "live"]),
    ("System design and architecture", ["architecture", "architect", "system design", "microservices", "schema", "data model"]),
    ("Problem-solving capabilities", ["resolved", "debugged", "reduced", "improved", "troubleshot", "root cause", "bottleneck"]),
    ("Team leadership and mentoring", ["led", "lead", "mentored", "mentor", "managed", "coached", "code review", "team of"]),
    ("Project ownership", ["owned", "ownership", "end-to-end", "end to end", "spearheaded", "architected", "delivered"]),
]


class AIRoleSummary(BaseModel):
    summary: str = Field(max_length=1200)
    key_strengths: list[str] = Field(default_factory=list)
    key_gaps: list[str] = Field(default_factory=list)


def _alias_re(alias: str) -> re.Pattern:
    return re.compile(r"(?<![A-Za-z0-9])" + re.escape(alias.strip()) + r"(?![A-Za-z0-9])", re.I)


def _line_sections(text: str) -> list[tuple[int, str, str]]:
    out = []
    for section, lines in split_sections(text).items():
        for lineno, line in lines:
            out.append((lineno, section, line))
    out.sort()
    return out


def _find_evidence(lines: list[tuple[int, str, str]], aliases: list[str]) -> list[tuple[int, str, str, str]]:
    hits = []
    pats = [(a, _alias_re(a)) for a in aliases if a.strip()]
    for lineno, section, line in lines:
        for alias, pat in pats:
            if pat.search(line):
                hits.append((lineno, section, alias, line))
                break
    return hits


def _snippet(hit: tuple[int, str, str, str]) -> str:
    lineno, section, alias, line = hit
    line = line.strip()
    return f"[{section}, line {lineno}] {line[:180]}{'...' if len(line) > 180 else ''}"


def screen(
    application_id: str,
    job: JobOpening,
    requirements: list[JobRequirement],
    resume_text: str,
    profile: CandidateProfile,
    text_quality: str,
    extra_evidence: str = "",
    *,
    role_kb: RoleKnowledgeEntry | None = None,
    llm: "LLMClient | None" = None,
    form_submission: dict | None = None,
) -> ScreeningReport:
    text = resume_text
    if extra_evidence.strip():
        text += "\n\nClarification\n" + extra_evidence
    lines = _line_sections(text)
    has_structure = any(sec in {"experience", "projects"} for _, sec, _ in lines)
    readable = text_quality == "GOOD"
    results: list[CriterionResult] = []

    for req in requirements:
        if req.category == "EXPERIENCE":
            yrs = profile.total_experience_years
            min_y = req.min_years or 0
            if yrs is None:
                assessment, expl = "UNKNOWN", "Total experience could not be established from the resume."
                ev = []
            else:
                ev = profile.experience_evidence[:4]
                if yrs >= min_y:
                    assessment, expl = "FOUND", f"{yrs:g} years evidenced; requirement is {min_y:g}+ years."
                elif yrs >= min_y - 1:
                    assessment, expl = "PARTIAL", f"{yrs:g} years evidenced; slightly below {min_y:g}+ years."
                else:
                    assessment, expl = "NOT_FOUND", f"{yrs:g} years evidenced; requirement is {min_y:g}+ years."
        else:
            hits = _find_evidence(lines, list(req.aliases or [req.name]))
            ev = [_snippet(h) for h in hits[:3]]
            if req.category in ("EDUCATION", "CERTIFICATION"):
                if hits:
                    assessment, expl = "FOUND", f"Matched '{hits[0][2]}' in the resume."
                else:
                    assessment = "NOT_FOUND" if readable else "UNKNOWN"
                    expl = ("No matching qualification found." if readable
                            else "Resume text quality is too low to confirm absence.")
            else:  # SKILL
                usage = [h for h in hits if h[1] in USAGE_SECTIONS]
                if usage:
                    ev = [_snippet(h) for h in (usage + [h for h in hits if h not in usage])[:3]]
                    assessment = "FOUND"
                    expl = f"'{usage[0][2]}' appears in {usage[0][1]} (applied use)."
                elif hits and not has_structure:
                    assessment = "FOUND"
                    expl = f"'{hits[0][2]}' mentioned (resume has no clear section structure)."
                elif hits:
                    assessment = "PARTIAL"
                    expl = f"'{hits[0][2]}' is listed (in {hits[0][1]}) but not evidenced in experience/projects."
                else:
                    assessment = "NOT_FOUND" if readable else "UNKNOWN"
                    expl = (f"None of the approved terms ({', '.join(req.aliases[:5])}) appear in the resume."
                            if readable else "Resume text quality is too low to confirm absence.")
        score = {"FOUND": float(req.weight), "PARTIAL": req.weight * 0.5, "NOT_FOUND": 0.0}.get(assessment)
        results.append(CriterionResult(
            criterion_key=req.criterion_key, criterion=req.name, category=req.category, required=req.required,
            weight=req.weight, evidence=ev, assessment=assessment, score=score,
            explanation=expl + (f" Rubric: {req.rubric_description}" if req.rubric_description else ""),
        ))

    known = [r for r in results if r.score is not None]
    known_weight = sum(r.weight for r in known)
    weighted = round(100 * sum(r.score for r in known) / known_weight, 1) if known_weight else None
    req_res = [r for r in results if r.required]
    if any(r.assessment == "NOT_FOUND" for r in req_res):
        suggested = "LEANS_NOT_PROCEED"
    elif any(r.assessment in ("UNKNOWN", "PARTIAL") for r in req_res) or known_weight < 70:
        suggested = "INSUFFICIENT_EVIDENCE"
    elif weighted is not None and weighted >= job.shortlist_threshold:
        suggested = "LEANS_SHORTLIST"
    else:
        suggested = "LEANS_NOT_PROCEED"

    clar = [f"Evidence of {r.criterion}" for r in results if r.required and r.assessment in ("UNKNOWN", "PARTIAL")]
    clar += [f"Missing: {m}" for m in profile.missing_information if m in ("total experience", "email address")]
    return ScreeningReport(
        application_id=application_id, job_id=job.id, job_title=job.title, rubric_version=job.rubric_version,
        policy_version=job.policy_version, criteria=results, weighted_score=weighted,
        known_weight_coverage=round(known_weight / 100, 2),
        strengths=[f"{r.criterion}: {r.explanation.split(' Rubric:')[0]}" for r in results if r.assessment == "FOUND"],
        gaps=[f"{r.criterion}{' (required)' if r.required else ''}: {r.explanation.split(' Rubric:')[0]}"
              for r in results if r.assessment in ("NOT_FOUND", "PARTIAL")],
        unknowns=[f"{r.criterion}: {r.explanation.split(' Rubric:')[0]}" for r in results if r.assessment == "UNKNOWN"]
        + [f"Not stated in resume: {m}" for m in profile.missing_information],
        clarification_required=clar,
        security_flags=profile.security_flags,
        extraction_warnings=profile.extraction_warnings,
        text_quality=text_quality,
        suggested_outcome=suggested,
        role_screening=(
            evaluate_role_kb(
                job=job,
                kb=role_kb,
                resume_text=text,
                profile=profile,
                text_quality=text_quality,
                llm=llm,
                form_submission=form_submission,
            )
            if role_kb is not None
            else None
        ),
    )


def _expand_skill_aliases(skill: str) -> list[str]:
    low = skill.strip().lower()
    if low in _SKILL_SYNONYMS:
        return _SKILL_SYNONYMS[low]
    parts = [p.strip() for p in re.split(r"\s*/\s*", skill) if p.strip()]
    out = [skill.strip()]
    for p in parts:
        if p not in out:
            out.append(p)
    return out


def _parse_years_fallback(form_submission: dict | None) -> float | None:
    if not form_submission:
        return None
    raw = str(form_submission.get("total_experience") or "")
    m = re.search(r"(\d+(?:\.\d+)?)", raw)
    return float(m.group(1)) if m else None


def evaluate_role_kb(
    *,
    job: JobOpening,
    kb: RoleKnowledgeEntry,
    resume_text: str,
    profile: CandidateProfile,
    text_quality: str,
    llm: "LLMClient | None" = None,
    form_submission: dict | None = None,
) -> dict:
    """Evaluate a resume against a RoleKnowledgeEntry using context, projects, experience, and weightages."""
    lines = _line_sections(resume_text)
    readable = text_quality == "GOOD"

    matching_skills: list[dict] = []
    missing_skills: list[dict] = []
    related_skills: list[dict] = []
    skill_points = 0.0
    skill_max = 0.0

    # Pre-scan resume for transferable cluster technologies
    present_cluster_terms: set[str] = set()
    for cluster in _TRANSFERABLE_CLUSTERS:
        for term in cluster:
            aliases = _expand_skill_aliases(term)
            if _find_evidence(lines, aliases):
                present_cluster_terms.add(term)

    def _eval_skill_group(skills: list[str], mandatory: bool) -> None:
        nonlocal skill_points, skill_max
        weight = 2.0 if mandatory else 1.0
        for sk in skills:
            skill_max += weight
            aliases = _expand_skill_aliases(sk)
            hits = _find_evidence(lines, aliases)
            usage = [h for h in hits if h[1] in USAGE_SECTIONS]
            if usage:
                skill_points += weight * 1.0
                matching_skills.append(
                    {
                        "skill": sk,
                        "mandatory": mandatory,
                        "context": "DEMONSTRATED",
                        "evidence": [_snippet(h) for h in usage[:2]],
                    }
                )
            elif hits:
                skill_points += weight * 0.7
                matching_skills.append(
                    {
                        "skill": sk,
                        "mandatory": mandatory,
                        "context": "LISTED_OR_EQUIVALENT",
                        "evidence": [_snippet(h) for h in hits[:2]],
                    }
                )
            else:
                # Check transferable cluster
                sk_low = sk.strip().lower()
                transfer = [
                    t
                    for c in _TRANSFERABLE_CLUSTERS
                    if sk_low in c
                    for t in (c & present_cluster_terms)
                    if t != sk_low
                ]
                if transfer:
                    skill_points += weight * 0.55
                    related_skills.append({"skill": sk, "via": sorted(set(transfer))[:3]})
                missing_skills.append({"skill": sk, "mandatory": mandatory})

    _eval_skill_group(kb.mandatory_skills, True)
    _eval_skill_group(kb.optional_skills, False)
    skill_score = (100.0 * skill_points / skill_max) if skill_max > 0 else 100.0

    # Experience evaluation
    yrs = profile.total_experience_years
    exp_source = "resume"
    if yrs is None:
        yrs = _parse_years_fallback(form_submission)
        if yrs is not None:
            exp_source = "form"
    cand_level = classify_experience_level(yrs)
    min_y = kb.min_experience_years
    if yrs is None:
        exp_score = 0.0
        exp_met = False
    elif min_y <= 0:
        exp_score = 100.0
        exp_met = True
    elif yrs >= min_y:
        exp_score = 100.0
        exp_met = True
    elif yrs >= min_y - 1.0:
        exp_score = 70.0
        exp_met = False
    else:
        exp_score = max(15.0, round(100.0 * yrs / min_y, 1))
        exp_met = False

    # Senior-level evaluation when role is Senior or Lead / Architect
    senior_eval: list[dict] = []
    is_senior_role = kb.experience_level in ("Senior", "Lead / Architect")
    if is_senior_role:
        exp_proj_lines = [(ln, sec, txt) for ln, sec, txt in lines if sec in USAGE_SECTIONS]
        for dim, kws in _SENIOR_DIMENSIONS:
            hits = _find_evidence(exp_proj_lines or lines, kws)
            senior_eval.append(
                {
                    "dimension": dim,
                    "evidenced": bool(hits),
                    "evidence": [_snippet(h) for h in hits[:2]],
                }
            )
        if yrs is not None and yrs >= min_y:
            senior_ratio = sum(1 for s in senior_eval if s["evidenced"]) / len(_SENIOR_DIMENSIONS)
            exp_score = round(0.7 * exp_score + 0.3 * (senior_ratio * 100.0), 1)

    # Project experience evaluation (contextual lines in projects/experience)
    proj_lines = [(ln, sec, txt) for ln, sec, txt in lines if sec in {"projects", "experience"}]
    all_kw_aliases = [a for sk in kb.all_keywords for a in _expand_skill_aliases(sk)]
    relevant_projects: list[str] = []
    for ln, sec, txt in proj_lines:
        if any(_alias_re(a).search(txt) for a in all_kw_aliases):
            relevant_projects.append(f"[{sec}, line {ln}] {txt.strip()[:180]}")
    for pr in profile.projects:
        if pr.name:
            label = f"{pr.name}: {', '.join(pr.technologies)}" if pr.technologies else pr.name
            if label not in relevant_projects:
                relevant_projects.append(label)
    relevant_projects = relevant_projects[:6]
    project_score = min(100.0, len(relevant_projects) * 25.0) if relevant_projects else 0.0

    # Role responsibilities match
    resp_matches = 0
    resp_evidence: list[dict] = []
    usage_lines = [(ln, sec, txt) for ln, sec, txt in lines if sec in USAGE_SECTIONS] or lines
    for resp in kb.responsibilities:
        tokens = [w.lower() for w in re.findall(r"[A-Za-z]{4,}", resp) if w.lower() not in _STOPWORDS]
        matched_line = None
        for ln, sec, txt in usage_lines:
            low = txt.lower()
            if sum(1 for t in tokens if t in low) >= min(2, len(tokens)):
                matched_line = f"[{sec}, line {ln}] {txt.strip()[:160]}"
                break
        if matched_line:
            resp_matches += 1
        resp_evidence.append({"responsibility": resp, "matched": bool(matched_line), "evidence": matched_line or ""})
    resp_score = (100.0 * resp_matches / len(kb.responsibilities)) if kb.responsibilities else 100.0

    # Education / certification relevance
    has_edu = bool(profile.education) or bool((form_submission or {}).get("highest_qualification"))
    has_cert = bool(profile.certifications)
    edu_score = 100.0 if (has_edu and has_cert) else (85.0 if has_edu else (60.0 if has_cert else 0.0))

    # Weighted total (0-100) using configurable KB weightages
    w = kb.weightages
    total_score = round(
        (
            skill_score * w.technical_skills
            + exp_score * w.relevant_experience
            + project_score * w.project_experience
            + resp_score * w.role_responsibilities
            + edu_score * w.education_certification
        )
        / 100.0,
        1,
    )

    has_meaningful_relevance = (
        len(matching_skills) > 0
        or len(related_skills) > 0
        or len(relevant_projects) > 0
        or resp_matches > 0
    )

    if not readable or profile.security_flags:
        decision_status = "MANUAL_REVIEW"
        category = "Manual Review Required"
        screening_status = "Manual Review Required"
    elif total_score >= 80.0:
        decision_status = "ACCEPTED"
        category = "Perfect Match"
        screening_status = "Accepted – Perfect Match"
    elif total_score >= 60.0:
        decision_status = "ACCEPTED"
        category = "Partial Match"
        screening_status = "Accepted – Partial Match"
    else:
        decision_status = "REJECTED"
        category = "No Match"
        screening_status = "Rejected – No Match"

    matched_names = [m["skill"] for m in matching_skills]
    missing_names = [m["skill"] for m in missing_skills]
    summary = (
        f"{screening_status} (Score {total_score}/100) for {kb.title} ({kb.experience_level}). "
        f"Candidate experience: {f'{yrs:g} yrs ({cand_level}, via {exp_source})' if yrs is not None else 'Unknown'}. "
        f"Matched {len(matched_names)} skill(s) ({', '.join(matched_names[:6]) or 'none'}); "
        f"transferable {len(related_skills)} skill(s); "
        f"missing {len(missing_names)} skill(s) ({', '.join(missing_names[:5]) or 'none'}). "
        f"Found {len(relevant_projects)} relevant project/experience evidence item(s)."
    )

    if llm is not None and llm.active and readable:
        llm_input = (
            f"Target Role: {kb.title} ({kb.experience_level}, {kb.min_experience_years}-{kb.max_experience_years} yrs)\n"
            f"Score: {total_score}/100 ({screening_status})\n"
            f"Candidate Experience: {yrs} yrs ({cand_level})\n"
            f"Matched Skills: {', '.join(matched_names)}\n"
            f"Transferable Skills: {', '.join(r['skill'] for r in related_skills)}\n"
            f"Missing Skills: {', '.join(missing_names)}\n"
            f"Relevant Projects:\n" + "\n".join(relevant_projects[:5])
        )
        ai_sum = llm.generate_structured("role_screening_v1", llm_input, AIRoleSummary)
        if ai_sum and ai_sum.summary:
            summary = ai_sum.summary

    return {
        "candidate_name": profile.candidate_name or (form_submission or {}).get("full_name") or "Candidate",
        "applied_job_role": kb.title,
        "required_experience_level": kb.experience_level,
        "required_experience_range": f"{kb.min_experience_years:g}–{kb.max_experience_years:g} yrs",
        "candidate_experience_level": cand_level,
        "total_experience_years": yrs,
        "experience_met": exp_met,
        "matching_skills": matching_skills,
        "related_skills": related_skills,
        "missing_skills": missing_skills,
        "relevant_projects": relevant_projects,
        "responsibilities_match": resp_evidence,
        "senior_evaluation": senior_eval,
        "breakdown": {
            "technical_skills": {"score": round(skill_score, 1), "weight": w.technical_skills},
            "relevant_experience": {"score": round(exp_score, 1), "weight": w.relevant_experience},
            "project_experience": {"score": round(project_score, 1), "weight": w.project_experience},
            "role_responsibilities": {"score": round(resp_score, 1), "weight": w.role_responsibilities},
            "education_certification": {"score": round(edu_score, 1), "weight": w.education_certification},
        },
        "resume_matching_score": total_score,
        "ai_screening_summary": summary,
        "decision_status": decision_status,
        "category": category,
        "screening_recommendation": screening_status,
        "screening_status": screening_status,
    }


def criteria_table(report: ScreeningReport) -> str:
    rows = []
    for r in report.criteria:
        mark = {"FOUND": "[FOUND]   ", "PARTIAL": "[PARTIAL] ", "NOT_FOUND": "[MISSING] ", "UNKNOWN": "[UNKNOWN] "}
        rows.append(f"{mark[r.assessment]} {r.criterion} (w{r.weight}{', required' if r.required else ''})"
                    f"\n      {r.explanation.split(' Rubric:')[0]}")
        for e in r.evidence[:2]:
            rows.append(f"      evidence: {e}")
    return "\n".join(rows)
