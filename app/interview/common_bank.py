"""Common Question Bank: one unified, knowledge-base-backed question bank per job role.

Additive layer on top of ``app.interview.question_bank``:

* The existing Set A / Set B generation, approval, versioning and admin CRUD are reused unchanged.
* ``ensure_common_question_bank`` merges the role's active Set A + Set B questions (deduplicated by
  normalised prompt text) into a single ``IQP-{job_id}-COMMON-V1`` plan (``question_set = "COMMON"``)
  and guarantees every question carries a ``reference_answer`` + ``expected_key_points``.
* ``prepare_live_session_questions`` selects a shuffled, balanced, duplicate-free per-session list
  for the live (recruiter-led) Jitsi interview, combining role fundamentals, practical scenarios and a
  candidate-resume tailored question. Legacy tables (``session_question_sets``,
  ``candidate_question_set_selections``) are kept and reused, never dropped.
"""
from __future__ import annotations

import random
import re

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    Application,
    InterviewAnswer,
    InterviewQuestion,
    InterviewQuestionPlan,
    InterviewSession,
    SessionQuestionSet,
)
from app.interview.enhanced_bank import (
    DIFFICULTIES,
    QUESTION_CATEGORIES,
    generate_role_matrix_questions,
)
from app.interview.question_bank import ensure_role_question_bank
from app.interview.realistic_qa import get_realistic_coding_for_role, get_realistic_questions_for_role
from app.services.role_kb import get_role_kb as get_role

COMMON_SET = "COMMON"

_SET_PREFIX = re.compile(r"^\s*\[set\s+[ab]\]\s*", re.IGNORECASE)


def strip_set_prefix(text: str) -> str:
    return _SET_PREFIX.sub("", text or "").strip()


