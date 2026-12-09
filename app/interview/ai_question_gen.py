"""Candidate-specific, resume-driven interview question generation (Interview Workflow Improvements - Phase 3).

Replaces loading the whole static Common Question Bank into every live session. For each interview session:

1. ``candidate_context``  - role + required skills (Role KB / job), seniority from stated experience, the
                            candidate's skills, frameworks, tools, databases, employment, projects and education
                            (``Application.profile_snapshot``) and an excerpt of the primary resume text.
2. ``plan_counts``        - 15-20 questions (``AI_QUESTION_COUNT``, default 18) split over 4 sections:
                            VERBAL, TECHNICAL, SCENARIO, CODING.
3. ``difficulty_plan``    - BASIC / INTERMEDIATE / ADVANCED balanced for the candidate's experience level.
4. Gemini generates the questions with reference answers (``interview_questions_v1`` prompt). Output is
   validated, de-duplicated and topped up from the deterministic fallback, which is also used on its own when
   Gemini is unavailable or ``geo_blocked``. Coding questions always carry an executable coding spec from the
   curated coding bank so the existing sandbox / evaluation keeps working.
5. The set is persisted in ``SessionQuestionSet`` (``question_category`` per row) and never regenerated on refresh.
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Application, CandidateDocument, InterviewQuestion, InterviewSession, SessionQuestionSet
from app.logging_setup import get_logger

log = get_logger("interview.ai_questions")

CATEGORIES = ("VERBAL", "TECHNICAL", "SCENARIO", "CODING")
CATEGORY_LABELS = {
    "VERBAL": "Section 1 – Verbal Questions",
    "TECHNICAL": "Section 2 – Technical Questions",
    "SCENARIO": "Section 3 – Scenario-Based Questions",
    "CODING": "Section 4 – Coding Questions",
}
TIERS = ("BASIC", "INTERMEDIATE", "ADVANCED")
MIN_QUESTIONS, MAX_QUESTIONS = 15, 20
_SCENARIO_CATS = {"real-time scenario", "problem-solving", "project-based"}


# ------------------------------------------------------------------------------------------- data model
@dataclass
class GenQuestion:
    category: str
    difficulty: str
    text: str
    reference_answer: str = ""
    key_points: list[str] = field(default_factory=list)
    competency: str = "general"
    coding_spec: dict | None = None
    language: str | None = None
    source: str = "FALLBACK"           # AI | FALLBACK | BANK
    bank_question_id: str | None = None


class LLMQuestion(BaseModel):
    category: Literal["VERBAL", "TECHNICAL", "SCENARIO"]
    difficulty: Literal["BASIC", "INTERMEDIATE", "ADVANCED"]
    question: str = Field(min_length=12, max_length=600)
    reference_answer: str = Field(default="", max_length=2000)
    key_points: list[str] = Field(default_factory=list, max_length=8)
    skill: str = Field(default="", max_length=80)


class LLMQuestionSet(BaseModel):
    questions: list[LLMQuestion] = Field(default_factory=list, max_length=30)


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", re.sub(r"\s+", " ", (text or "").lower())).strip()


# ------------------------------------------------------------------------------------------- context
def experience_level(years: float | None) -> str:
    if years is None:
        return "MID"
    if years < 2:
        return "JUNIOR"
    if years < 6:
        return "MID"
    return "SENIOR"


def candidate_context(s: Session, sess: InterviewSession, *, job_id: str) -> dict:
    from app.interview.question_bank import get_role  # role config (Role KB backed)

    app = s.get(Application, sess.application_id)
    snap = (app.profile_snapshot if app and isinstance(app.profile_snapshot, dict) else {}) or {}
    prof = snap.get("profile") if isinstance(snap.get("profile"), dict) else snap  # parsed CandidateProfile
    if not prof and app is not None and app.candidate_id:
        from app.db.models import Candidate
        cand = s.get(Candidate, app.candidate_id)
        prof = dict(cand.profile or {}) if cand and isinstance(cand.profile, dict) else {}
    role_cfg = get_role(s, job_id)
    role = role_cfg.title if role_cfg else job_id
    years = prof.get("total_experience_years")
    try:
        years = float(years) if years is not None else None
    except (TypeError, ValueError):
        years = None
    skills = [str(x).strip() for x in (prof.get("technical_skills") or prof.get("skills") or []) if str(x).strip()]
    required = list(getattr(role_cfg, "mandatory_skills", None) or []) if role_cfg else []
    optional = list(getattr(role_cfg, "optional_skills", None) or []) if role_cfg else []
    projects = [p for p in (prof.get("projects") or []) if isinstance(p, dict) and (p.get("name") or p.get("description"))]
    jobs = [e for e in (prof.get("employment_history") or []) if isinstance(e, dict) and (e.get("title") or e.get("company"))]
    resume = ""
    if app is not None:
        doc = s.get(CandidateDocument, app.primary_document_id) if app.primary_document_id else None
        if doc is None or doc.application_id != app.id:
            doc = s.scalar(select(CandidateDocument).where(CandidateDocument.application_id == app.id,
                                                           CandidateDocument.is_primary_resume == True))  # noqa: E712
        resume = (doc.extracted_text or "")[:6000] if doc is not None else ""
    matched = [k for k in required + optional if any(k.lower() in x.lower() or x.lower() in k.lower() for x in skills)]
    return {
        "role": role, "years": years, "level": experience_level(years), "skills": skills,
        "required_skills": required, "optional_skills": optional, "matched_skills": matched,
        "focus_skills": list(dict.fromkeys(matched + skills + required))[:12],
        "projects": projects[:5], "jobs": jobs[:5], "education": prof.get("education") or [],
        "current_role": prof.get("current_role") or "",
        "responsibilities": list(getattr(role_cfg, "responsibilities", None) or [])[:6] if role_cfg else [],
        "resume_excerpt": resume,
    }


# ------------------------------------------------------------------------------------------- planning
def plan_counts(total: int) -> dict[str, int]:
    total = max(MIN_QUESTIONS, min(MAX_QUESTIONS, int(total or 18)))
    coding = 3 if total < 17 else 4
    verbal = 3 if total < 16 else 4
    rest = total - coding - verbal
    scenario = max(3, round(rest * 0.4))
    return {"VERBAL": verbal, "TECHNICAL": rest - scenario, "SCENARIO": scenario, "CODING": coding}


_MIX = {"JUNIOR": (0.45, 0.40, 0.15), "MID": (0.25, 0.50, 0.25), "SENIOR": (0.10, 0.45, 0.45)}


def difficulty_plan(level: str, n: int) -> list[str]:
    """Largest-remainder split of ``n`` questions over BASIC/INTERMEDIATE/ADVANCED, each tier at least once."""
    if n <= 0:
        return []
    w = _MIX.get(level, _MIX["MID"])
    raw = [x * n for x in w]
    counts = [int(x) for x in raw]
    for i in sorted(range(3), key=lambda i: raw[i] - counts[i], reverse=True)[: n - sum(counts)]:
        counts[i] += 1
    if n >= 3:
        for i in range(3):
            if counts[i] == 0:
                j = max(range(3), key=lambda k: counts[k])
                counts[j] -= 1
                counts[i] += 1
    out: list[str] = []
    for tier, c in zip(TIERS, counts):
        out += [tier] * c
    return out


def bank_category(q: InterviewQuestion) -> str:
    if (getattr(q, "question_mode", "VERBAL") or "VERBAL") == "CODING":
        return "CODING"
    cat = (q.question_type or q.competency or "").lower()
    if any(c in cat for c in _SCENARIO_CATS) or (q.bank_type or "") == "PRACTICAL":
        return "SCENARIO"
    return "TECHNICAL"


# ------------------------------------------------------------------------------------------- generators
def _verbal_templates(c: dict) -> list[tuple[str, str, str]]:
    role, skills = c["role"], c["focus_skills"]
    top = ", ".join(skills[:3]) or role
    out = [
        ("BASIC", "Introduce yourself and walk us through your professional background and how it prepares "
                  f"you for the {role} role.", "Communication - Introduction"),
    ]
    if c["jobs"]:
        j = c["jobs"][0]
        where = " at ".join(x for x in [j.get("title"), j.get("company")] if x)
        out.append(("INTERMEDIATE", f"In your role as {where}, what were your main responsibilities and which "
                                    "achievement are you most proud of? Explain your personal contribution.",
                    "Past Experience"))
    else:
        out.append(("INTERMEDIATE", "Describe the most significant responsibility you have held so far and what "
                                    "you personally delivered.", "Past Experience"))
    if c["projects"]:
        p = c["projects"][0]
        name = p.get("name") or "your main project"
        tech = ", ".join((p.get("technologies") or [])[:3])
        out.append(("INTERMEDIATE", f"Your resume mentions the project \"{name}\"{f' using {tech}' if tech else ''}. "
                                    "Explain the problem it solved, the architecture and the trade-offs you made.",
                    "Project-Based - Resume"))
    else:
        out.append(("INTERMEDIATE", f"Walk us through a project where you used {top}: the goal, your design "
                                    "choices and the outcome.", "Project-Based - Resume"))
    if skills:
        out.append(("BASIC", f"Explain the core concepts of {skills[0]} to a non-technical stakeholder and why it "
                             "matters for the business.", f"Conceptual Explanation - {skills[0]}"))
    out.append(("ADVANCED", "Tell us about a time you disagreed with a technical decision in your team. How did you "
                            "communicate your view and what was the result?", "Communication - Collaboration"))
    out.append(("BASIC", "How do you keep your technical skills current? Share something you learned recently and "
                         "how you applied it.", "Learning & Growth"))
    return out


def _resume_technical(c: dict) -> list[tuple[str, str, str]]:
    out = []
    for i, sk in enumerate(c["focus_skills"][:6]):
        tier = TIERS[min(2, i % 3)]
        if tier == "BASIC":
            txt = f"You list {sk} on your resume. Explain its key features and when you would choose it over alternatives."
        elif tier == "INTERMEDIATE":
            txt = (f"Describe how you used {sk} in a real project: the problem, the implementation details and the "
                   "pitfalls you had to avoid.")
        else:
            txt = (f"How would you tune and scale a {sk}-based component that has become a performance bottleneck in "
                   "production? Explain how you would measure and validate the improvement.")
        out.append((tier, txt, f"Resume Skill - {sk}"))
    return out


def _scenario_templates(c: dict) -> list[tuple[str, str, str]]:
    role, top = c["role"], (c["focus_skills"][:1] or ["the system"])[0]
    return [
        ("INTERMEDIATE", f"A critical {top} job you own fails in production at 2 AM and users are impacted. Walk us "
                         "through your troubleshooting steps, communication and the permanent fix.",
         "Real-Time Scenario - Production Issue"),
        ("ADVANCED", f"You are asked to design a solution for a new {role} requirement with tight deadlines and "
                     "changing scope. How do you decide the architecture and what do you deliberately leave out?",
         "Real-Time Scenario - Architecture"),
        ("BASIC", "Two stakeholders give you conflicting priorities for the same sprint. How do you decide what to "
                  "work on and how do you communicate it?", "Problem-Solving - Decision Making"),
        ("ADVANCED", "Data or results you delivered last week are reported as wrong. How do you investigate root cause, "
                     "correct the impact and prevent it from happening again?", "Problem-Solving - Root Cause"),
    ]


def _llm_questions(ctx, c: dict, counts: dict[str, int], diffs: dict[str, list[str]]) -> list[GenQuestion]:
    llm = getattr(ctx, "llm", None)
    if llm is None or not getattr(llm, "active", False):
        return []
    want = {k: v for k, v in counts.items() if k != "CODING"}
    brief = (
        f"ROLE: {c['role']}\nEXPERIENCE_YEARS: {c['years']}\nLEVEL: {c['level']}\n"
        f"REQUIRED_SKILLS: {', '.join(c['required_skills'])}\nCANDIDATE_SKILLS: {', '.join(c['skills'][:25])}\n"
        f"RESPONSIBILITIES: {'; '.join(c['responsibilities'])}\n"
        f"PROJECTS: {[{k: p.get(k) for k in ('name', 'description', 'technologies')} for p in c['projects']]}\n"
        f"EMPLOYMENT: {[{k: j.get(k) for k in ('title', 'company', 'start', 'end')} for j in c['jobs']]}\n"
        f"REQUESTED_COUNTS: {want}\nREQUESTED_DIFFICULTIES: { {k: diffs[k] for k in want} }\n"
        f"RESUME_EXCERPT:\n{c['resume_excerpt'][:5000]}"
    )
    try:
        out = llm.generate_structured("interview_questions_v1", brief, LLMQuestionSet)
    except Exception as e:  # never block the interview on the model
        log.warning("AI question generation failed (%s); deterministic fallback used", e)
        return []
    if out is None:
        log.info("AI question generation unavailable (%s); deterministic fallback used",
                 getattr(llm, "last_error", None) or "no output")
        return []
    from app.interview.common_bank import build_reference_answer
    res = []
    for q in out.questions:
        ref, kps = (q.reference_answer.strip(), [k.strip() for k in q.key_points if k.strip()])
        if not ref:
            ref, kps2 = build_reference_answer(q.question, skill=q.skill, role=c["role"])
            kps = kps or kps2
        res.append(GenQuestion(category=q.category, difficulty=q.difficulty, text=q.question.strip(),
                               reference_answer=ref, key_points=kps[:8] or [ref[:120]],
                               competency=f"{q.category.title()} - {q.skill or c['role']}", source="AI"))
    return res


def _pick(pool: list[GenQuestion], tier: str, seen: set[str]) -> GenQuestion | None:
    order = {"BASIC": ("BASIC", "INTERMEDIATE", "ADVANCED"), "INTERMEDIATE": ("INTERMEDIATE", "BASIC", "ADVANCED"),
             "ADVANCED": ("ADVANCED", "INTERMEDIATE", "BASIC")}[tier]
    for t in order:
        for q in pool:
            if q.difficulty == t and normalize(q.text) not in seen:
                return q
    return None


def build_question_set(ctx, s: Session, sess: InterviewSession, *, job_id: str,
                       total: int | None = None) -> list[GenQuestion]:
    """Return the ordered, de-duplicated 15-20 question set for the session (AI first, fallback top-up)."""
    from app.interview.common_bank import build_reference_answer, ensure_common_question_bank

    c = candidate_context(s, sess, job_id=job_id)
    counts = plan_counts(total or getattr(ctx.settings, "ai_question_count", 18))
    diffs = {k: difficulty_plan(c["level"], n) for k, n in counts.items()}
    rng = random.Random(f"ai-qset-{sess.id}")
    skills_l = [x.lower() for x in c["focus_skills"]]

    def skill_rank(text: str) -> int:
        t = text.lower()
        return -sum(1 for sk in skills_l if sk and sk in t)

    # ---- candidate pools per category
    pools: dict[str, list[GenQuestion]] = {k: [] for k in CATEGORIES}
    for q in _llm_questions(ctx, c, counts, diffs):
        pools[q.category].append(q)
    plan = ensure_common_question_bank(s, job_id=job_id, interview_round_id=sess.interview_round_id)
    bank = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id,
                                                          InterviewQuestion.is_active == True)).all())  # noqa: E712
    bank.sort(key=lambda q: (skill_rank(q.question_text + " " + " ".join(q.skills or [])), rng.random()))
    fallback: dict[str, list[GenQuestion]] = {k: [] for k in CATEGORIES}
    for tier, txt, comp in _verbal_templates(c):
        ref, kps = build_reference_answer(txt, skill=comp, role=c["role"])
        fallback["VERBAL"].append(GenQuestion("VERBAL", tier, txt, ref, kps, comp))
    for tier, txt, comp in _resume_technical(c):
        ref, kps = build_reference_answer(txt, skill=comp.split(" - ")[-1], role=c["role"])
        fallback["TECHNICAL"].append(GenQuestion("TECHNICAL", tier, txt, ref, kps, comp))
    for q in bank:
        cat = bank_category(q)
        fallback[cat].append(GenQuestion(
            cat, q.difficulty or "INTERMEDIATE", q.question_text, q.reference_answer or "",
            list(q.expected_key_points or []), q.competency or "general",
            coding_spec=getattr(q, "coding_spec", None) if cat == "CODING" else None,
            language=getattr(q, "programming_language", None) if cat == "CODING" else None,
            source="BANK", bank_question_id=q.id))
    for tier, txt, comp in _scenario_templates(c):
        ref, kps = build_reference_answer(txt, skill=comp, role=c["role"])
        fallback["SCENARIO"].append(GenQuestion("SCENARIO", tier, txt, ref, kps, comp))

    # ---- fill each category to its count, honouring the difficulty plan (AI first, then fallback)
    out: list[GenQuestion] = []
    seen: set[str] = set()
    for cat in CATEGORIES:
        picked: list[GenQuestion] = []
        for tier in diffs[cat]:
            q = _pick(pools[cat], tier, seen) or _pick(fallback[cat], tier, seen)
            if q is None:
                continue
            seen.add(normalize(q.text))
            picked.append(q)
        # interleave so the section starts easy and ramps up
        picked.sort(key=lambda q: TIERS.index(q.difficulty) if q.difficulty in TIERS else 1)
        out.extend(picked)
    if len(out) < MIN_QUESTIONS:  # tiny banks: top up from any remaining fallback question
        for cat in ("TECHNICAL", "SCENARIO", "VERBAL"):
            for q in fallback[cat]:
                if len(out) >= MIN_QUESTIONS:
                    break
                if normalize(q.text) not in seen:
                    seen.add(normalize(q.text))
                    out.append(q)
    return out


def persist_question_set(s: Session, sess: InterviewSession, questions: list[GenQuestion]) -> list[SessionQuestionSet]:
    rows = []
    for seq, q in enumerate(questions, start=1):
        is_coding = q.category == "CODING"
        qid = q.bank_question_id or f"GEN-{sess.id}-{seq}"
        row = SessionQuestionSet(
            interview_session_id=sess.id, application_id=sess.application_id,
            interview_round_id=sess.interview_round_id, sequence=seq,
            source_type=("CANDIDATE_AI" if q.source == "AI" else "CANDIDATE_RESUME" if q.source == "FALLBACK"
                         else "CANDIDATE_BANK"),
            question_id=qid[:64], question_text=q.text, difficulty=q.difficulty, competency=q.competency[:128],
            clarification_notes="Explain clearly with a practical example from your experience.",
            presented=False, reference_answer=q.reference_answer, expected_key_points=q.key_points,
            live_status="PENDING", recruiter_checked=False, question_mode="CODING" if is_coding else "VERBAL",
            programming_language=(q.language or "python") if is_coding else None,
            coding_spec=q.coding_spec if is_coding else None, is_selected=True, question_category=q.category,
        )
        s.add(row)
        rows.append(row)
    s.flush()
    return rows


def section_of(row: SessionQuestionSet) -> str:
    cat = (getattr(row, "question_category", None) or "").upper()
    if cat in CATEGORIES:
        return cat
    if (getattr(row, "question_mode", "VERBAL") or "VERBAL") == "CODING":
        return "CODING"
    comp = (row.competency or "").lower()
    if any(c in comp for c in _SCENARIO_CATS) or (row.source_type or "") == "COMMON_PRACTICAL":
        return "SCENARIO"
    if (row.source_type or "").startswith("CANDIDATE_SPECIFIC"):
        return "VERBAL"
    return "TECHNICAL"
