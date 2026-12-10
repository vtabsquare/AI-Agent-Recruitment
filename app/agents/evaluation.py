"""Phase 4 - Evaluation Agent.

Completed Phase 3 interview -> evidence package -> Gemini rubric evaluation (Pydantic-validated) -> deterministic
validation -> persisted run + criteria -> private PDF -> admin email with signed, single-use decision links.

The agent RECOMMENDS only. Gemini never receives tools, never decides, and its output is never trusted until it has
passed ``validate_evaluation_output``. Admin decisions are recorded by ``record_admin_decision`` (authoritative).
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import timedelta
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.agents.p4_common import authorized_admins, link, log, notify_admins, p4_event, p4_token
from app.config import Mode
from app.context import AppContext
from app.db.models import (
    AdminDecision, AdminDecisionRequest, AgentTask, Application, Candidate, CodeExecutionRun, CodingSubmission,
    EvaluationCriteriaResult, EvaluationReport, EvaluationRubric, EvaluationRun, InterviewAnswer, InterviewAuditEvent,
    InterviewReport, InterviewRound, InterviewSession, JobOpening, SessionQuestionSet, TranscriptSegment, new_id,
    utcnow,
)
from app.domain.phase4_states import ADMIN_DECISIONS, EvalState as E, eval_allowed
from app.services.approvals import token_hash
from app.services.workflow import enqueue_task

PROMPT_NAME = "interview_evaluation_v1"
PROMPT_VERSION = "interview_evaluation_v1"
COMPLETED_SESSION_STATES = {"INTERVIEW_COMPLETED", "REPORT_READY"}
ASSESSMENTS = ("EXCEEDS", "MEETS", "PARTIALLY_MEETS", "DOES_NOT_MEET", "INSUFFICIENT_EVIDENCE")
RECOMMENDATIONS = ("ADVANCE_TO_ONBOARDING_REVIEW", "REVIEW_REQUIRED", "DO_NOT_ADVANCE")
LOW_CONFIDENCE = 0.6
# Words that must never appear as reasons in an evaluation (protected / irrelevant attributes).
PROTECTED_RE = re.compile(
    r"\b(age|aged|young|old(er)?|gender|male|female|man|woman|race|racial|ethnic(ity)?|religio(n|us)|caste|"
    r"nationality|accent|appearance|looks|attractive|pregnan\w*|marital|married|single mother|disabilit(y|ies)|"
    r"disabled|emotion(al|s)?|nervous|anxious|confident-looking|skin|weight|sexual orientation)\b", re.I)


class EvaluationError(Exception):
    """Retryable evaluation failure: the orchestrator retries the AgentTask with bounded backoff."""


class EvidenceNotReady(EvaluationError):
    pass


class GeminiUnavailable(EvaluationError):
    pass


# --------------------------------------------------------------------------- structured output (Pydantic)
class CriterionResult(BaseModel):
    criterion_id: str
    criterion_name: str
    assessment: Literal["EXCEEDS", "MEETS", "PARTIALLY_MEETS", "DOES_NOT_MEET", "INSUFFICIENT_EVIDENCE"]
    score: float | None = None
    evidence_references: list[str] = Field(default_factory=list)
    reasoning: str = ""


class CodingAssessmentResult(BaseModel):
    included: bool = False
    assessment: Literal["EXCEEDS", "MEETS", "PARTIALLY_MEETS", "DOES_NOT_MEET", "INSUFFICIENT_EVIDENCE",
                        "NOT_APPLICABLE", "INCOMPLETE"] = "NOT_APPLICABLE"
    test_summary: str = ""
    evidence_references: list[str] = Field(default_factory=list)


class EvaluationOutput(BaseModel):
    application_id: str
    candidate_id: str | None = None
    interview_session_id: str
    job_id: str | None = None
    rubric_id: str
    rubric_version: str
    overall_summary: str
    criteria: list[CriterionResult]
    coding_assessment: CodingAssessmentResult = Field(default_factory=CodingAssessmentResult)
    strengths: list[str] = Field(default_factory=list)
    development_areas: list[str] = Field(default_factory=list)
    missing_evidence: list[str] = Field(default_factory=list)
    transcript_warnings: list[str] = Field(default_factory=list)
    recommendation: Literal["ADVANCE_TO_ONBOARDING_REVIEW", "REVIEW_REQUIRED", "DO_NOT_ADVANCE"]
    recommendation_rationale: str = ""
    human_decision_required: bool = True


# --------------------------------------------------------------------------- state helper
def set_eval_state(s: Session, run: EvaluationRun, target: E, *, reason: str = "", actor: str = "evaluation_agent",
                   event: str | None = None) -> None:
    cur = E(run.status)
    if cur == target:
        return
    if not eval_allowed(cur, target):
        raise ValueError(f"{run.id}: evaluation {cur.value} -> {target.value} is not an allowed transition")
    run.status = target.value
    run.updated_at = utcnow()
    p4_event(s, event or "EVALUATION_STATE_CHANGED", application_id=run.application_id, actor=actor,
             agent="evaluation_agent",
             payload={"evaluation_run_id": run.id, "from": cur.value, "to": target.value, "reason": reason[:300]},
             message=f"Evaluation {run.id}: {cur.value} -> {target.value}")


# --------------------------------------------------------------------------- rubrics
def _rubric_hash(d: dict) -> str:
    core = {k: d.get(k) for k in ("rubric_id", "version", "job_id", "name", "scale_max", "criteria")}
    return hashlib.sha256(json.dumps(core, sort_keys=True).encode()).hexdigest()


def ensure_rubrics_seeded(s: Session, ctx: AppContext) -> int:
    """Load approved rubrics from config. Approved versions are immutable: a changed file needs a new version."""
    path = ctx.settings.evaluation_rubrics_file
    if not path.exists():
        log.warning("Evaluation rubric file not found: %s", path)
        return 0
    data = json.loads(path.read_text(encoding="utf-8"))
    added = 0
    for r in data.get("rubrics", []):
        if not r.get("criteria") or r.get("status", "APPROVED") not in ("APPROVED", "DRAFT", "RETIRED"):
            continue
        h = _rubric_hash(r)
        row = s.scalar(select(EvaluationRubric).where(EvaluationRubric.rubric_id == r["rubric_id"],
                                                      EvaluationRubric.version == r["version"]))
        if row is not None:
            if row.content_sha256 != h:
                log.error("Rubric %s %s changed in config but approved versions are immutable - add a new version",
                          r["rubric_id"], r["version"])
            elif row.status != r.get("status", "APPROVED"):
                row.status = r.get("status", "APPROVED")  # status-only lifecycle change (e.g. RETIRED)
            continue
        s.add(EvaluationRubric(rubric_id=r["rubric_id"], version=r["version"], job_id=r.get("job_id") or "*",
                               name=r.get("name") or r["rubric_id"], status=r.get("status", "APPROVED"),
                               scale_max=float(r.get("scale_max") or 10), criteria=r["criteria"], content_sha256=h,
                               approved_by=r.get("approved_by") or "config"))
        added += 1
    s.flush()
    return added


def get_approved_evaluation_rubric(s: Session, job_id: str | None, interview_round_id: str | None = None
                                   ) -> EvaluationRubric | None:
    """Current approved rubric: role-specific first, then the default ('*'). Latest approved version wins."""
    for jid in ([job_id] if job_id else []) + ["*"]:
        row = s.scalar(select(EvaluationRubric).where(EvaluationRubric.job_id == jid,
                                                      EvaluationRubric.status == "APPROVED")
                       .order_by(EvaluationRubric.created_at.desc(), EvaluationRubric.id.desc()))
        if row is not None:
            return row
    return None


def _rubric_snapshot(r: EvaluationRubric) -> dict:
    return {"rubric_id": r.rubric_id, "version": r.version, "name": r.name, "job_id": r.job_id,
            "scale_max": r.scale_max, "criteria": r.criteria, "content_sha256": r.content_sha256}


def _pinned_rubric(s: Session, session_id: str) -> dict | None:
    """The rubric pinned to the interview: the snapshot of the first evaluation run of this session."""
    first = s.scalar(select(EvaluationRun).where(EvaluationRun.interview_session_id == session_id,
                                                 EvaluationRun.rubric_id.is_not(None))
                     .order_by(EvaluationRun.evaluation_version.asc()))
    return dict(first.rubric_snapshot) if first and first.rubric_snapshot else None


# --------------------------------------------------------------------------- trigger
def request_evaluation(s: Session, ctx: AppContext, session_id: str, *, new_version: bool = False,
                       actor: str = "system", reason: str = "interview completed") -> EvaluationRun | None:
    """Create (idempotently) the evaluation run for a completed interview and queue the evaluation task.

    A duplicate trigger returns the existing run; a new version is created only when explicitly requested.
    """
    if not ctx.settings.evaluation_enabled:
        return None
    sess = s.get(InterviewSession, session_id)
    if sess is None:
        return None
    latest = s.scalar(select(EvaluationRun).where(EvaluationRun.interview_session_id == session_id)
                      .order_by(EvaluationRun.evaluation_version.desc()))
    if latest is not None and not new_version:
        p4_event(s, "EVALUATION_DUPLICATE_TRIGGER", application_id=sess.application_id, actor=actor,
                 payload={"evaluation_run_id": latest.id, "reason": reason},
                 idempotency_key=None, agent="evaluation_agent", message=f"Duplicate evaluation trigger -> {latest.id}")
        return latest
    app = s.get(Application, sess.application_id)
    version = (latest.evaluation_version + 1) if latest else 1
    run = EvaluationRun(id=new_id("EVR"), application_id=sess.application_id,
                        candidate_id=app.candidate_id if app else None, job_id=app.job_id if app else None,
                        interview_session_id=sess.id, interview_round_id=sess.interview_round_id,
                        evaluation_version=version, status=E.EVALUATION_PENDING.value)
    s.add(run)
    s.flush()
    if latest is not None:  # a newer evaluation supersedes any open admin decision request on older versions
        for adr in s.scalars(select(AdminDecisionRequest).where(
                AdminDecisionRequest.application_id == sess.application_id,
                AdminDecisionRequest.status == "PENDING")).all():
            adr.status = "SUPERSEDED"
    p4_event(s, "EVALUATION_REQUESTED", application_id=run.application_id, actor=actor, agent="evaluation_agent",
             payload={"evaluation_run_id": run.id, "interview_session_id": sess.id, "version": version,
                      "reason": reason},
             message=f"Evaluation requested for interview {sess.id} (v{version})")
    enqueue_task(s, "EVALUATE_INTERVIEW", {"evaluation_run_id": run.id},
                 idempotency_key=f"p4-eval:{sess.id}:v{version}", application_id=run.application_id,
                 max_attempts=ctx.settings.evaluation_task_max_attempts)
    return run


def sweep_completed_interviews(s: Session, ctx: AppContext, *, days: int = 30) -> int:
    """Safety net: any completed interview without an evaluation run gets one (e.g. ended by another path)."""
    since = utcnow() - timedelta(days=days)
    have = select(EvaluationRun.interview_session_id)
    rows = s.scalars(select(InterviewSession).where(
        InterviewSession.id.not_in(have), InterviewSession.updated_at >= since,
        (InterviewSession.meeting_status == "LIVE_ENDED") | InterviewSession.status.in_(COMPLETED_SESSION_STATES)
    ).limit(50)).all()
    n = 0
    for sess in rows:
        if request_evaluation(s, ctx, sess.id, reason="completed interview sweep") is not None:
            n += 1
    return n


# --------------------------------------------------------------------------- evidence
def _trim(t: str | None, n: int) -> str:
    t = (t or "").strip()
    return t if len(t) <= n else t[: n - 3] + "..."


def _code_eval_summary(ce: dict | None) -> dict:
    """Only factual, non-confidential execution facts (never hidden test inputs / expected outputs)."""
    ce = ce or {}
    keep = {}
    for k in ("execution_status", "status", "tests_passed", "tests_total", "timed_out", "score", "runtime_ms",
              "language", "error_type"):
        if k in ce and isinstance(ce[k], (str, int, float, bool)) or (k in ce and ce[k] is None):
            keep[k] = ce[k] if not isinstance(ce[k], str) else _trim(ce[k], 120)
    if ce.get("error"):
        keep["error"] = _trim(str(ce["error"]).splitlines()[-1] if str(ce["error"]).strip() else "", 160)
    return keep


def get_completed_interview_evidence(s: Session, ctx: AppContext, interview_session_id: str) -> dict:
    """Collect every artifact the evaluation may use. Raises EvidenceNotReady if Phase 3 artifacts are pending."""
    from app.services.role_kb import get_role_kb
    sess = s.get(InterviewSession, interview_session_id)
    if sess is None:
        raise EvidenceNotReady(f"interview session {interview_session_id} not found")
    if not (sess.meeting_status == "LIVE_ENDED" or sess.status in COMPLETED_SESSION_STATES):
        raise EvidenceNotReady(f"interview {sess.id} is not completed (status {sess.status}/{sess.meeting_status})")
    report = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sess.id))
    if report is None:
        raise EvidenceNotReady(f"Phase 3 report for {sess.id} is not persisted yet")
    app = s.get(Application, sess.application_id)
    if app is None:
        raise EvidenceNotReady(f"application {sess.application_id} not found")
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    rnd = s.get(InterviewRound, sess.interview_round_id)
    role = get_role_kb(s, app.job_id)

    rows = s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sess.id)
                     .order_by(SessionQuestionSet.sequence)).all()
    answers = {a.question_id: a for a in s.scalars(select(InterviewAnswer).where(
        InterviewAnswer.interview_session_id == sess.id).order_by(InterviewAnswer.created_at)).all()}
    segs = s.scalars(select(TranscriptSegment).where(TranscriptSegment.interview_session_id == sess.id)).all()
    low_seg_q = {g.question_id for g in segs if g.low_confidence_flag or (g.confidence or 1.0) < LOW_CONFIDENCE}

    items, missing, warnings, evidence_ids, excerpts = [], [], [], [], []
    coding_presented = coding_missing = False
    presented = [r for r in rows if r.launched_at or r.question_id in answers]
    for r in presented:
        mode = (r.question_mode or "VERBAL").upper()
        a = answers.get(r.question_id)
        label = f"Q{r.sequence} ({mode.lower()}, {r.difficulty})"
        if mode == "CODING":
            coding_presented = True
        item = {"question_id": r.question_id, "sequence": r.sequence, "mode": mode, "difficulty": r.difficulty,
                "competency": r.competency, "question": _trim(r.question_text, 600),
                "expected_key_points": list(r.expected_key_points or [])[:10]}
        if a is None:
            item.update({"answer_id": None, "status": "UNANSWERED"})
            missing.append(f"{label} was presented but no answer was recorded (unanswered / timer expired).")
        else:
            evidence_ids.append(a.id)
            item.update({
                "answer_id": a.id, "status": a.completion_status or "COMPLETE",
                "answer_source": a.answer_source, "answer_text": _trim(a.normalized_transcript or a.raw_transcript, 1500),
                "phase3_score_out_of_10": a.score_out_of_10, "phase3_semantic_match_pct": a.semantic_match_pct,
                "phase3_result": a.evaluation_result, "phase3_feedback": _trim(a.ai_feedback, 400),
                "recognition_confidence": a.confidence, "recruiter_override_score": a.recruiter_override_score,
            })
            if (a.confidence or 1.0) < LOW_CONFIDENCE or a.recognition_warnings or r.question_id in low_seg_q:
                warnings.append(f"{label} ({a.id}): low speech-recognition confidence"
                                f"{' - ' + '; '.join(map(str, a.recognition_warnings))[:160] if a.recognition_warnings else ''}"
                                " - wording may be inaccurate; content must not be inferred.")
            if not (a.raw_transcript or a.normalized_transcript or a.submitted_code):
                missing.append(f"{label} ({a.id}): answer record exists but contains no text/transcript.")
            if mode == "CODING":
                item.update({"submitted_language": a.submitted_language,
                             "submitted_code": _trim(a.submitted_code, 3000),
                             "execution": _code_eval_summary(a.code_evaluation)})
                if not a.submitted_code or not a.code_evaluation:
                    coding_missing = True
                    missing.append(f"{label} ({a.id}): coding submission or its execution result is not persisted.")
            excerpts.append({"id": a.id, "mode": mode, "question": _trim(r.question_text, 140),
                             "excerpt": _trim(a.normalized_transcript or a.raw_transcript or a.submitted_code, 260)})
        items.append(item)

    # classic Phase 3 coding assessment artifacts (submissions + sandbox runs), counts only
    subs = s.scalars(select(CodingSubmission).where(CodingSubmission.interview_session_id == sess.id)).all()
    runs = s.scalars(select(CodeExecutionRun).where(CodeExecutionRun.interview_session_id == sess.id)
                     .order_by(CodeExecutionRun.created_at)).all()
    sandbox = []
    for sub in subs:
        evidence_ids.append(sub.id)
        coding_presented = True
    for run in runs:
        evidence_ids.append(run.id)
        coding_presented = True
        sandbox.append({"run_id": run.id, "status": run.status, "visible_passed": run.visible_passed,
                        "visible_total": run.visible_total, "hidden_passed": run.hidden_passed,
                        "hidden_total": run.hidden_total, "duration_ms": run.duration_ms,
                        "timed_out": run.status == "TIMEOUT"})
    if subs and not runs:
        coding_missing = True
        missing.append("Coding submission(s) exist but no sandbox execution run was persisted.")
    evidence_ids.append(report.id)

    proctor_n = s.scalar(select(func.count()).select_from(InterviewAuditEvent).where(
        InterviewAuditEvent.interview_session_id == sess.id,
        InterviewAuditEvent.event_type.in_(["TAB_SWITCH_WARNING", "TAB_SWITCH_VIOLATION"]))) or 0
    live = ((report.evaluation or {}).get("live_interview") or {}) if isinstance(report.evaluation, dict) else {}
    duration = None
    if sess.live_started_at and sess.live_ended_at:
        duration = round((sess.live_ended_at - sess.live_started_at).total_seconds() / 60.0, 1)
    phase3 = {"overall_pct": live.get("overall_pct"), "total_score": live.get("total_score"),
              "max_score": live.get("max_score"), "recommendation": live.get("recommendation"),
              "questions_presented": len(presented), "questions_answered": sum(1 for i in items if i.get("answer_id")),
              "selected_not_asked": live.get("selected_not_asked")}
    art = hashlib.sha256(json.dumps(sorted(evidence_ids) + [str(a.evaluated_at) for a in answers.values()],
                                    default=str).encode()).hexdigest()[:32]
    return {
        "application_id": app.id, "candidate_id": app.candidate_id, "interview_session_id": sess.id,
        "job_id": app.job_id, "interview_round_id": sess.interview_round_id,
        "candidate_name": (cand.full_name if cand else None) or "Candidate",
        "job_title": (job.title if job else "") or (role.title if role else ""),
        "round_name": rnd.name if rnd else "", "round_coordinator": rnd.coordinator if rnd else "",
        "interview_date": (sess.live_ended_at or sess.completed_at or sess.updated_at).strftime("%Y-%m-%d %H:%M UTC"),
        "duration_minutes": duration,
        "role_competencies": {"mandatory_skills": list(role.mandatory_skills) if role else [],
                              "responsibilities": list(role.responsibilities)[:8] if role else [],
                              "experience_level": role.experience_level if role else ""},
        "questions": items, "sandbox_runs": sandbox, "coding_presented": coding_presented,
        "coding_missing": coding_missing, "missing_evidence": missing, "transcript_warnings": warnings,
        "evidence_ids": list(dict.fromkeys(evidence_ids)), "excerpts": excerpts,
        "integrity_facts": {"tab_switch_events": int(proctor_n),
                            "note": "Factual proctoring count for the human reviewer; not a competence criterion."},
        "phase3": phase3, "phase3_report_id": report.id, "artifact_version": art,
    }


# --------------------------------------------------------------------------- deterministic evaluator (simulation)
def _assessment_for(score: float | None, scale: float) -> str:
    if score is None:
        return "INSUFFICIENT_EVIDENCE"
    pct = score / scale if scale else 0
    return "EXCEEDS" if pct >= 0.85 else "MEETS" if pct >= 0.7 else "PARTIALLY_MEETS" if pct >= 0.4 else "DOES_NOT_MEET"


def deterministic_evaluation(ev: dict, rubric: dict) -> dict:
    """Simulation-mode stand-in for Gemini: derives rubric scores only from recorded Phase 3 per-answer scores."""
    scale = float(rubric.get("scale_max") or 10)
    qs = ev["questions"]

    def pick(modes: set[str], include_unanswered: bool = True):
        sel = [q for q in qs if q["mode"] in modes and (include_unanswered or q.get("answer_id"))]
        vals = [float(q.get("phase3_score_out_of_10") or 0) for q in sel]
        refs = [q["answer_id"] for q in sel if q.get("answer_id")]
        return (round(sum(vals) / len(vals) * scale / 10, 1) if vals and refs else None), refs, len(sel)

    criteria = []
    for c in rubric["criteria"]:
        cid = c["criterion_id"]
        modes = set(c.get("evidence_modes") or ["VERBAL", "CODING"])
        score, refs, n = pick(modes, include_unanswered=cid != "COMMUNICATION")
        if cid == "CODING_ABILITY" and not ev["coding_presented"]:
            score, refs = None, []
        reason = (f"Derived from {n} recorded {'/'.join(sorted(modes)).lower()} answer(s) and their recorded Phase 3 "
                  f"scores; unanswered questions count as 0." if score is not None else
                  "No recorded evidence supports a defensible score for this criterion.")
        criteria.append({"criterion_id": cid, "criterion_name": c["name"], "assessment": _assessment_for(score, scale),
                         "score": score, "evidence_references": refs[:10], "reasoning": reason})
    answered = [q for q in qs if q.get("answer_id")]
    strong = [q for q in answered if (q.get("phase3_score_out_of_10") or 0) >= 7]
    weak = [q for q in qs if not q.get("answer_id") or (q.get("phase3_score_out_of_10") or 0) < 4]
    coding = {"included": ev["coding_presented"], "assessment": "NOT_APPLICABLE", "test_summary": "",
              "evidence_references": []}
    if ev["coding_presented"]:
        cq = [q for q in qs if q["mode"] == "CODING"]
        refs = [q["answer_id"] for q in cq if q.get("answer_id")] + [r["run_id"] for r in ev["sandbox_runs"]]
        cs = [float(q.get("phase3_score_out_of_10") or 0) for q in cq]
        coding.update({"assessment": "INCOMPLETE" if ev["coding_missing"] else
                       _assessment_for(sum(cs) / len(cs) if cs else None, 10),
                       "evidence_references": refs,
                       "test_summary": "; ".join(
                           f"{q.get('answer_id') or 'unanswered'}: {(q.get('execution') or {}).get('execution_status', 'no execution recorded')}"
                           f" ({(q.get('execution') or {}).get('tests_passed', '-')}/{(q.get('execution') or {}).get('tests_total', '-')} tests)"
                           for q in cq) or "No coding execution recorded."})
    w = _weighted(criteria, rubric)
    rec = ("ADVANCE_TO_ONBOARDING_REVIEW" if w is not None and w >= 7 and not ev["coding_missing"]
           else "REVIEW_REQUIRED" if w is not None and w >= 4.5 else "DO_NOT_ADVANCE")
    return {
        "application_id": ev["application_id"], "candidate_id": ev["candidate_id"],
        "interview_session_id": ev["interview_session_id"], "job_id": ev["job_id"],
        "rubric_id": rubric["rubric_id"], "rubric_version": rubric["version"],
        "overall_summary": (f"{len(answered)} of {len(qs)} presented questions were answered. Rubric weighted score "
                            f"{w if w is not None else '-'} / {scale:g} computed from recorded answer scores."),
        "criteria": criteria, "coding_assessment": coding,
        "strengths": [f"Strong recorded answer to Q{q['sequence']} ({q['competency']})" for q in strong][:6],
        "development_areas": [f"Q{q['sequence']} ({q['competency']}) {'unanswered' if not q.get('answer_id') else 'scored below 4/10'}"
                              for q in weak][:6],
        "missing_evidence": list(ev["missing_evidence"]), "transcript_warnings": list(ev["transcript_warnings"]),
        "recommendation": rec,
        "recommendation_rationale": "Advisory only, derived from the approved rubric weights and recorded scores.",
        "human_decision_required": True,
    }


def _weighted(criteria: list[dict], rubric: dict) -> float | None:
    weights = {c["criterion_id"]: float(c.get("weight") or 0) for c in rubric["criteria"]}
    num = den = 0.0
    for c in criteria:
        if c.get("score") is None:
            continue
        w = weights.get(c["criterion_id"], 0.0)
        num += w * float(c["score"])
        den += w
    return round(num / den, 2) if den else None


# --------------------------------------------------------------------------- validation
def _all_text(out: dict) -> list[str]:
    txt = [out.get("overall_summary") or "", out.get("recommendation_rationale") or ""]
    txt += [c.get("reasoning") or "" for c in out.get("criteria") or []]
    txt += list(out.get("strengths") or []) + list(out.get("development_areas") or [])
    txt.append((out.get("coding_assessment") or {}).get("test_summary") or "")
    return txt


def validate_evaluation_output(ev: dict, rubric: dict, output: dict) -> tuple[dict, list[str]]:
    """Deterministic validation of a model proposal. Returns (normalized_output, errors). Errors => not accepted."""
    errors: list[str] = []
    try:
        obj = EvaluationOutput.model_validate(output)
    except Exception as e:
        return {}, [f"schema: {str(e)[:300]}"]
    out = obj.model_dump()
    scale = float(rubric.get("scale_max") or 10)
    for key in ("application_id", "interview_session_id", "rubric_id"):
        expect = ev.get(key) if key != "rubric_id" else rubric["rubric_id"]
        if out.get(key) != expect:
            errors.append(f"{key} mismatch: {out.get(key)!r} != {expect!r}")
    if out["rubric_version"] != rubric["version"]:
        errors.append(f"rubric_version mismatch: {out['rubric_version']!r} != {rubric['version']!r}")
    if ev.get("candidate_id") and out.get("candidate_id") not in (None, ev["candidate_id"]):
        errors.append("candidate_id mismatch")
    out["candidate_id"], out["job_id"] = ev.get("candidate_id"), ev.get("job_id")
    expected = {c["criterion_id"]: c["name"] for c in rubric["criteria"]}
    got = [c["criterion_id"] for c in out["criteria"]]
    if sorted(got) != sorted(expected) or len(set(got)) != len(got):
        errors.append(f"criteria must be exactly the rubric criteria {sorted(expected)}, got {got}")
    allowed_refs = set(ev["evidence_ids"])
    for c in out["criteria"]:
        if c["criterion_id"] in expected:
            c["criterion_name"] = expected[c["criterion_id"]]
        bad = [r for r in c["evidence_references"] if r not in allowed_refs]
        if bad:
            errors.append(f"{c['criterion_id']}: evidence references not in the evidence package: {bad[:5]}")
        if c["score"] is not None:
            if not (0 <= float(c["score"]) <= scale):
                errors.append(f"{c['criterion_id']}: score {c['score']} outside 0..{scale:g}")
            if not c["evidence_references"]:
                errors.append(f"{c['criterion_id']}: a numeric score must cite recorded evidence")
            if c["assessment"] == "INSUFFICIENT_EVIDENCE":
                errors.append(f"{c['criterion_id']}: INSUFFICIENT_EVIDENCE must not carry a score")
        if c["criterion_id"] == "CODING_ABILITY" and not ev["coding_presented"] and c["score"] is not None:
            errors.append("CODING_ABILITY scored although no coding question was presented")
    ca = out["coding_assessment"]
    if not ev["coding_presented"]:
        if ca["included"] or ca["evidence_references"]:
            errors.append("coding_assessment claims coding evidence that does not exist")
        ca.update({"included": False, "assessment": "NOT_APPLICABLE", "evidence_references": [],
                   "test_summary": ca["test_summary"] or "No coding question was presented in this interview."})
    else:
        bad = [r for r in ca["evidence_references"] if r not in allowed_refs]
        if bad:
            errors.append(f"coding_assessment: evidence references not in the evidence package: {bad[:5]}")
        ca["included"] = True
        if ev["coding_missing"]:
            ca["assessment"] = "INCOMPLETE"  # recorded fact overrides any model claim
    if not out["human_decision_required"]:
        errors.append("human_decision_required must be true (advisory only)")
    for t in _all_text(out):
        m = PROTECTED_RE.search(t)
        if m:
            errors.append(f"output references a protected/irrelevant attribute ('{m.group(0)}')")
            break
    # facts are merged from the evidence, never from the model
    out["missing_evidence"] = list(dict.fromkeys(list(ev["missing_evidence"]) + [
        m for m in out["missing_evidence"] if m and m not in ev["missing_evidence"]]))[:40]
    out["transcript_warnings"] = list(dict.fromkeys(list(ev["transcript_warnings"]) + list(out["transcript_warnings"])))[:40]
    out["human_decision_required"] = True
    return out, errors


def _package(ev: dict, rubric: dict) -> str:
    pkg = {k: ev[k] for k in ("application_id", "candidate_id", "interview_session_id", "job_id", "job_title",
                              "round_name", "role_competencies", "questions", "sandbox_runs", "coding_presented",
                              "coding_missing", "missing_evidence", "transcript_warnings", "evidence_ids",
                              "integrity_facts", "phase3")}
    pkg["rubric"] = {"rubric_id": rubric["rubric_id"], "rubric_version": rubric["version"],
                     "scale_max": rubric["scale_max"], "criteria": rubric["criteria"]}
    # Review Update Part 2: holistic priority matrix (education is never an evaluation factor)
    pkg["evaluation_priorities"] = {"technical_skills": "very high", "previous_work_and_project_experience": "high",
                                    "problem_solving": "high", "communication": "low", "education": "not evaluated"}
    return json.dumps(pkg, ensure_ascii=False, default=str)


# --------------------------------------------------------------------------- Gemini run
def run_gemini_evaluation(s: Session, ctx: AppContext, run: EvaluationRun, ev: dict, rubric: dict
                          ) -> tuple[dict | None, list[str]]:
    """Bounded structured evaluation. Returns (validated_output, errors). Raises GeminiUnavailable to retry later."""
    st = ctx.settings
    llm = ctx.llm
    if not llm.active:
        if st.mode == Mode.SIMULATION:
            run.model_provider, run.model_name = "simulation", "deterministic-rubric-v1"
            run.prompt_version = PROMPT_VERSION
            out, errs = validate_evaluation_output(ev, rubric, deterministic_evaluation(ev, rubric))
            return (out if not errs else None), errs
        return None, ["Gemini is not configured/active (GEMINI_API_KEY / LLM_ENABLED) - human review required"]
    run.model_provider = "google-gemini"
    run.model_name = st.gemini_evaluation_model or getattr(llm, "model", "") or st.gemini_model
    run.prompt_version = PROMPT_VERSION
    errors: list[str] = []
    content = _package(ev, rubric)
    for attempt in range(1, max(1, st.evaluation_max_llm_attempts) + 1):
        run.llm_attempts = (run.llm_attempts or 0) + 1
        obj = llm.generate_structured(PROMPT_NAME, content, EvaluationOutput,
                                      model=st.gemini_evaluation_model or None, max_attempts=1)
        if obj is None:
            err_kind = getattr(llm, "last_error", None)
            if err_kind == "geo_blocked":
                run.model_provider, run.model_name = "deterministic-geo-fallback", "deterministic-rubric-v1"
                out, errs = validate_evaluation_output(ev, rubric, deterministic_evaluation(ev, rubric))
                if out:
                    out["recommendation"] = "REVIEW_REQUIRED"
                    out["human_decision_required"] = True
                return (out if not errs else None), errs
            if err_kind == "unavailable":
                raise GeminiUnavailable("Gemini service unavailable")
            errors.append(f"attempt {attempt}: malformed or schema-invalid output")
            continue
        out, errs = validate_evaluation_output(ev, rubric, obj.model_dump())
        if not errs:
            return out, []
        errors.extend(f"attempt {attempt}: {e}" for e in errs)
    return None, errors


# --------------------------------------------------------------------------- task handlers
def handle_evaluate(ctx: AppContext, s: Session, task: AgentTask) -> None:
    run = s.get(EvaluationRun, task.payload["evaluation_run_id"])
    if run is None:
        return
    status = E(run.status)
    if status in (E.EVALUATION_COMPLETED, E.PDF_GENERATION_PENDING):
        _queue_pdf(s, ctx, run)  # duplicate delivery after a crash: continue, never re-run Gemini
        return
    if status not in (E.EVALUATION_PENDING, E.EVIDENCE_COLLECTION_PENDING, E.EVIDENCE_VALIDATION_PENDING,
                      E.EVALUATION_IN_PROGRESS, E.EVALUATION_VALIDATION_PENDING):
        log.info("Evaluation %s already %s - duplicate task ignored", run.id, run.status)
        return
    if status == E.EVALUATION_PENDING:
        set_eval_state(s, run, E.EVIDENCE_COLLECTION_PENDING, reason="started", event="EVALUATION_STARTED")
    run.started_at = run.started_at or utcnow()

    # ---- rubric (pinned to the interview)
    rubric = _pinned_rubric(s, run.interview_session_id) or run.rubric_snapshot or None
    if not rubric:
        r = get_approved_evaluation_rubric(s, run.job_id, run.interview_round_id)
        rubric = _rubric_snapshot(r) if r else None
    if not rubric:
        _review_required(s, ctx, run, "RUBRIC_MISSING", "No approved evaluation rubric is configured for this role. "
                         "An admin/owner must configure an approved rubric (config/evaluation_rubrics.json).",
                         incident=("EVALUATION_RUBRIC_MISSING", "SEV-2", "CONFIG"))
        return
    run.rubric_id, run.rubric_version, run.rubric_snapshot = rubric["rubric_id"], rubric["version"], rubric

    # ---- evidence
    try:
        ev = get_completed_interview_evidence(s, ctx, run.interview_session_id)
    except EvidenceNotReady as e:
        if task.attempts >= task.max_attempts:
            _review_required(s, ctx, run, "EVIDENCE_INCOMPLETE", f"Interview artifacts are incomplete: {e}",
                             incident=("EVALUATION_EVIDENCE_MISSING", "SEV-3", "DATA_INTEGRITY"))
            return
        raise
    done = s.scalar(select(EvaluationRun.id).where(
        EvaluationRun.interview_session_id == run.interview_session_id, EvaluationRun.id != run.id,
        EvaluationRun.artifact_version == ev["artifact_version"], EvaluationRun.rubric_version == rubric["version"],
        EvaluationRun.status.not_in([E.EVALUATION_FAILED.value, E.EVALUATION_REVIEW_REQUIRED.value])))
    if done and not task.payload.get("force"):
        log.info("Evaluation for %s with artifact version %s already exists (%s)", run.interview_session_id,
                 ev["artifact_version"], done)
    run.artifact_version = ev["artifact_version"]
    run.evidence_refs = ev["evidence_ids"]
    run.evidence_summary = {"questions_presented": ev["phase3"]["questions_presented"],
                            "questions_answered": ev["phase3"]["questions_answered"],
                            "coding_presented": ev["coding_presented"], "coding_missing": ev["coding_missing"],
                            "missing_count": len(ev["missing_evidence"]),
                            "transcript_warning_count": len(ev["transcript_warnings"]),
                            "phase3_overall_pct": ev["phase3"]["overall_pct"]}
    set_eval_state(s, run, E.EVIDENCE_VALIDATION_PENDING, reason="evidence collected")
    if ev["coding_missing"]:
        _incident(s, ctx, "CODING_ARTIFACT_MISSING", "SEV-3", "DATA_INTEGRITY", run,
                  "Coding question presented but its submission/execution result is not persisted; coding "
                  "assessment marked INCOMPLETE.")
    set_eval_state(s, run, E.EVALUATION_IN_PROGRESS, reason="calling model")

    # ---- model
    try:
        out, errs = run_gemini_evaluation(s, ctx, run, ev, rubric)
    except GeminiUnavailable:
        set_eval_state(s, run, E.EVIDENCE_VALIDATION_PENDING, reason="Gemini unavailable - retry with backoff")
        raise
    set_eval_state(s, run, E.EVALUATION_VALIDATION_PENDING, reason="validating output")
    if out is None:
        run.validation_errors = errs[-20:]
        _review_required(s, ctx, run, "INVALID_MODEL_OUTPUT",
                         "The model output failed validation after the bounded retries: " + "; ".join(errs[-3:]),
                         incident=("EVALUATION_OUTPUT_INVALID", "SEV-3", "EXTERNAL_DEPENDENCY"))
        return

    # ---- persist
    out["weighted_score"] = _weighted(out["criteria"], rubric)
    run.output = out
    for c in out["criteria"]:
        s.add(EvaluationCriteriaResult(evaluation_run_id=run.id, application_id=run.application_id,
                                       interview_session_id=run.interview_session_id, criterion_id=c["criterion_id"],
                                       criterion_name=c["criterion_name"], assessment=c["assessment"],
                                       score=c["score"], evidence_references=c["evidence_references"],
                                       reasoning=c["reasoning"]))
    run.completed_at = utcnow()
    set_eval_state(s, run, E.EVALUATION_COMPLETED, reason="validated", event="EVALUATION_COMPLETED")
    _queue_pdf(s, ctx, run)


def _queue_pdf(s: Session, ctx: AppContext, run: EvaluationRun) -> None:
    if E(run.status) == E.EVALUATION_COMPLETED:
        set_eval_state(s, run, E.PDF_GENERATION_PENDING, reason="queue PDF")
    enqueue_task(s, "GENERATE_EVALUATION_PDF", {"evaluation_run_id": run.id},
                 idempotency_key=f"p4-pdf:{run.id}", application_id=run.application_id,
                 max_attempts=ctx.settings.evaluation_task_max_attempts)


def _incident(s: Session, ctx: AppContext, itype: str, sev: str, klass: str, run: EvaluationRun, summary: str) -> None:
    from app.agents import recovery
    recovery.capture_incident(s, ctx, incident_type=itype, service="evaluation_agent", severity=sev,
                              failure_class=klass, summary=summary, application_id=run.application_id,
                              interview_session_id=run.interview_session_id, fingerprint=f"{itype}:{run.id}")


def _review_required(s: Session, ctx: AppContext, run: EvaluationRun, code: str, reason: str, *,
                     incident: tuple[str, str, str] | None = None) -> None:
    run.review_reason = f"{code}: {reason}"[:2000]
    set_eval_state(s, run, E.EVALUATION_REVIEW_REQUIRED, reason=code, event="EVALUATION_REVIEW_REQUIRED")
    app = s.get(Application, run.application_id)
    if ctx.settings.consolidated_evaluation_email:
        # Review Update Part 2: the recruiter still gets the ONE consolidated e-mail (from the live evaluation data),
        # flagged with the reason - instead of a separate notice on top of it.
        from app.interview.consolidated_email import send_fallback, sent_rows
        had = bool(sent_rows(s, run.application_id, run.interview_session_id))
        rows = send_fallback(s, ctx, run.interview_session_id, reason=code.lower(),
                             note=f"The detailed rubric evaluation needs human review ({code}). The scores above "
                                  "come from the live interview evaluation.")
        if rows and not had:
            if incident:
                _incident(s, ctx, incident[0], incident[1], incident[2], run, reason)
            return
    notify_admins(s, ctx, title=f"Evaluation needs human review - {run.application_id} ({code})",
                  body=(f"The Evaluation Agent could not produce a validated evaluation for interview "
                        f"{run.interview_session_id} (evaluation {run.id}).\n\nReason: {reason[:1200]}\n\n"
                        "No evaluation was fabricated and nothing was sent to the candidate. Review the interview on "
                        f"the dashboard: {ctx.settings.app_base_url}/dashboard/{run.application_id}"),
                  key=f"review:{run.id}", application=app)
    if incident:
        _incident(s, ctx, incident[0], incident[1], incident[2], run, reason)


# --------------------------------------------------------------------------- PDF + storage + admin email
def generate_evaluation_pdf(s: Session, ctx: AppContext, run: EvaluationRun) -> EvaluationReport:
    from app.agents.evaluation_pdf import build_evaluation_pdf_bytes
    ver = run.evaluation_version
    rep = s.scalar(select(EvaluationReport).where(EvaluationReport.evaluation_run_id == run.id,
                                                  EvaluationReport.report_version == ver))
    if rep is not None and rep.status == "STORED":
        return rep  # idempotent: never a duplicate PDF
    if rep is None:
        rep = EvaluationReport(id=new_id("EVP"), evaluation_run_id=run.id, application_id=run.application_id,
                               interview_session_id=run.interview_session_id, report_version=ver,
                               structured_result=run.output)
        s.add(rep)
        s.flush()
    rep.generation_attempts = (rep.generation_attempts or 0) + 1
    ev = get_completed_interview_evidence(s, ctx, run.interview_session_id)
    out = run.output
    p3 = ev["phase3"]
    info = {
        "candidate_name": ev["candidate_name"], "job_title": ev["job_title"], "round_name": ev["round_name"],
        "interview_date": ev["interview_date"], "duration_minutes": ev["duration_minutes"],
        "questions_presented": p3["questions_presented"], "questions_answered": p3["questions_answered"],
        "rubric_name": (run.rubric_snapshot or {}).get("name"), "scale_max": float((run.rubric_snapshot or {}).get("scale_max") or 10),
        "evaluation_run_id": run.id, "model_name": run.model_name, "prompt_version": run.prompt_version,
        "phase3_score": f"{p3['total_score']}/{p3['max_score']} ({p3['overall_pct']}%)" if p3.get("max_score") else "-",
        "weighted_score_text": (f"{out.get('weighted_score')} / {float((run.rubric_snapshot or {}).get('scale_max') or 10):g}"
                                if out.get("weighted_score") is not None else "not computable from evidence"),
        "evidence_excerpts": ev["excerpts"][:25],
        "coding_limitations": ([f"Execution timed out for {r['run_id']}" for r in ev["sandbox_runs"] if r["timed_out"]]
                               + ["Coding artifact missing - assessment INCOMPLETE"] if ev["coding_missing"] else
                               [f"Execution timed out for {r['run_id']}" for r in ev["sandbox_runs"] if r["timed_out"]]),
    }
    pdf = build_evaluation_pdf_bytes(info, out, report_version=ver)
    rep.status = "GENERATED"
    key = f"evaluations/{run.interview_session_id}/evaluation_{run.id}_v{ver}.pdf"
    ctx.storage.put(key, pdf, "application/pdf")  # raises on storage outage -> task retried, evaluation kept
    rep.pdf_storage_key, rep.pdf_sha256 = key, hashlib.sha256(pdf).hexdigest()
    rep.status, rep.generated_at, rep.last_error = "STORED", utcnow(), None
    s.flush()
    return rep


def handle_generate_pdf(ctx: AppContext, s: Session, task: AgentTask) -> None:
    run = s.get(EvaluationRun, task.payload["evaluation_run_id"])
    if run is None or E(run.status) not in (E.PDF_GENERATION_PENDING, E.PDF_GENERATED):
        return
    if E(run.status) == E.PDF_GENERATION_PENDING:
        rep = generate_evaluation_pdf(s, ctx, run)
        set_eval_state(s, run, E.PDF_GENERATED, reason=f"report {rep.id} stored", event="EVALUATION_PDF_GENERATED")
    send_evaluation_to_admin(s, ctx, run)


def send_evaluation_to_admin(s: Session, ctx: AppContext, run: EvaluationRun) -> AdminDecisionRequest | None:
    from app.agents.communication import enqueue_email
    st = ctx.settings
    if E(run.status) != E.PDF_GENERATED:
        return None
    rep = s.scalar(select(EvaluationReport).where(EvaluationReport.evaluation_run_id == run.id,
                                                  EvaluationReport.status == "STORED")
                   .order_by(EvaluationReport.report_version.desc()))
    app = s.get(Application, run.application_id)
    job = s.get(JobOpening, run.job_id) if run.job_id else None
    configured = list(st.evaluation_admins)
    unauthorized = [a for a in configured if a not in st.approver_allowlist]
    if unauthorized:
        from app.agents import recovery
        recovery.capture_incident(s, ctx, incident_type="UNAUTHORIZED_ADMIN_RECIPIENT", service="evaluation_agent",
                                  severity="SEV-2", failure_class="SECURITY",
                                  summary=f"Evaluation result NOT sent to {len(unauthorized)} configured recipient(s) "
                                          "that are not in APPROVER_ALLOWLIST (configuration/security issue).",
                                  application_id=run.application_id, fingerprint=f"unauth-admin:{run.id}")
    reviewers = authorized_admins(ctx)
    job_reviewers = [r.lower() for r in (job.authorized_reviewers or [])] if job else []
    if job_reviewers and any(r in job_reviewers for r in reviewers):
        reviewers = [r for r in reviewers if r in job_reviewers]
    if not reviewers:
        run.review_reason = "NO_AUTHORIZED_ADMIN: no authorized admin recipient configured"
        if st.consolidated_evaluation_email:  # still tell the round's recruiters - once
            from app.interview.consolidated_email import send_fallback
            send_fallback(s, ctx, run.interview_session_id, reason="no_authorized_admin",
                          note="No authorized evaluation admin is configured, so decision links are not included. "
                               "Decide on the dashboard.")
        return None
    adr = s.scalar(select(AdminDecisionRequest).where(AdminDecisionRequest.evaluation_run_id == run.id))
    if adr is None:
        adr = AdminDecisionRequest(id=new_id("ADR"), application_id=run.application_id, evaluation_run_id=run.id,
                                   evaluation_report_id=rep.id, report_version=rep.report_version,
                                   reviewers=reviewers, status="PENDING",
                                   expires_at=utcnow() + timedelta(hours=st.evaluation_decision_expiry_hours))
        s.add(adr)
        s.flush()
    if st.consolidated_evaluation_email:
        return _send_consolidated_phase4(s, ctx, run, rep, adr)
    out = run.output or {}
    ev_sum = run.evidence_summary or {}
    warnings = (out.get("missing_evidence") or [])[:5] + (out.get("transcript_warnings") or [])[:3]
    base_vars = {
        "candidate_name": _cand_name(s, app), "candidate_ref": run.candidate_id or "-",
        "application_ref": run.application_id, "job_title": (job.title if job else "") or "-",
        "round_name": (s.get(InterviewRound, run.interview_round_id).name
                       if s.get(InterviewRound, run.interview_round_id) else "-"),
        "session_ref": run.interview_session_id,
        "completed_at": (run.completed_at or utcnow()).strftime("%Y-%m-%d %H:%M"),
        "rubric_name": (run.rubric_snapshot or {}).get("name", "-"), "rubric_ref": run.rubric_id or "-",
        "rubric_version": run.rubric_version or "-",
        "phase3_score": f"{ev_sum.get('phase3_overall_pct')}%" if ev_sum.get("phase3_overall_pct") is not None else "-",
        "phase4_score": (f"{out.get('weighted_score')} / {float((run.rubric_snapshot or {}).get('scale_max') or 10):g}"
                         if out.get("weighted_score") is not None else "not computable"),
        "summary": out.get("overall_summary") or "-",
        "warnings": "\n".join(f"- {w}" for w in warnings) or "- none",
        "recommendation": out.get("recommendation") or "-", "decision_ref": adr.id,
        "expires_at": adr.expires_at.strftime("%Y-%m-%d %H:%M"),
        "dashboard_url": f"{st.app_base_url}/dashboard/{run.application_id}",
    }
    for to in reviewers:
        tok = {a: p4_token(ctx, "EVAL", adr.id, run.application_id, to, a, adr.report_version, adr.expires_at)
               for a in ADMIN_DECISIONS}
        view = p4_token(ctx, "VIEW", rep.id, run.application_id, to, "VIEW", adr.report_version, adr.expires_at)
        variables = {**base_vars,
                     "approve_url": link(ctx, "/phase4/decision", tok["APPROVE_ONBOARDING"]),
                     "decline_url": link(ctx, "/phase4/decision", tok["DECLINE_ONBOARDING"]),
                     "review_url": link(ctx, "/phase4/decision", tok["REQUEST_REVIEW"]),
                     "clarify_url": link(ctx, "/phase4/decision", tok["REQUEST_CLARIFICATION"]),
                     "dashboard_url": link(ctx, "/phase4/evaluation/report.pdf", view),
                     "dashboard_page_url": f"{(ctx.settings.app_base_url or 'http://127.0.0.1:8000').rstrip('/')}/dashboard/{run.application_id}",
                     "email_token": p4_token(ctx, "EVAL", adr.id, run.application_id, to, "ANY",
                                             adr.report_version, adr.expires_at)}
        enqueue_email(s, ctx, template_key="p4_evaluation_admin", to_addr=to, variables=variables,
                      idempotency_key=f"p4-eval-admin:{run.id}:v{rep.report_version}:{to}", category="EVALUATION",
                      application=app, use_application_thread=False, on_sent_action=f"P4_EVAL_SENT:{run.id}",
                      attachments=[{"path": rep.pdf_storage_key, "storage_key": rep.pdf_storage_key,
                                    "filename": f"evaluation_{run.application_id}_v{rep.report_version}.pdf",
                                    "mime": "application/pdf"}])
    set_eval_state(s, run, E.ADMIN_EMAIL_PENDING, reason=f"admin email queued to {len(reviewers)} reviewer(s)")
    return adr


def _send_consolidated_phase4(s: Session, ctx: AppContext, run: EvaluationRun, rep: EvaluationReport,
                              adr: AdminDecisionRequest) -> AdminDecisionRequest:
    """Review Update Part 2: Phase 4 result goes out inside the single consolidated evaluation e-mail."""
    from app.interview.consolidated_email import send_consolidated, sent_rows
    sess = s.get(InterviewSession, run.interview_session_id)
    prior = sent_rows(s, run.application_id, run.interview_session_id)
    send_consolidated(s, ctx, sess, trigger="phase4", run=run, report=rep, adr=adr)
    set_eval_state(s, run, E.ADMIN_EMAIL_PENDING, reason="consolidated evaluation e-mail queued")
    if prior:
        # The consolidated e-mail already went out (fallback) - never a second one. The rubric result and the
        # decision request are on the dashboard.
        set_eval_state(s, run, E.ADMIN_EMAIL_SENT, reason=f"consolidated e-mail already sent ({prior[0].id})",
                       event="EVALUATION_EMAIL_SENT")
        set_eval_state(s, run, E.ADMIN_REVIEW_PENDING, reason="awaiting authorized admin decision (dashboard)")
    return adr


def _cand_name(s: Session, app: Application | None) -> str:
    from app.agents.communication import safe_name
    c = s.get(Candidate, app.candidate_id) if app and app.candidate_id else None
    return safe_name(c.full_name if c else None)


def _on_eval_email_sent(s: Session, ctx: AppContext, row) -> None:  # noqa: ANN001
    run = s.get(EvaluationRun, row.on_sent_action.split(":", 1)[1])
    if run is None:
        return
    if E(run.status) == E.ADMIN_EMAIL_PENDING:
        set_eval_state(s, run, E.ADMIN_EMAIL_SENT, reason=f"delivered to {row.to_addr}", event="EVALUATION_EMAIL_SENT")
        set_eval_state(s, run, E.ADMIN_REVIEW_PENDING, reason="awaiting authorized admin decision")
    p4_event(s, "EVALUATION_EMAIL_DELIVERED", application_id=run.application_id, agent="evaluation_agent",
             payload={"evaluation_run_id": run.id, "outbox_id": row.id, "recipient": row.to_addr},
             idempotency_key=f"p4-eval-delivered:{row.id}")


# --------------------------------------------------------------------------- admin decisions
class DecisionResult(BaseModel):
    ok: bool
    status_code: int = 200
    message: str
    decision_id: str | None = None
    onboarding_request_id: str | None = None
    missing_fields: list[str] = Field(default_factory=list)


EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[A-Za-z]{2,}$")


def validate_onboarding_details(ctx: AppContext, details: dict | None) -> tuple[dict, list[str]]:
    """Only admin-provided values are kept; missing required details are reported, never invented."""
    clean: dict = {}
    for k, v in (details or {}).items():
        if not isinstance(k, str):
            continue
        key = k.strip().lower()
        val = re.sub(r"[\r\x00]", "", str(v or "")).strip()[:1500]
        if val:
            clean[key] = val
    missing = [f for f in ctx.settings.onboarding_required_fields if not clean.get(f)]
    if clean.get("contact_email") and not EMAIL_RE.match(clean["contact_email"]):
        missing.append("contact_email (invalid address)")
    return clean, missing


def record_admin_decision(s: Session, ctx: AppContext, decision_request_id: str, approver_id: str, decision: str, *,
                          report_version: int, source: str = "LINK", token: str | None = None, note: str = "",
                          details: dict | None = None) -> DecisionResult:
    """Validate and record an authorized admin decision. The admin's decision is authoritative."""
    from app.agents import followup, recovery
    st = ctx.settings
    approver = (approver_id or "").strip().lower()
    decision = (decision or "").strip().upper()
    adr = s.get(AdminDecisionRequest, decision_request_id)
    if adr is None:
        return DecisionResult(ok=False, status_code=404, message="Decision request not found.")
    if decision not in ADMIN_DECISIONS:
        return DecisionResult(ok=False, status_code=400, message=f"Unknown decision '{decision}'.")
    if approver not in st.approver_allowlist or approver not in [r.lower() for r in adr.reviewers]:
        recovery.note_security_event(s, ctx, "UNAUTHORIZED_ADMIN_DECISION", f"decision attempt by non-reviewer on {adr.id}")
        return DecisionResult(ok=False, status_code=403, message="You are not an authorized reviewer for this result.")
    if token and s.scalar(select(AdminDecision.id).where(AdminDecision.token_hash == token_hash(token))):
        recovery.note_security_event(s, ctx, "APPROVAL_TOKEN_REPLAY", f"replayed decision token on {adr.id}")
        return DecisionResult(ok=False, status_code=409, message="This approval link has already been used.")
    if adr.status != "PENDING":
        return DecisionResult(ok=False, status_code=409,
                              message=f"This decision request is already {adr.status}; no further action was taken.")
    if utcnow() > adr.expires_at:
        adr.status = "EXPIRED"
        return DecisionResult(ok=False, status_code=410, message="This decision request has expired.")
    if int(report_version) != int(adr.report_version):
        return DecisionResult(ok=False, status_code=409, message="This link is for an older report version.")
    run = s.get(EvaluationRun, adr.evaluation_run_id)
    newer = s.scalar(select(EvaluationRun.id).where(EvaluationRun.interview_session_id == run.interview_session_id,
                                                    EvaluationRun.evaluation_version > run.evaluation_version))
    if newer:
        adr.status = "SUPERSEDED"
        return DecisionResult(ok=False, status_code=409, message="A newer evaluation supersedes this report.")
    app = s.get(Application, adr.application_id)
    if app is None or app.state in ("WITHDRAWN", "CLOSED", "REJECTED"):
        return DecisionResult(ok=False, status_code=409,
                              message=f"Application is {app.state if app else 'missing'}; no onboarding is possible.")
    clean_details: dict = {}
    if decision == "APPROVE_ONBOARDING":
        clean_details, missing = validate_onboarding_details(ctx, details)
        if missing:
            return DecisionResult(ok=False, status_code=422, missing_fields=missing,
                                  message="Onboarding cannot be approved until these details are provided/approved: "
                                          + ", ".join(missing))
    dec = AdminDecision(id=new_id("ADD"), decision_request_id=adr.id, application_id=adr.application_id,
                        evaluation_run_id=adr.evaluation_run_id, report_version=adr.report_version,
                        decision=decision, approver=approver, source=source,
                        token_hash=token_hash(token) if token else None, note=(note or "")[:2000],
                        onboarding_details=clean_details)
    s.add(dec)
    adr.status, adr.decided_at = "DECIDED", utcnow()
    s.flush()
    res = DecisionResult(ok=True, message="", decision_id=dec.id)
    base = {"decision_id": dec.id, "decision_request_id": adr.id, "evaluation_run_id": run.id,
            "report_version": adr.report_version, "approver": approver, "source": source}
    if decision == "APPROVE_ONBOARDING":
        onb = followup.create_onboarding_request(s, ctx, app, clean_details, dec, run)
        res.onboarding_request_id = onb.id
        res.message = (f"Onboarding approved. The onboarding invitation ({onb.id}) will be sent to the candidate using "
                       "only the details you approved.")
        p4_event(s, "ADMIN_ONBOARDING_APPROVED", application_id=app.id, actor=approver, agent="evaluation_agent",
                 payload={**base, "onboarding_request_id": onb.id}, message=f"Onboarding approved by {approver}")
    elif decision == "DECLINE_ONBOARDING":
        res.message = "Decision recorded: onboarding declined. No onboarding invitation will be sent."
        for onb in followup.open_requests(s, app.id):  # a newer decision supersedes any unsent approval
            followup.revoke_onboarding_approval(s, ctx, onb.id, approver, reason="superseded by decline decision")
        p4_event(s, "ADMIN_ONBOARDING_DECLINED", application_id=app.id, actor=approver, agent="evaluation_agent",
                 payload=base, message=f"Onboarding declined by {approver}")
    elif decision == "REQUEST_REVIEW":
        run.human_review_status = "HUMAN_REVIEW_REQUIRED"
        res.message = "Further human review requested. The existing report is preserved."
        p4_event(s, "EVALUATION_HUMAN_REVIEW_REQUESTED", application_id=app.id, actor=approver,
                 agent="evaluation_agent", payload={**base, "note": (note or "")[:300]})
        notify_admins(s, ctx, title=f"Further review requested - {app.id}",
                      body=f"{approver} requested further human review of evaluation {run.id} (report v"
                           f"{adr.report_version}). The report is preserved; no candidate action has been taken.\n"
                           f"Note: {note or '-'}", key=f"review-req:{dec.id}", application=app)
    else:  # REQUEST_CLARIFICATION
        rnd = s.get(InterviewRound, run.interview_round_id)
        owner = (rnd.coordinator or "").lower() if rnd else ""
        owner = owner if owner in authorized_admins(ctx) else approver
        run.human_review_status = "CLARIFICATION_REQUESTED"
        res.message = f"Clarification requested and assigned to {owner}."
        p4_event(s, "ADMIN_CLARIFICATION_REQUESTED", application_id=app.id, actor=approver, agent="evaluation_agent",
                 payload={**base, "owner": owner, "note": (note or "")[:300]})
        notify_admins(s, ctx, title=f"Clarification assigned to you - {app.id}",
                      body=f"{approver} requested clarification on evaluation {run.id}.\nNote: {note or '-'}\n"
                           "Please review the interview evidence on the dashboard.", key=f"clarify:{dec.id}",
                      application=app, recipients=[owner])
    return res