def normalize_prompt(text: str) -> str:
    """Normalised prompt used for de-duplicating Set A / Set B questions."""
    t = strip_set_prefix(text).lower()
    t = re.sub(r"[^a-z0-9#+ ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# --------------------------------------------------------------------------- knowledge-base reference answers
# Each rule: (pattern on the question text, key points). Key points may use {skill} and {role}.
_KB_RULES: list[tuple[str, list[str]]] = [
    (r"optimi|performance|bottleneck|tail-latency|40 minutes|benchmark|throughput",
     ["profile and measure first to locate the real bottleneck with metrics or a profiler",
      "optimise the hot path using better algorithms, indexing, caching, batching or partitioning",
      "validate the improvement with benchmarks and monitor for regressions"]),
    (r"\btest|mock|ci\b|edge case",
     ["write automated unit tests for individual functions and components",
      "add integration tests that exercise real boundaries such as databases or APIs",
      "mock or stub external dependencies and cover edge cases and failure paths",
      "run the tests automatically in a CI pipeline on every change"]),
    (r"secur|injection|privilege|least-privilege|pii|compliance|audit",
     ["validate and sanitise inputs and use parameterised queries to prevent injection",
      "apply least-privilege access control and manage secrets securely",
      "keep audit logs and redact or encrypt sensitive personal data",
      "verify fixes with security testing, code review and monitoring"]),
    (r"idempot|retr|timeout|duplicate|network blip|intermittent",
     ["make operations idempotent using unique keys or deduplication",
      "retry transient failures with exponential backoff and jitter",
      "set timeouts and circuit breakers to avoid cascading failures",
      "log and alert on failures and route poison messages to a dead-letter queue"]),
    (r"monitor|logging|health|alert|observab|metrics|stale",
     ["track key metrics such as latency, error rate and throughput",
      "emit structured logs with correlation ids for tracing",
      "expose health checks and build dashboards",
      "configure alerts with sensible thresholds and runbooks"]),
    (r"migrat|zero-downtime|rollback|rollout|cutover",
     ["plan a phased rollout with backward compatible changes",
      "back up and validate data before and after the migration",
      "keep a tested rollback strategy",
      "monitor closely during cutover and communicate with stakeholders"]),
    (r"concurren|race|lock|consisten|memory management",
     ["identify shared mutable state and critical sections",
      "use locks, transactions or atomic operations to guarantee consistency",
      "prefer immutable data or message passing to reduce contention",
      "reproduce issues with stress tests and add regression tests"]),
    (r"version control|reproducib|dependency|packag",
     ["use git with branches, pull requests and code review",
      "pin dependency versions and use isolated environments",
      "automate builds so results are reproducible across machines"]),
    (r"config|secret|environment parity|dev, test",
     ["externalise configuration from code using environment variables or config files",
      "store secrets in a secrets manager, never in source control",
      "keep dev, test and production environments consistent using infrastructure as code"]),
    (r"architect|fault-tolerant|high-availability|failover|multi-region|decompose|monolith|modular",
     ["define clear component boundaries and responsibilities",
      "design for failure with redundancy, replication and graceful degradation",
      "use asynchronous communication or queues to decouple services",
      "add observability and plan capacity for scale"]),
    (r"trade-off|compare|approaches|patterns|disagree",
     ["compare options against explicit criteria such as performance, maintainability and cost",
      "explain the pros and cons of each approach",
      "justify the choice with the specific requirements of the {role} context"]),
    (r"memory|leak|skew|large inputs",
     ["measure memory usage with profiling tools to locate the leak or skew",
      "process data in streams, chunks or generators instead of loading everything",
      "release resources and rebalance partitions where data is skewed"]),
    (r"diagnos|triage|unexpected|root cause|fails in ci|inherit|undocumented|first three",
     ["reproduce the problem and confirm its scope",
      "inspect inputs, logs and recent changes to isolate the cause",
      "fix the root cause and add a regression test",
      "communicate findings and document the resolution"]),
    (r"validat|missing or malformed|error reporting|handle errors|inputs",
     ["validate inputs against an expected schema or type",
      "handle missing or malformed values explicitly with defaults or rejection",
      "return clear error messages and log the failures",
      "quarantine bad records instead of failing the whole process"]),
    (r"cost|compute",
     ["measure where cost is spent before optimising",
      "right-size resources and use autoscaling or spot capacity",
      "optimise storage and data processing to reduce waste",
      "track SLA metrics to ensure performance is not degraded"]),
    (r"compatib|schema or api",
     ["prefer additive, backward compatible changes",
      "version APIs and schemas explicitly",
      "deprecate old fields gradually and use contract tests with consumers"]),
    (r"deadline|scope|stakeholder|product asks",
     ["clarify requirements and acceptance criteria with stakeholders",
      "prioritise a minimal safe scope and communicate trade-offs",
      "protect existing consumers with tests and feature flags"]),
    (r"index|cach|partition",
     ["indexes speed up lookups at the cost of slower writes and extra storage",
      "caching keeps frequently used results close to reduce repeated work",
      "partitioning splits large data so queries scan less data and run in parallel"]),
    (r"synchronous|asynchronous|batch|streaming",
     ["synchronous work blocks until completion while asynchronous work continues without waiting",
      "batch processing handles large volumes periodically while streaming processes events continuously",
      "choose based on latency requirements, volume and complexity"]),
    (r"core purpose|key concepts|fundamental|data types|structures|maintainable|readable",
     ["explain the core purpose and key concepts of {skill}",
      "describe the common data types, structures or building blocks used",
      "give a practical example from a {role} workflow",
      "mention best practices for readability and maintainability"]),
    (r"project|background|challenging problem|design choices",
     ["describe the project context and the specific problem",
      "explain the candidate's own role and the approach taken",
      "justify the design choices and trade-offs",
      "share the measurable outcome and lessons learned"]),
]

_GENERIC_POINTS = [
    "explain the core concept of {skill} clearly and accurately",
    "give a concrete practical example relevant to a {role}",
    "discuss trade-offs, risks or limitations",
    "describe how the result is verified or monitored",
]


def _is_legacy_generic(question_text: str, reference_answer: str | None) -> bool:
    qt = question_text or ""
    ra = reference_answer or ""
    return (
        "Explain the core purpose and key concepts of" in qt
        or "(Topic #" in qt
        or "(Case #" in qt
        or qt.startswith("[Set ")
        or ra.startswith("A strong answer for a ")
    )


def build_reference_answer(question_text: str, *, skill: str = "", role: str = "") -> tuple[str, list[str]]:
    """Build a natural, descriptive knowledge-base reference answer + key points for a question."""
    norm_q = normalize_prompt(question_text)
    for item in get_realistic_questions_for_role(role or ""):
        if normalize_prompt(item.question) == norm_q:
            return item.answer, list(item.key_points)

    q = (question_text or "").lower()
    sk = skill or "the relevant technology"
    rl = role or "this role"
    points: list[str] = []
    for pattern, kps in _KB_RULES:
        if re.search(pattern, q):
            for kp in kps:
                txt = kp.format(skill=sk, role=rl)
                if txt not in points:
                    points.append(txt)
        if len(points) >= 4:
            break
    if not points:
        points = [
            f"explain the core concept behind {sk} in plain terms",
            f"describe how it works step by step in a {rl} project",
            "give a concrete real-world example and how you verify the result",
        ]
    points = points[:4]
    answer = (
        f"In a practical {rl} context using {sk}, start by addressing the core requirement directly: "
        + f"{points[0]}. "
        + (f"Next, {points[1]}, and {points[2]}. " if len(points) >= 3 else "")
        + (f"Finally, {points[-1]} to confirm the solution works reliably in production." if len(points) >= 2 else "")
    )
    return answer.strip(), points


def derive_question_category(q: InterviewQuestion) -> str:
    rub = q.rubric if isinstance(q.rubric, dict) else {}
    cat = rub.get("question_category")
    if cat in QUESTION_CATEGORIES:
        return cat
    qt = (q.question_type or "").lower()
    if q.question_mode == "CODING" or "coding" in qt or "sql" in qt or "python" in qt:
        return "Coding / Practical"
    if "verbal" in qt or "communicat" in qt or "behav" in qt:
        return "Verbal / Communication"
    if "scenario" in qt or q.bank_type == "PRACTICAL":
        return "Scenario-Based"
    if "problem" in qt:
        return "Problem Solving"
    if "industry" in qt or "real-time" in qt:
        return "Real-Time Industry Scenarios"
    if "role" in qt:
        return "Role-Specific Knowledge"
    return "Technical"


def _ensure_reference(q: InterviewQuestion, *, role: str) -> None:
    if not q.reference_answer or not q.expected_key_points:
        skill = (q.skills or [""])[0] if isinstance(q.skills, list) and q.skills else ""
        ans, kps = build_reference_answer(q.question_text, skill=skill, role=role)
        if not q.reference_answer:
            q.reference_answer = ans
        if not q.expected_key_points:
            q.expected_key_points = kps
    rub = dict(q.rubric) if isinstance(q.rubric, dict) else {}
    changed = False
    if "question_category" not in rub or rub["question_category"] not in QUESTION_CATEGORIES:
        rub["question_category"] = derive_question_category(q)
        changed = True
    if not rub.get("detailed_explanation") and q.reference_answer:
        rub["detailed_explanation"] = q.reference_answer
        changed = True
    if not rub.get("evaluation_criteria"):
        pts = q.expected_key_points or []
        rub["evaluation_criteria"] = "; ".join(str(x) for x in pts[:3]) if pts else "Evaluates technical accuracy, clarity, and practical understanding."
        changed = True
    if not rub.get("sample_answer") and q.reference_answer:
        rub["sample_answer"] = q.reference_answer
        changed = True
    if changed:
        q.rubric = rub


# --------------------------------------------------------------------------- common bank
def ensure_common_question_bank(
    s: Session, *, job_id: str, interview_round_id: str | None = None
) -> InterviewQuestionPlan:
    """Create / sync the single Common Question Bank for a job role with realistic Q&As (idempotent)."""
    role_cfg = get_role(s, job_id)
    role_title = role_cfg.title if role_cfg else job_id
    skills = list(role_cfg.mandatory_skills or []) + list(role_cfg.optional_skills or []) if role_cfg else []
    exp_level = role_cfg.experience_level if role_cfg else "Mid-Level"
    realistic = get_realistic_questions_for_role(role_title, skills=skills, exp_level=exp_level)

    plan_id = f"IQP-{job_id}-{COMMON_SET}-V1"
    common = s.get(InterviewQuestionPlan, plan_id)
    if common is None:
        common = InterviewQuestionPlan(
            id=plan_id,
            job_id=job_id,
            question_set=COMMON_SET,
            interview_round_id=interview_round_id,
            version=1,
            approval_status="APPROVED",
            title=f"{role_title} – Common Question Bank",
            has_coding_assessment=True,
        )
        s.add(common)
        s.flush()

    existing = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == common.id)).all())
    # Upgrade legacy generic template questions if present, while preserving custom admin-added questions.
    if existing and any(_is_legacy_generic(q.question_text, q.reference_answer) for q in existing):
        for q in list(existing):
            if _is_legacy_generic(q.question_text, q.reference_answer):
                s.delete(q)
                existing.remove(q)
        common.version += 1
        s.flush()

    seen = {normalize_prompt(q.question_text) for q in existing}
    seq = max((q.sequence for q in existing), default=0)
    for item in realistic:
        key = normalize_prompt(item.question)
        if not key or key in seen:
            continue
        seen.add(key)
        seq += 1
        q = InterviewQuestion(
            id=f"IQ-{job_id}-CMN-{seq}"[:64],
            plan_id=common.id,
            sequence=seq,
            question_text=item.question,
            spoken_form=item.question,
            competency=f"{item.category} - {item.skill}",
            question_type=item.category,
            expected_duration_seconds=120,
            clarification_notes="Explain clearly with a practical example from your experience.",
            mandatory=False,
            rubric={"depth": "0-5", "clarity": "0-5"},
            language="en",
            bank_type=item.bank_type,
            difficulty=item.difficulty,
            skills=[item.skill],
            is_active=True,
            version=common.version,
            reference_answer=item.answer,
            expected_key_points=list(item.key_points),
            question_mode="VERBAL",
        )
        s.add(q)
        existing.append(q)

    for citem in get_realistic_coding_for_role(role_title, skills=skills):
        key = normalize_prompt(citem.question)
        if not key or key in seen:
            continue
        seen.add(key)
        seq += 1
        spec = {
            "title": citem.title,
            "expected_input": citem.expected_input,
            "expected_output": citem.expected_output,
            "constraints": citem.constraints,
            "supported_languages": list(citem.supported_languages),
            "starter_code": citem.starter_code,
            "reference_code": citem.reference_code,
            "explanation": citem.explanation,
            "test_cases": list(citem.test_cases),
            "edge_cases": list(citem.edge_cases),
            "evaluation_criteria": list(citem.evaluation_criteria),
        }
        q = InterviewQuestion(
            id=f"IQ-{job_id}-COD-{seq}"[:64],
            plan_id=common.id,
            sequence=seq,
            question_text=citem.question,
            spoken_form=citem.question,
            competency=f"{citem.category} - {citem.skill}",
            question_type=citem.category,
            expected_duration_seconds=300,
            clarification_notes=citem.constraints,
            mandatory=False,
            rubric={"correctness": "0-5", "efficiency": "0-5"},
            language="en",
            bank_type="PRACTICAL",
            difficulty=citem.difficulty,
            skills=[citem.skill],
            is_active=True,
            version=common.version,
            reference_answer=citem.explanation,
            expected_key_points=list(citem.evaluation_criteria),
            question_mode="CODING",
            programming_language=citem.default_language,
            coding_spec=spec,
        )
        s.add(q)
        existing.append(q)

    for eqa in generate_role_matrix_questions(role_title, skills=skills):
        key = normalize_prompt(eqa.question)
        if not key or key in seen:
            continue
        seen.add(key)
        seq += 1
        q = InterviewQuestion(
            id=f"IQ-{job_id}-ENH-{seq}"[:64],
            plan_id=common.id,
            sequence=seq,
            question_text=eqa.question,
            spoken_form=eqa.question,
            competency=eqa.competency,
            question_type=eqa.category,
            expected_duration_seconds=180,
            clarification_notes=eqa.detailed_explanation,
            mandatory=False,
            rubric={
                "question_category": eqa.category,
                "detailed_explanation": eqa.detailed_explanation,
                "evaluation_criteria": eqa.evaluation_criteria,
                "sample_answer": eqa.sample_answer,
            },
            language="en",
            bank_type=eqa.bank_type,
            difficulty=eqa.difficulty,
            skills=list(eqa.skills),
            is_active=True,
            version=common.version,
            reference_answer=eqa.expected_answer,
            expected_key_points=list(eqa.key_points),
            question_mode=eqa.question_mode,
        )
        s.add(q)
        existing.append(q)

    for q in existing:
        _ensure_reference(q, role=role_title)
    s.flush()
    return common


