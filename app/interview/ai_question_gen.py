"""Candidate-specific, resume-driven interview question generation (Interview Workflow Improvements - Phase 3).

Replaces loading the whole static Common Question Bank into every live session. For each interview session:

1. ``candidate_context``  - role + required skills (Role KB / job), seniority from stated experience, the
                            candidate's skills, frameworks, tools, databases, employment, projects and education
                            (``Application.profile_snapshot``) and an excerpt of the primary resume text.
2. ``plan_counts``        - 15-20 questions (``AI_QUESTION_COUNT``, default 18) split over the 5 required
                            sections (Review Update Part 1 / Section 3): TECHNICAL, SCENARIO,
                            EXPERIENCE_PROJECT, CODING, PROBLEM_SOLVING. Legacy ``VERBAL`` rows of existing
                            sessions are shown under Experience / Project (``section_of``) - nothing is rewritten.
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

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Application, CandidateDocument, InterviewQuestion, InterviewSession, SessionQuestionSet
from app.logging_setup import get_logger

log = get_logger("interview.ai_questions")

# Review Update Part 1 / Section 3: the 5 required question sections, in display order.
CATEGORIES = ("TECHNICAL", "SCENARIO", "EXPERIENCE_PROJECT", "CODING", "PROBLEM_SOLVING")
CATEGORY_LABELS = {
    "TECHNICAL": "Section 1 – Technical Questions",
    "SCENARIO": "Section 2 – Scenario-Based Questions",
    "EXPERIENCE_PROJECT": "Section 3 – Previous Work Experience / Project-Based Questions",
    "CODING": "Section 4 – Coding Questions",
    "PROBLEM_SOLVING": "Section 5 – Problem-Solving Questions",
    # legacy sessions persisted before the 5-section layout (rendered under EXPERIENCE_PROJECT)
    "VERBAL": "Section 3 – Previous Work Experience / Project-Based Questions",
}
LEGACY_CATEGORY_MAP = {"VERBAL": "EXPERIENCE_PROJECT", "EXPERIENCE": "EXPERIENCE_PROJECT",
                       "PROJECT": "EXPERIENCE_PROJECT", "PROBLEM": "PROBLEM_SOLVING"}
AI_CATEGORIES = ("TECHNICAL", "SCENARIO", "EXPERIENCE_PROJECT", "PROBLEM_SOLVING")  # coding comes from the bank
TIERS = ("BASIC", "INTERMEDIATE", "ADVANCED")
MIN_QUESTIONS, MAX_QUESTIONS = 15, 20
_SCENARIO_CATS = {"real-time scenario", "problem-solving", "project-based"}
_PROBLEM_CATS = ("problem-solving", "problem solving", "debug", "troubleshoot", "optimi")
_PROJECT_CATS = ("project-based", "project based", "past experience", "experience", "introduction")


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


def normalize_category(value: str | None) -> str:
    v = re.sub(r"[^A-Z_]", "_", str(value or "").strip().upper()).strip("_")
    v = LEGACY_CATEGORY_MAP.get(v, v)
    if v.startswith("PROBLEM"):
        return "PROBLEM_SOLVING"
    if v.startswith(("EXPERIENCE", "PROJECT", "PREVIOUS", "WORK")):
        return "EXPERIENCE_PROJECT"
    if v.startswith("SCENARIO"):
        return "SCENARIO"
    return v if v in CATEGORIES else "TECHNICAL"


class LLMQuestion(BaseModel):
    category: Literal["TECHNICAL", "SCENARIO", "EXPERIENCE_PROJECT", "PROBLEM_SOLVING"]
    difficulty: Literal["BASIC", "INTERMEDIATE", "ADVANCED"]
    question: str = Field(min_length=12, max_length=600)
    reference_answer: str = Field(default="", max_length=2000)
    key_points: list[str] = Field(default_factory=list, max_length=8)
    skill: str = Field(default="", max_length=80)

    @field_validator("category", mode="before")
    @classmethod
    def _cat(cls, v):  # tolerate legacy / free-form section names from the model ("VERBAL", "Project-based")
        c = normalize_category(v)
        return "TECHNICAL" if c == "CODING" else c

    @field_validator("difficulty", mode="before")
    @classmethod
    def _diff(cls, v):
        d = str(v or "").strip().upper()
        return {"EASY": "BASIC", "MEDIUM": "INTERMEDIATE", "HARD": "ADVANCED"}.get(d, d)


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
    """Split 15-20 questions over the 5 sections; every section gets >= 3 (one per difficulty tier)."""
    total = max(MIN_QUESTIONS, min(MAX_QUESTIONS, int(total or 18)))
    coding = 3 if total < 17 else 4
    rest = total - coding
    base, extra = divmod(rest, 4)
    out = {c: base for c in AI_CATEGORIES}
    for c in ("TECHNICAL", "SCENARIO", "PROBLEM_SOLVING", "EXPERIENCE_PROJECT")[:extra]:
        out[c] += 1
    out["CODING"] = coding
    return {c: out[c] for c in CATEGORIES}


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
    cat = f"{q.question_type or ''} {q.competency or ''}".lower()
    if any(c in cat for c in _PROBLEM_CATS):
        return "PROBLEM_SOLVING"
    if any(c in cat for c in ("project-based", "project based", "past experience")):
        return "EXPERIENCE_PROJECT"
    if any(c in cat for c in _SCENARIO_CATS) or (q.bank_type or "") == "PRACTICAL":
        return "SCENARIO"
    return "TECHNICAL"


# ------------------------------------------------------------------------------------------- generators
# Simple English, strong technical depth (Review Update Part 1 / Sections 3.4-3.6). Every fallback question carries a
# step-by-step expected answer: the approach, why it is correct, and the key concepts the recruiter should hear.
Template = tuple[str, str, str, str, list[str]]   # (tier, question, competency, expected answer, key points)


def _expected(steps: list[str], why: str, concepts: list[str], example: str = "") -> tuple[str, list[str]]:
    lines = [f"Step {i}: {s}" for i, s in enumerate(steps, start=1)]
    if example:
        lines.append(f"Example: {example}")
    lines.append(f"Why this is correct: {why}")
    lines.append("Key concepts: " + ", ".join(concepts))
    return "\n".join(lines), [s.split(" – ")[0][:140] for s in steps][:6]


def _t(tier: str, text: str, comp: str, steps: list[str], why: str, concepts: list[str],
       example: str = "") -> Template:
    ref, kps = _expected(steps, why, concepts, example)
    return tier, text, comp, ref, kps


FIVE_PARTS = ("Please explain: (1) what the project was, (2) your own responsibilities, (3) the technical "
              "challenges you faced, (4) how you solved them, and (5) the final outcome.")


def _project_expected(context: str) -> tuple[list[str], str, list[str]]:
    steps = [
        f"Project – a clear one-line summary of {context}: the business goal, the users and the size of the system",
        "Responsibilities – what the candidate personally owned (design, modules, data, deployment), not only "
        "what the team did ('I' vs 'we')",
        "Challenges – one or two concrete technical problems (performance, data quality, scale, integration, "
        "deadlines) with real details",
        "Solution – the options considered, the approach chosen and why, and the tools or code used to fix it",
        "Outcome – a measurable result (time saved, speed-up, error rate, users served) and what was learned",
    ]
    why = ("A strong answer is specific and consistent: real names, numbers and trade-offs show hands-on ownership. "
           "Vague answers with only 'we' and no technical detail suggest limited personal contribution.")
    return steps, why, ["ownership", "technical depth", "trade-offs", "measurable impact"]


def _experience_templates(c: dict) -> list[Template]:
    role, skills = c["role"], c["focus_skills"]
    top = ", ".join(skills[:3]) or role
    out: list[Template] = []
    steps, why, concepts = _project_expected("the most recent project")
    out.append(_t("BASIC", f"Tell us about the most recent project you worked on. {FIVE_PARTS}",
                  "Project-Based - Recent Project", steps, why, concepts))
    if c["jobs"]:
        j = c["jobs"][0]
        where = " at ".join(x for x in [j.get("title"), j.get("company")] if x)
        steps, why, concepts = _project_expected(f"a key project in the {where} role")
        out.append(_t("INTERMEDIATE", f"In your role as {where}, pick the most important project you delivered. "
                      f"{FIVE_PARTS}", "Past Experience - Previous Role", steps, why, concepts))
    if len(c["jobs"]) > 1:
        j = c["jobs"][1]
        where = " at ".join(x for x in [j.get("title"), j.get("company")] if x)
        steps, why, concepts = _project_expected(f"work done as {where}")
        out.append(_t("INTERMEDIATE", f"Before your current job you worked as {where}. Describe one piece of work "
                      f"from that role that you are proud of. {FIVE_PARTS}", "Past Experience - Earlier Role",
                      steps, why, concepts))
    if c["projects"]:
        p = c["projects"][0]
        name = p.get("name") or "your main project"
        tech = ", ".join((p.get("technologies") or [])[:3])
        steps, why, concepts = _project_expected(f"the project \"{name}\"")
        out.append(_t("INTERMEDIATE", f"Your resume mentions the project \"{name}\""
                      f"{f' built with {tech}' if tech else ''}. {FIVE_PARTS}", "Project-Based - Resume Project",
                      steps, why, concepts))
    steps, why, concepts = _project_expected(f"a project that used {top}")
    out.append(_t("INTERMEDIATE", f"Walk us through a real project where you used {top}. {FIVE_PARTS}",
                  "Project-Based - Core Stack", steps, why, concepts))
    steps, why, concepts = _project_expected("the hardest technical problem in a past project")
    steps[3] = ("Solution – at least two options that were considered, the trade-offs (cost, risk, time, "
                "performance) and why the final choice was right for that situation")
    out.append(_t("ADVANCED", "Tell us about the hardest technical decision you made in a past project, where more "
                  f"than one solution was possible. {FIVE_PARTS} Also explain what you would do differently today.",
                  "Project-Based - Technical Decision", steps, why, concepts + ["design decisions"]))
    steps, why, concepts = _project_expected("a system the candidate helped scale or improve")
    out.append(_t("ADVANCED", "Describe a time a system you worked on had to handle much more data or many more users "
                  f"than it was built for. {FIVE_PARTS}", "Project-Based - Scaling", steps, why,
                  concepts + ["scalability", "monitoring"]))
    return out


def _resume_technical(c: dict) -> list[Template]:
    out: list[Template] = []
    for i, sk in enumerate(c["focus_skills"][:6]):
        tier = TIERS[min(2, i % 3)]
        if tier == "BASIC":
            out.append(_t(tier, f"What is {sk}, and what kind of problems do you use it for in your work? Give one "
                          "simple example.", f"Resume Skill - {sk}",
                          [f"Explain in one or two sentences what {sk} is and its main purpose",
                           "Name the typical problems it solves and when it is the right choice",
                           "Give one concrete example from real work (input, what was done, result)",
                           "Mention one limitation or a case where another tool is better"],
                          f"It shows real understanding of {sk}, not just knowing the name: purpose, use-case and "
                          "limits.", [f"core purpose of {sk}", "typical use case", "limitations / alternatives"]))
        elif tier == "INTERMEDIATE":
            out.append(_t(tier, f"Think of a real feature you built with {sk}. How did you set it up, and which "
                          "common mistakes did you have to avoid?", f"Resume Skill - {sk}",
                          ["Describe the feature and why it was needed",
                           f"Explain the setup and the main {sk} building blocks used, step by step",
                           "Name two or three common mistakes (wrong defaults, missing error handling, poor "
                           "structure, untested edge cases) and how they were avoided",
                           "Explain how the result was tested and verified"],
                          "Practical implementation detail plus awareness of pitfalls separates hands-on users "
                          "from people who only read about the tool.",
                          ["practical implementation", "best practices", "testing and validation"]))
        else:
            out.append(_t(tier, f"A part of your system built with {sk} has become slow as data and users grew. How "
                          "would you find the cause and make it faster? How would you prove it is fixed?",
                          f"Resume Skill - {sk}",
                          ["Measure first – collect a baseline (response time, throughput, resource usage) from "
                           "logs, metrics or a profiler",
                           "Find the real bottleneck – slow query, heavy loop, network call, memory or locking – "
                           "instead of guessing",
                           "Fix the biggest cost first – e.g. indexing, caching, batching, pagination, async work or "
                           "a better algorithm",
                           "Re-run the same measurement or a load test and compare with the baseline",
                           "Roll out safely and keep monitoring – have a rollback plan"],
                          "Performance work must be driven by measurement; fixing the largest bottleneck gives the "
                          "biggest gain and the before/after comparison proves the improvement.",
                          ["profiling", "bottleneck analysis", "caching / indexing", "load testing", "monitoring"]))
    return out


def _scenario_templates(c: dict) -> list[Template]:
    role, top = c["role"], (c["focus_skills"][:1] or ["data"])[0]
    return [
        _t("BASIC", "A user reports that a page in your application shows wrong totals, but only for some customers. "
           "What would you check first, and how would you confirm the fix?", "Real-Time Scenario - Wrong Data",
           ["Reproduce the problem with one affected customer and one unaffected customer",
            "Compare their data and the code path – filters, joins, rounding, time zones, null values",
            "Find the exact rule or query that produces the wrong total",
            "Fix it, add a test for that case, and re-check the affected customers",
            "Tell the users what was wrong and whether old reports need correcting"],
           "Comparing a failing case with a working case quickly narrows the cause; a test stops it coming back.",
           ["reproduce first", "root cause", "edge cases (nulls, time zones)", "regression test"]),
        _t("INTERMEDIATE", "Imagine your application is taking too much time to load customer records from a "
           "database. What steps would you take to find the problem and improve the query performance?",
           "Real-Time Scenario - Slow Database Query",
           ["Measure – find the slow query using logs, the slow-query log or an APM tool, and note its time",
            "Run EXPLAIN / EXPLAIN ANALYZE to see the query plan – look for full table scans and large sorts",
            "Add or fix indexes on the columns used in WHERE, JOIN and ORDER BY – select only needed columns",
            "Reduce work – pagination, avoid N+1 queries, cache frequent reads, archive old data if needed",
            "Re-measure with realistic data and confirm the improvement in production monitoring"],
           "The query plan shows exactly where time is spent; indexes and less data scanned give the biggest gains, "
           "and re-measuring proves the fix.",
           ["EXPLAIN / query plan", "indexing", "N+1 queries", "pagination", "caching"],
           example="A customer list query scanning 5 million rows drops from 8 s to 40 ms after adding an index on "
                   "(customer_status, created_at) and returning 50 rows per page."),
        _t("ADVANCED", f"A {top} job that runs every night failed at 2 AM and the morning reports are empty. Walk us "
           "through how you would handle it: the immediate fix, finding the root cause, and stopping it from "
           "happening again.", "Real-Time Scenario - Production Incident",
           ["Restore service first – inform stakeholders, re-run the job safely or serve the last good data",
            "Collect evidence – job logs, error messages, recent deployments, data or schema changes",
            "Find the root cause – e.g. bad input data, timeout, expired credentials, disk full",
            "Make a permanent fix and make the job safe to re-run (idempotent) with validation checks",
            "Add alerts and monitoring so the team knows before users do – write a short post-mortem"],
           "It balances quick recovery with a lasting fix; idempotent re-runs and alerting prevent repeat incidents.",
           ["incident response", "root cause analysis", "idempotency", "monitoring and alerting"]),
        _t("ADVANCED", f"Your team must launch a new {role} feature in two weeks, but the requirements keep changing. "
           "How would you design the solution so it is easy to change later? What would you leave out of the "
           "first version?", "Real-Time Scenario - Architecture Decision",
           ["Agree on the smallest version that delivers real value (MVP) and list what is out of scope",
            "Keep the design modular – clear interfaces, configuration instead of hard-coded rules",
            "Choose proven, simple technology over new tools under a short deadline",
            "Add tests around the core logic so changes are safe",
            "Plan the follow-up work and explain the trade-offs to stakeholders"],
           "Small scope plus modular design keeps delivery on time while leaving room for changing requirements.",
           ["MVP scoping", "modular design", "trade-offs", "stakeholder communication"]),
        _t("INTERMEDIATE", "Two important stakeholders give you different priorities for the same week. How do you "
           "decide what to work on, and how do you explain the decision?", "Real-Time Scenario - Prioritisation",
           ["Understand the impact and deadline of each request",
            "Check with the manager or product owner on business priority",
            "Agree on an order and give a realistic timeline to both people",
            "Share progress early so nobody is surprised"],
           "Decisions based on impact and agreed priorities, communicated openly, keep trust with both sides.",
           ["impact-based prioritisation", "communication", "expectation setting"]),
    ]


def _problem_solving_templates(c: dict) -> list[Template]:
    top = (c["focus_skills"][:1] or ["your main language"])[0]
    return [
        _t("BASIC", "Your code works on your machine but fails on the test server. What steps would you take to find "
           "the reason?", "Problem-Solving - Environment Difference",
           ["Read the exact error message and logs on the test server",
            "Compare the environments – versions, configuration, environment variables, file paths, permissions",
            "Reproduce the server setup locally (e.g. same container image) or add more logging on the server",
            "Fix the difference and make the setup repeatable – pinned versions, config in code"],
           "Most 'works on my machine' bugs come from environment differences; comparing them systematically finds "
           "the cause quickly.", ["logs", "environment parity", "configuration management"]),
        _t("BASIC", "You are given a large log file and must find which user caused the most errors today. How would "
           "you solve this quickly, and how would you check your answer?", "Problem-Solving - Data Handling",
           ["Filter only today's ERROR lines first so the data gets smaller",
            "Extract the user id from each line (split, regex or a log tool)",
            "Count errors per user with a dictionary / GROUP BY and pick the highest",
            "Check the result by spot-checking a few lines for that user and the total count"],
           "Filtering early and counting with a hash map is simple and runs in linear time even for big files.",
           ["filtering", "hash map counting", "O(n) processing", "validation"]),
        _t("INTERMEDIATE", "An API in your application becomes very slow only during peak hours. How would you find "
           "where the time is spent, and what fixes would you try?", "Problem-Solving - Peak Load Performance",
           ["Use monitoring / tracing to see which endpoint and which step is slow at peak time",
            "Check shared resources – database connections, locks, CPU, memory, external API limits",
            "Fix the main cause – connection pooling, caching, query optimisation, rate limiting or scaling out",
            "Load-test with peak-like traffic to confirm the fix"],
           "Problems that appear only under load usually come from shared, limited resources; tracing shows which.",
           ["tracing", "connection pools", "caching", "horizontal scaling", "load testing"]),
        _t("INTERMEDIATE", f"There is a bug in your {top} work that crashes or breaks the output once every few days, "
           "and you cannot reproduce it easily. How would you track it down?", "Problem-Solving - Intermittent Bug",
           ["Collect more evidence – full error traces, input details and timing around each failure",
            "Look for a pattern – time of day, specific input, high load, two things running at once",
            "Write a test or script that replays the suspicious input or load to reproduce it",
            "Fix the root cause and keep the test so it never returns"],
           "Intermittent bugs need data and patterns, not guesses; turning them into a reproducible test is the key.",
           ["logging", "pattern analysis", "reproduction", "race conditions"]),
        _t("ADVANCED", "The memory usage of your service keeps growing until it restarts every night. How would you "
           "find the leak and fix it safely in production?", "Problem-Solving - Memory Leak",
           ["Confirm the trend with memory metrics and note what increases with it (requests, jobs)",
            "Take heap snapshots / memory profiles at two points in time and compare the growing objects",
            "Find who keeps references – caches without limits, global lists, unclosed connections or files",
            "Fix it (bounded cache, close resources, weak references) and test under load",
            "Deploy gradually and watch the memory graph flatten"],
           "Comparing snapshots shows exactly which objects grow; bounded caches and closing resources remove the "
           "leak.", ["heap profiling", "object references", "bounded caches", "resource cleanup"]),
        _t("ADVANCED", "Two parts of your system update the same record at the same time and the data sometimes ends "
           "up wrong. How would you detect this problem and design a fix?", "Problem-Solving - Concurrency",
           ["Detect it with logs / audit history showing two writes close together on the same record",
            "Explain the race condition – both read the old value and the last write wins",
            "Fix with transactions and row locks, optimistic locking (version column) or atomic updates",
            "Add a test that runs the updates in parallel to prove the fix"],
           "Concurrency bugs come from read-modify-write races; locking or versioning makes updates safe.",
           ["race condition", "transactions", "optimistic locking", "atomic operations"]),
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
        res.append(GenQuestion(category=normalize_category(q.category), difficulty=q.difficulty,
                               text=q.question.strip(),
                               reference_answer=ref, key_points=kps[:8] or [ref[:120]],
                               competency=(f"{CATEGORY_LABELS[normalize_category(q.category)].split(' – ')[-1]}"
                                           f" - {q.skill or c['role']}")[:128], source="AI"))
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
    for tier, txt, comp, ref, kps in _experience_templates(c):
        fallback["EXPERIENCE_PROJECT"].append(GenQuestion("EXPERIENCE_PROJECT", tier, txt, ref, kps, comp))
    for tier, txt, comp, ref, kps in _resume_technical(c):
        fallback["TECHNICAL"].append(GenQuestion("TECHNICAL", tier, txt, ref, kps, comp))
    for q in bank:
        cat = bank_category(q)
        fallback[cat].append(GenQuestion(
            cat, q.difficulty or "INTERMEDIATE", q.question_text, q.reference_answer or "",
            list(q.expected_key_points or []), q.competency or "general",
            coding_spec=getattr(q, "coding_spec", None) if cat == "CODING" else None,
            language=getattr(q, "programming_language", None) if cat == "CODING" else None,
            source="BANK", bank_question_id=q.id))
    for tier, txt, comp, ref, kps in _scenario_templates(c):
        fallback["SCENARIO"].append(GenQuestion("SCENARIO", tier, txt, ref, kps, comp))
    for tier, txt, comp, ref, kps in _problem_solving_templates(c):
        fallback["PROBLEM_SOLVING"].append(GenQuestion("PROBLEM_SOLVING", tier, txt, ref, kps, comp))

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
        for cat in ("TECHNICAL", "SCENARIO", "PROBLEM_SOLVING", "EXPERIENCE_PROJECT"):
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
    """One of the 5 sections for any row - new, legacy (VERBAL) or Common Question Bank (no category)."""
    if (getattr(row, "question_mode", "VERBAL") or "VERBAL") == "CODING":
        return "CODING"
    cat = (getattr(row, "question_category", None) or "").upper()
    if cat in CATEGORIES:
        return cat
    if cat in LEGACY_CATEGORY_MAP:
        return LEGACY_CATEGORY_MAP[cat]
    comp = (row.competency or "").lower()
    if any(c in comp for c in _PROBLEM_CATS):
        return "PROBLEM_SOLVING"
    if any(c in comp for c in _PROJECT_CATS) or (row.source_type or "").startswith(("CANDIDATE_SPECIFIC",
                                                                                   "RECRUITER_CUSTOM")):
        return "EXPERIENCE_PROJECT"
    if any(c in comp for c in _SCENARIO_CATS) or (row.source_type or "") == "COMMON_PRACTICAL":
        return "SCENARIO"
    return "TECHNICAL"