def evaluation_maintenance(ctx: AppContext) -> None:
    """Admin reminder (once) and expiry for open decision requests; completed-interview sweep."""
    st = ctx.settings
    now = utcnow()
    with ctx.db.session() as s:
        sweep_completed_interviews(s, ctx)
        if st.consolidated_evaluation_email:
            from app.interview.consolidated_email import sweep_delayed
            sweep_delayed(s, ctx)
        for adr in s.scalars(select(AdminDecisionRequest).where(AdminDecisionRequest.status == "PENDING")).all():
            app = s.get(Application, adr.application_id)
            if now > adr.expires_at:
                adr.status = "EXPIRED"
                p4_event(s, "ADMIN_DECISION_EXPIRED", application_id=adr.application_id,
                         payload={"decision_request_id": adr.id})
                notify_admins(s, ctx, title=f"Evaluation decision expired without a response - {adr.application_id}",
                              body=f"Decision request {adr.id} expired. The candidate has NOT been contacted. "
                                   "Request a new evaluation version or decide from the dashboard.",
                              key=f"adr-expired:{adr.id}", application=app)
            elif adr.reminder_count == 0 and now >= adr.created_at + timedelta(hours=st.evaluation_admin_reminder_hours):
                adr.reminder_count = 1
                p4_event(s, "ADMIN_DECISION_REMINDER", application_id=adr.application_id,
                         payload={"decision_request_id": adr.id})
                notify_admins(s, ctx, title=f"Reminder: evaluation decision pending - {adr.application_id}",
                              body=f"Decision request {adr.id} is still awaiting your decision (expires "
                                   f"{adr.expires_at:%Y-%m-%d %H:%M} UTC). Use the links in the original evaluation "
                                   "email. The candidate will not be contacted until an authorized admin approves.",
                              key=f"adr-reminder:{adr.id}", application=app, recipients=list(adr.reviewers))


def register_hooks() -> None:
    from app.agents.communication import ON_SENT_HOOKS
    ON_SENT_HOOKS["P4_EVAL_SENT"] = _on_eval_email_sent


register_hooks()