def common_bank_summary(s: Session, *, job_id: str) -> dict:
    plan = ensure_common_question_bank(s, job_id=job_id)
    qs = list(
        s.scalars(
            select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id, InterviewQuestion.is_active == True)  # noqa: E712
        ).all()
    )
    return {
        "plan_id": plan.id,
        "question_set": COMMON_SET,
        "version": plan.version,
        "total": len(qs),
        "standard_count": sum(1 for q in qs if q.bank_type == "STANDARD"),
        "practical_count": sum(1 for q in qs if q.bank_type == "PRACTICAL"),
        "with_reference_answer": sum(1 for q in qs if q.reference_answer),
        "difficulty_distribution": {
            d: sum(1 for q in qs if q.difficulty == d) for d in ("BASIC", "INTERMEDIATE", "ADVANCED")
        },
    }


# --------------------------------------------------------------------------- per-session selection
def prepare_live_session_questions(
    s: Session,
    sess: InterviewSession,
    *,
    job_id: str,
    count: int | None = None,
    force: bool = False,
    ctx=None,
) -> list[SessionQuestionSet]:
    """Select & persist the live-interview question list for one session from the Common Question Bank.

    Rows already used by the live flow (launched / answered) are never regenerated.
    """
    rows = list(
        s.scalars(
            select(SessionQuestionSet)
            .where(SessionQuestionSet.interview_session_id == sess.id)
            .order_by(SessionQuestionSet.sequence.asc())
        ).all()
    )
    already_common = rows and all((r.source_type or "").startswith(("COMMON", "CANDIDATE")) and r.live_status for r in rows)
    has_legacy = any(_is_legacy_generic(r.question_text, r.reference_answer) for r in rows)
    has_coding = any(getattr(r, "question_mode", "VERBAL") == "CODING" for r in rows)
    used = any(r.launched_at for r in rows) or s.scalar(
        select(InterviewAnswer.id).where(InterviewAnswer.interview_session_id == sess.id).limit(1)
    )
    ai_mode = ctx is not None and getattr(ctx.settings, "interview_question_source", "common_bank") == "ai_resume"
    if ai_mode and rows and not force and all(getattr(r, "question_category", None) and r.live_status for r in rows):
        return rows  # persisted resume-based set: never regenerated on refresh
    if rows and already_common and not force and (used or (not has_legacy and has_coding and len(rows) >= 20)):
        return rows
    if used:
        for r in rows:  # backfill reference answers on legacy rows without regenerating
            if not r.live_status:
                r.live_status = "PENDING"
            if not r.reference_answer:
                src = s.get(InterviewQuestion, r.question_id)
                if src is not None and src.reference_answer:
                    r.reference_answer, r.expected_key_points = src.reference_answer, src.expected_key_points
                else:
                    r.reference_answer, r.expected_key_points = build_reference_answer(r.question_text)
        s.flush()
        return rows

    for r in rows:
        s.delete(r)
    s.flush()

    if ai_mode:  # Phase 3: 15-20 resume-based questions over Verbal / Technical / Scenario / Coding
        from app.interview.ai_question_gen import build_question_set, persist_question_set
        plan = ensure_common_question_bank(s, job_id=job_id, interview_round_id=sess.interview_round_id)
        out = persist_question_set(s, sess, build_question_set(ctx, s, sess, job_id=job_id, total=count))
        sess.question_plan_id = plan.id
        sess.selected_set = COMMON_SET
        sess.question_bank_version = plan.version
        s.flush()
        return out

    plan = ensure_common_question_bank(s, job_id=job_id, interview_round_id=sess.interview_round_id)
    role_cfg = get_role(s, job_id)
    role_title = role_cfg.title if role_cfg else job_id

    app = s.get(Application, sess.application_id)
    prof = (app.profile_snapshot if app and isinstance(app.profile_snapshot, dict) else {}) or {}
    cand_skills = [str(x).lower() for x in (prof.get("skills") or [])]
    cand_projects = prof.get("projects") or prof.get("project_highlights") or []
    exp_years = prof.get("total_experience_years")

    pool = list(
        s.scalars(
            select(InterviewQuestion)
            .where(InterviewQuestion.plan_id == plan.id, InterviewQuestion.is_active == True)  # noqa: E712
        ).all()
    )
    target = count if count is not None else (len(pool) + 1)
    rng = random.Random(f"live-{sess.id}")

    def _rank(q: InterviewQuestion) -> tuple[int, float]:
        blob = " ".join(str(x).lower() for x in (q.skills or [])) + " " + q.question_text.lower()
        return (-sum(1 for cs in cand_skills if cs and cs in blob), rng.random())

    # interleave fundamentals (STANDARD) and practical scenarios (PRACTICAL) across difficulty tiers
    buckets: dict[tuple[str, str], list[InterviewQuestion]] = {}
    for q in pool:
        buckets.setdefault((q.bank_type or "STANDARD", q.difficulty or "INTERMEDIATE"), []).append(q)
    for lst in buckets.values():
        lst.sort(key=_rank)
    order = [(b, d) for d in ("BASIC", "INTERMEDIATE", "ADVANCED") for b in ("STANDARD", "PRACTICAL")]

    picked: list[tuple[str, str, str, str, str, str, str, list[str], str, str | None, dict | None]] = []
    seen: set[str] = set()
    if cand_skills or cand_projects:
        top = ", ".join((prof.get("skills") or [])[:4]) or role_title
        txt = (
            f"Based on your background in {top}"
            + (f" ({exp_years} yrs experience)" if exp_years else "")
            + ", walk through a specific project where you solved a challenging problem and explain your design choices."
        )
        ans, kps = build_reference_answer(txt, skill=top, role=role_title)
        picked.append(("CANDIDATE_SPECIFIC", f"CAND-{sess.id}-1", txt, "INTERMEDIATE", "Project-Based - " + top,
                       "Focus on your real-world project details.", ans, kps, "VERBAL", None, None))
        seen.add(normalize_prompt(txt))

    i = 0
    while len(picked) < target and any(buckets.get(k) for k in order):
        key = order[i % len(order)]
        i += 1
        lst = buckets.get(key) or []
        if not lst:
            continue
        q = lst.pop(0)
        norm = normalize_prompt(q.question_text)
        if norm in seen:
            continue
        seen.add(norm)
        _ensure_reference(q, role=role_title)
        q_mode = getattr(q, "question_mode", "VERBAL") or "VERBAL"
        src = "COMMON_CODING" if q_mode == "CODING" else ("COMMON_STANDARD" if (q.bank_type or "STANDARD") == "STANDARD" else "COMMON_PRACTICAL")
        picked.append((src, q.id, q.question_text, q.difficulty or "INTERMEDIATE", q.competency,
                       q.clarification_notes, q.reference_answer or "", list(q.expected_key_points or []),
                       q_mode, getattr(q, "programming_language", None), getattr(q, "coding_spec", None)))

    out: list[SessionQuestionSet] = []
    for seq, (src, qid, text, diff, comp, notes, ans, kps, q_mode, prog_lang, c_spec) in enumerate(picked, start=1):
        row = SessionQuestionSet(
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            sequence=seq,
            source_type=src,
            question_id=qid,
            question_text=text,
            difficulty=diff,
            competency=comp,
            clarification_notes=notes,
            presented=False,
            reference_answer=ans,
            expected_key_points=kps,
            live_status="PENDING",
            recruiter_checked=False,
            question_mode=q_mode,
            programming_language=prog_lang,
            coding_spec=c_spec,
            is_selected=True,
        )
        s.add(row)
        out.append(row)
    sess.question_plan_id = plan.id
    sess.selected_set = COMMON_SET
    sess.question_bank_version = plan.version
    s.flush()
    return out


def add_common_question(
    s: Session,
    *,
    job_id: str,
    question_text: str,
    bank_type: str = "STANDARD",
    difficulty: str = "INTERMEDIATE",
    competency: str = "general",
    reference_answer: str | None = None,
    category: str = "",
    detailed_explanation: str = "",
    evaluation_criteria: str = "",
    sample_answer: str = "",
    skills: list[str] | None = None,
) -> InterviewQuestion:
    """Add an approved question with its KB reference answer directly to the role's Common Question Bank."""
    plan = ensure_common_question_bank(s, job_id=job_id)
    role_cfg = get_role(s, job_id)
    role_title = role_cfg.title if role_cfg else job_id
    existing = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())
    seq = max((q.sequence for q in existing), default=0) + 1
    plan.version += 1
    clean_text = strip_set_prefix(question_text)
    ans, kps = build_reference_answer(clean_text, skill=competency, role=role_title)
    if reference_answer and reference_answer.strip():
        ans = reference_answer.strip()
    cat = category.strip() if category and category.strip() in QUESTION_CATEGORIES else (
        "Scenario-Based" if bank_type.strip().upper() == "PRACTICAL" else "Technical"
    )
    skill_list = [x.strip() for x in (skills or []) if x and x.strip()] or ([competency.strip()] if competency.strip() else [])
    q = InterviewQuestion(
        id=f"IQ-{job_id}-CMN-{seq}"[:64],
        plan_id=plan.id,
        sequence=seq,
        question_text=clean_text,
        spoken_form=clean_text,
        competency=(competency or "general").strip() or "general",
        question_type=cat,
        expected_duration_seconds=180,
        clarification_notes=(detailed_explanation or "Explain clearly with a practical example.").strip(),
        mandatory=False,
        rubric={
            "question_category": cat,
            "detailed_explanation": (detailed_explanation or ans).strip(),
            "evaluation_criteria": (evaluation_criteria or "Technical accuracy, clarity, and practical depth.").strip(),
            "sample_answer": (sample_answer or ans).strip(),
        },
        language="en",
        bank_type="PRACTICAL" if bank_type.strip().upper() == "PRACTICAL" or cat in ("Scenario-Based", "Problem Solving", "Real-Time Industry Scenarios", "Coding / Practical") else "STANDARD",
        difficulty=difficulty.strip().upper() if difficulty.strip().upper() in DIFFICULTIES else "INTERMEDIATE",
        skills=skill_list,
        is_active=True,
        version=plan.version,
        reference_answer=ans,
        expected_key_points=kps,
    )
    s.add(q)
    s.flush()
    return q


def edit_common_question(
    s: Session,
    *,
    job_id: str,
    question_id: str,
    question_text: str,
    difficulty: str,
    category: str,
    competency: str,
    reference_answer: str,
    detailed_explanation: str = "",
    evaluation_criteria: str = "",
    sample_answer: str = "",
    skills: list[str] | None = None,
) -> InterviewQuestion | None:
    q = s.get(InterviewQuestion, question_id)
    if q is None:
        return None
    plan = s.get(InterviewQuestionPlan, q.plan_id)
    if plan is None or plan.job_id != job_id:
        return None
    clean_text = strip_set_prefix(question_text)
    if not clean_text or not reference_answer.strip():
        raise ValueError("Question text and expected answer are required.")
    diff = difficulty.strip().upper()
    if diff not in DIFFICULTIES:
        raise ValueError("Difficulty must be BASIC, INTERMEDIATE, or ADVANCED.")
    cat = category.strip() if category.strip() in QUESTION_CATEGORIES else derive_question_category(q)
    q.question_text = clean_text
    q.spoken_form = clean_text
    q.difficulty = diff
    q.question_type = cat
    q.competency = (competency or q.competency or "general").strip()
    q.reference_answer = reference_answer.strip()
    if skills is not None:
        q.skills = [x.strip() for x in skills if x and x.strip()]
    rub = dict(q.rubric) if isinstance(q.rubric, dict) else {}
    rub["question_category"] = cat
    rub["detailed_explanation"] = (detailed_explanation or q.reference_answer).strip()
    rub["evaluation_criteria"] = (evaluation_criteria or rub.get("evaluation_criteria") or "Technical accuracy and completeness.").strip()
    rub["sample_answer"] = (sample_answer or q.reference_answer).strip()
    q.rubric = rub
    q.bank_type = "PRACTICAL" if cat in ("Scenario-Based", "Problem Solving", "Real-Time Industry Scenarios", "Coding / Practical") else "STANDARD"
    q.version += 1
    plan.version += 1
    s.flush()
    return q


def delete_common_question(s: Session, *, job_id: str, question_id: str) -> bool:
    q = s.get(InterviewQuestion, question_id)
    if q is None:
        return False
    plan = s.get(InterviewQuestionPlan, q.plan_id)
    if plan is None or plan.job_id != job_id:
        return False
    s.delete(q)
    plan.version += 1
    s.flush()
    return True


def regenerate_common_question_bank(s: Session, *, job_id: str) -> InterviewQuestionPlan:
    """Refresh the Common Question Bank from role definitions and bump version history."""
    plan = ensure_common_question_bank(s, job_id=job_id)
    role_cfg = get_role(s, job_id)
    role_title = role_cfg.title if role_cfg else job_id
    plan.version += 1
    for q in s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all():
        _ensure_reference(q, role=role_title)
    s.flush()
    return plan
