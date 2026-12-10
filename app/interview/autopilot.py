"""Review Update Part 2 / Section 5 - AI Auto-Pilot: holistic weighted evaluation and routing.

Priority matrix (weights are configurable, see AI_WEIGHT_* in .env.example):

    Technical Skills (knowledge, practical/scenario, coding) ... Very High  (default 40)
    Previous Work & Project Experience ......................... High       (default 25)
    Problem-Solving ............................................ High       (default 25)
    Communication .............................................. Low        (default 10)
    Education .................................................. not scored (weight 0)

Scenario B (complete performance, not a single raw metric):
  * the overall score is the weighted average of the categories that have interview evidence;
  * communication can move the overall score by at most AI_COMMUNICATION_MAX_IMPACT_PCT points away from the
    core (technical + experience + problem-solving) score, so a strong technical candidate is not dragged down by
    communication style and a weak technical candidate is not inflated by soft skills;
  * a candidate whose technical score is below AI_CORE_TECHNICAL_MIN_PCT, or who has a critical gap (< 40%) in a
    core category, is never "Recommended" (at most "Hold").

Scenario A (routing):
  * overall >= AI_MANUAL_REVIEW_THRESHOLD_PCT -> Manual Review (recruiter makes the final decision);
  * below the threshold -> AI recommends Hold / Not Recommended; the evaluation stays visible on the dashboard and
    the recruiter can still review and override it. Nothing is ever sent to the candidate automatically.
"""
from __future__ import annotations

import logging
from typing import Any

log = logging.getLogger("agent.autopilot")

VERSION = "autopilot-v1"
PERFORMANCE_CATEGORIES = ("Excellent", "Good", "Average", "Poor")
RECOMMENDATIONS = ("Recommended", "Hold", "Not Recommended")
CRITICAL_GAP_PCT = 40.0
HOLD_BAND_PCT = 15.0  # below the threshold but within this band -> Hold instead of Not Recommended

GROUPS = (
    ("technical", "Technical Skills", "Very High"),
    ("experience", "Previous Work & Project Experience", "High"),
    ("problem_solving", "Problem-Solving", "High"),
    ("communication", "Communication [Low Weight]", "Low"),
)
CORE = ("technical", "experience", "problem_solving")
SECTION_GROUP = {
    "TECHNICAL": "technical", "SCENARIO": "technical", "CODING": "technical",
    "EXPERIENCE_PROJECT": "experience", "VERBAL": "experience",
    "PROBLEM_SOLVING": "problem_solving",
}
# Section 2 of the consolidated e-mail (Technical Evaluation) shows these sub-scores
TECH_DETAIL = (
    ("Technical Knowledge", ("TECHNICAL",)),
    ("Practical Skills", ("SCENARIO", "CODING")),
    ("Problem-Solving", ("PROBLEM_SOLVING",)),
    ("Coding", ("CODING",)),
)

MANUAL_REVIEW_STATUS = "Manual Review"
STATUS_FOR_ROUTE = {
    "AI_SELECTED": "Selected",
    "MANUAL_REVIEW": MANUAL_REVIEW_STATUS,
    "AI_HOLD": "AI Recommendation: Hold",
    "AI_NOT_RECOMMENDED": "Rejected",
    "INSUFFICIENT_EVIDENCE": "Manual Review",
}


def performance_category(pct: float) -> str:
    return "Excellent" if pct >= 85 else "Good" if pct >= 70 else "Average" if pct >= 50 else "Poor"


def _weights(st) -> dict[str, float]:  # noqa: ANN001
    return {"technical": float(st.ai_weight_technical), "experience": float(st.ai_weight_experience),
            "problem_solving": float(st.ai_weight_problem_solving),
            "communication": float(st.ai_weight_communication)}


def _section(q: dict) -> str:
    if (q.get("question_mode") or "VERBAL") == "CODING":
        return "CODING"
    sec = str(q.get("section") or "").upper()
    if sec in SECTION_GROUP:
        return sec
    cat = str(q.get("category") or "").lower()
    if "problem" in cat:
        return "PROBLEM_SOLVING"
    if any(k in cat for k in ("project", "experience", "verbal")):
        return "EXPERIENCE_PROJECT"
    if "scenario" in cat or "practical" in cat:
        return "SCENARIO"
    return "TECHNICAL"


def _avg(vals: list[float]) -> float | None:
    return round(sum(vals) / len(vals), 2) if vals else None


def _communication_score(q: dict) -> float:
    """Clarity of an answered verbal response (0-10): half answer quality, half completeness of the explanation.
    Speech-recognition confidence, accent and connectivity are never used."""
    words = len(str(q.get("candidate_answer") or "").split())
    completeness = min(10.0, words / 6.0)
    return 0.5 * float(q.get("marks") or 0) + 0.5 * completeness


def _feedback_points(per_question: list[dict], categories: list[dict], detail: dict,
                     low_thr: float, high_thr: float) -> tuple[list[str], list[str]]:
    strengths: list[str] = []
    weaknesses: list[str] = []
    for c in categories:
        if c["key"] == "education" or c["pct"] is None:
            continue
        if c["pct"] >= high_thr:
            strengths.append(f"Strong {c['label']} ({c['pct']}%)")
        elif c["pct"] >= low_thr:
            strengths.append(f"Adequate {c['label']} ({c['pct']}%)")
        else:
            weaknesses.append(f"Below target in {c['label']} ({c['pct']}%)")
    for name, score10 in (detail or {}).items():
        if score10 >= 7.5:
            strengths.append(f"Good {name} ({score10}/10)")
        elif score10 < 6.0:
            weaknesses.append(f"Needs improvement in {name} ({score10}/10)")
    unanswered = sum(1 for q in per_question if q.get("status") != "ANSWERED")
    if unanswered:
        weaknesses.append(f"{unanswered} unanswered question(s) scored 0/10")
    if not strengths and per_question:
        strengths.append("Completed interview questions with partial technical coverage")
    if not weaknesses and per_question:
        weaknesses.append("No major technical weaknesses identified")
    return strengths[:5], weaknesses[:5]


def weighted_evaluation(per_question: list[dict], settings, *, education: Any = None) -> dict:  # noqa: ANN001
    """Holistic weighted evaluation of the presented questions. `education` is accepted and ignored on purpose."""
    st = settings
    threshold = float(st.ai_manual_review_threshold_pct)
    auto_select_thr = float(getattr(st, "ai_auto_select_threshold_pct", 70.0))
    weights = _weights(st)
    marks: dict[str, list[float]] = {"technical": [], "experience": [], "problem_solving": []}
    by_section: dict[str, list[float]] = {}
    comm: list[float] = []
    for q in per_question:
        sec = _section(q)
        m = float(q.get("marks") or 0)
        marks[SECTION_GROUP.get(sec, "technical")].append(m)
        by_section.setdefault(sec, []).append(m)
        if sec != "CODING":
            comm.append(_communication_score(q) if q.get("status") == "ANSWERED" else 0.0)

    scores10: dict[str, float | None] = {k: _avg(v) for k, v in marks.items()}
    scores10["communication"] = _avg(comm)
    pct = {k: (round(v * 10, 1) if v is not None else None) for k, v in scores10.items()}

    categories = []
    for key, label, prio in GROUPS:
        n = len(marks[key]) if key in marks else len(comm)
        categories.append({"key": key, "label": label, "priority": prio, "weight": weights[key],
                           "score_10": scores10[key], "pct": pct[key], "questions": n})
    categories.append({"key": "education", "label": "Education", "priority": "Not scored", "weight": 0.0,
                       "score_10": None, "pct": None, "questions": 0})

    def _wavg(keys) -> float | None:  # noqa: ANN001
        num = den = 0.0
        for k in keys:
            if pct.get(k) is not None and weights[k] > 0:
                num += weights[k] * pct[k]
                den += weights[k]
        return round(num / den, 1) if den else None

    core_pct = _wavg(CORE)
    weighted_pct = _wavg(CORE + ("communication",))
    rationale: list[str] = []
    if core_pct is None:
        overall = weighted_pct or 0.0
    else:
        cap = float(st.ai_communication_max_impact_pct)
        delta = (weighted_pct if weighted_pct is not None else core_pct) - core_pct
        overall = round(core_pct + max(-cap, min(cap, delta)), 1)
        if abs(delta) > cap:
            rationale.append(
                f"Communication {'lowered' if delta < 0 else 'raised'} the score by only {cap:g} points (low weight)"
                " - the technical, project and problem-solving results decide the outcome.")

    total = int(sum(float(q.get("marks") or 0) for q in per_question))
    max_score = 10 * len(per_question)
    tech = pct.get("technical")
    critical = [lbl for key, lbl, _ in GROUPS[:3] if pct.get(key) is not None and pct[key] < CRITICAL_GAP_PCT]
    below = [lbl for key, lbl, _ in GROUPS[:3] if pct.get(key) is not None and pct[key] < threshold]
    strong = [lbl for key, lbl, _ in GROUPS[:3] if pct.get(key) is not None and pct[key] >= threshold]

    if not per_question:
        route, rec = "INSUFFICIENT_EVIDENCE", "Hold"
        rationale.append("No questions were presented, so there is no evidence to score. A recruiter must review.")
    elif overall > auto_select_thr:
        if tech is not None and tech < float(st.ai_core_technical_min_pct):
            route, rec = "MANUAL_REVIEW", "Hold"
            rationale.append(f"Technical score {tech}% is below the core minimum "
                             f"({st.ai_core_technical_min_pct:g}%); moved to Manual Review.")
        elif critical:
            route, rec = "MANUAL_REVIEW", "Hold"
            rationale.append("Critical gap in " + ", ".join(critical) + " requires Manual Review.")
        else:
            route, rec = "AI_SELECTED", "Recommended"
            rationale.append(f"Weighted score {overall}% is above {auto_select_thr:g}% — automatically selected by AI Auto-Pilot.")
    elif overall >= threshold:
        route = "MANUAL_REVIEW"
        if tech is not None and tech < float(st.ai_core_technical_min_pct):
            rec = "Hold"
            rationale.append(f"Technical score {tech}% is below the core minimum "
                             f"({st.ai_core_technical_min_pct:g}%); other strengths do not replace it.")
        elif critical:
            rec = "Hold"
            rationale.append("Critical gap in " + ", ".join(critical) + " needs the recruiter's attention.")
        else:
            rec = "Recommended"
            if strong and below:
                rationale.append("Strong in " + ", ".join(strong) + "; the minor weakness in " + ", ".join(below)
                                 + " does not outweigh the overall technical result.")
    else:
        route, rec = "AI_NOT_RECOMMENDED", "Not Recommended"
        if below:
            rationale.append("Below the expected level in " + ", ".join(below) + ".")
        else:
            rationale.append(f"Weighted score {overall}% is below {threshold:g}% — marked Not Selected.")

    if not rationale:
        rationale.append(f"Weighted score {overall}% against thresholds ({threshold:g}%–{auto_select_thr:g}%).")
    detail = {}
    for name, secs in TECH_DETAIL:
        vals = [m for sec in secs for m in by_section.get(sec, [])]
        if vals:
            detail[name] = round(sum(vals) / len(vals), 1)
    exp_qs = [q for q in per_question if _section(q) == "EXPERIENCE_PROJECT"]
    strengths, weaknesses = _feedback_points(per_question, categories, detail, threshold, auto_select_thr)
    return {
        "version": VERSION,
        "autopilot_enabled": bool(st.ai_autopilot_enabled),
        "threshold_pct": threshold,
        "auto_select_threshold_pct": auto_select_thr,
        "weights": {**weights, "education": 0.0},
        "categories": categories,
        "technical_detail": detail,  # 0-10 averages: Technical Knowledge / Practical Skills / Problem-Solving / Coding
        "experience_summary": _experience_summary(exp_qs, pct.get("experience")),
        "strengths": strengths,
        "weaknesses": weaknesses,
        "core_pct": core_pct,
        "weighted_pct": weighted_pct,
        "overall_pct": overall,
        "total_score": total,
        "max_score": max_score,
        "average_score": round(total / len(per_question), 2) if per_question else 0.0,
        "performance_category": performance_category(overall),
        "recommendation": rec,
        "route": route,
        "manual_review_required": route in ("MANUAL_REVIEW", "INSUFFICIENT_EVIDENCE"),
        "rationale": rationale[:4],
    }


def _experience_summary(qs: list[dict], pct: float | None) -> str:
    if not qs:
        return "No previous-work or project questions were asked in this interview."
    answered = [q for q in qs if q.get("status") == "ANSWERED"]
    good = [q for q in answered if (q.get("marks") or 0) >= 7]
    level = ("strong" if (pct or 0) >= 70 else "adequate" if (pct or 0) >= 50 else "limited")
    return (f"{len(answered)} of {len(qs)} project / work-experience questions answered; {len(good)} with a strong "
            f"answer. Practical work experience shown: {level} ({pct if pct is not None else 0}%).")


# --------------------------------------------------------------------------- routing (Scenario A)
def apply_routing(s, ctx, app, ap: dict, *, session_id: str, actor: str = "ai_autopilot") -> str | None:  # noqa: ANN001
    """Record the AI outcome on the application's post-interview workflow and move it to Manual Review when the
    weighted score reaches the threshold. Idempotent; never overrides a recruiter decision; never contacts the
    candidate. Returns the workflow status that was set (or None when nothing changed)."""
    from app.agents.onboarding_workflow import (
        _append_history, _save_workflow_state, get_workflow_state, reject_candidate, select_candidate,
    )
    from app.db.models import utcnow
    from app.services.workflow import record_event

    if app is None:
        return None
    wf = get_workflow_state(app)
    summary = {k: ap.get(k) for k in ("overall_pct", "performance_category", "recommendation", "route",
                                       "threshold_pct", "auto_select_threshold_pct", "manual_review_required",
                                       "strengths", "weaknesses")}
    summary.update({"session_id": session_id, "evaluated_at": utcnow().strftime("%Y-%m-%d %H:%M UTC")})
    wf["ai_evaluation"] = summary
    decided = bool(wf.get("selected_at") or wf.get("rejected_at") or (wf.get("manual_evaluation") or {}).get(
        "final_decision"))
    new_status = None
    route = ap.get("route") or ""
    if ctx.settings.ai_autopilot_enabled and not decided and wf.get("ai_routed_session") != session_id:
        if route == "AI_SELECTED":
            _save_workflow_state(s, app, wf)
            select_candidate(
                s, ctx, app.id, actor=actor,
                note=(f"AI Auto-Pilot: weighted score {ap.get('overall_pct')}% "
                      f"(above {ap.get('auto_select_threshold_pct', 70):g}%) — automatically selected."),
            )
            wf = get_workflow_state(app)
            wf["ai_routed_session"] = session_id
            wf["ai_routed_at"] = summary["evaluated_at"]
            new_status = "Selected"
            record_event(s, "AI_AUTOPILOT_ROUTED", application_id=app.id, actor=actor,
                         payload={**summary, "status": new_status})
        elif route == "AI_NOT_RECOMMENDED":
            _save_workflow_state(s, app, wf)
            reject_candidate(
                s, ctx, app.id, actor=actor,
                note=(f"AI Auto-Pilot: weighted score {ap.get('overall_pct')}% "
                      f"(below {ap.get('threshold_pct', 60):g}%) — automatically marked Not Selected."),
            )
            wf = get_workflow_state(app)
            wf["ai_routed_session"] = session_id
            wf["ai_routed_at"] = summary["evaluated_at"]
            new_status = "Rejected"
            record_event(s, "AI_AUTOPILOT_ROUTED", application_id=app.id, actor=actor,
                         payload={**summary, "status": new_status})
        else:
            new_status = STATUS_FOR_ROUTE.get(route, None)
            if new_status:
                wf["status"] = new_status
                wf["ai_routed_session"] = session_id
                wf["ai_routed_at"] = summary["evaluated_at"]
                note = (f"AI Auto-Pilot: weighted score {ap.get('overall_pct')}% "
                        f"({ap.get('performance_category')}), recommendation {ap.get('recommendation')}; "
                        "moved to Manual Review for the recruiter's final decision.")
                _append_history(wf, new_status, actor, note)
                record_event(s, "AI_AUTOPILOT_ROUTED", application_id=app.id, actor=actor,
                             payload={**summary, "status": new_status})
    _save_workflow_state(s, app, wf)
    if new_status:
        try:
            from app.services.events_bus import publish_status
            publish_status(app.id, new_status, stage="EVALUATION",
                           detail=f"AI score {ap.get('overall_pct')}% - {ap.get('recommendation')}")
        except Exception:
            pass
    return new_status


# --------------------------------------------------------------------------- Section 6C: optional manual evaluation
FINAL_DECISIONS = {"APPROVE": "Approved / Selected", "REJECT": "Rejected", "HOLD": "On Hold"}


class ManualEvaluationError(ValueError):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def authorized_reviewers(ctx) -> set[str]:  # noqa: ANN001
    st = ctx.settings
    return {a.strip().lower() for a in list(st.approver_allowlist or []) + list(st.evaluation_admins or []) if a}


def record_manual_evaluation(s, ctx, app_id: str, session_id: str, *, reviewer: str, performance: str = "",  # noqa: ANN001
                             feedback: str = "", override: str = "", decision: str = "") -> dict:
    """Optional recruiter evaluation next to the AI result: category, feedback, recommendation override and the final
    decision. Approve -> existing Selected + Document Verification flow; Reject -> existing rejection flow;
    Hold -> status only. Overrides and final decisions need an authorized reviewer (APPROVER_ALLOWLIST /
    EVALUATION_ADMIN_ALLOWLIST) whenever such a list is configured."""
    from sqlalchemy import select

    from app.agents.onboarding_workflow import (
        _append_history, _save_workflow_state, get_workflow_state, reject_candidate, select_candidate,
    )
    from app.db.models import AdminDecisionRequest, Application, InterviewReport, utcnow
    from app.services.workflow import record_event

    reviewer = (reviewer or "").strip().lower()
    performance = (performance or "").strip().title()
    override = (override or "").strip()
    decision = (decision or "").strip().upper()
    feedback = (feedback or "").strip()[:2000]
    if not reviewer or "@" not in reviewer:
        raise ManualEvaluationError("Enter the reviewer's e-mail address.")
    if performance and performance not in PERFORMANCE_CATEGORIES:
        raise ManualEvaluationError(f"Performance category must be one of {', '.join(PERFORMANCE_CATEGORIES)}.")
    if override and override not in RECOMMENDATIONS:
        raise ManualEvaluationError(f"Recommendation must be one of {', '.join(RECOMMENDATIONS)}.")
    if decision and decision not in FINAL_DECISIONS:
        raise ManualEvaluationError("Final decision must be Approve, Reject or Hold.")
    if not (performance or feedback or override or decision):
        raise ManualEvaluationError("Nothing to save - choose a category, add feedback, override or decide.")
    allowed = authorized_reviewers(ctx)
    if (override or decision) and allowed and reviewer not in allowed:
        raise ManualEvaluationError("Only an authorized reviewer (APPROVER_ALLOWLIST / EVALUATION_ADMIN_ALLOWLIST) "
                                    "can override the AI recommendation or make the final decision.", 403)
    app = s.get(Application, app_id)
    if app is None:
        raise ManualEvaluationError("Application not found.", 404)
    rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == session_id,
                                                 InterviewReport.application_id == app_id))
    if rep is None:
        raise ManualEvaluationError("Interview report not found.", 404)
    ap = ((rep.evaluation or {}).get("live_interview") or {}).get("autopilot") or {}
    wf = get_workflow_state(app)
    now = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    prev = dict(wf.get("manual_evaluation") or {})
    if decision and prev.get("final_decision") and prev.get("final_decision_code") in ("APPROVE", "REJECT"):
        raise ManualEvaluationError(f"A final decision was already made ({prev['final_decision']}).", 409)
    me = {**prev, "reviewed_by": reviewer, "reviewed_at": now, "session_id": session_id,
          "ai_recommendation": ap.get("recommendation"), "ai_overall_pct": ap.get("overall_pct"),
          "ai_performance_category": ap.get("performance_category")}
    if performance:
        me["performance_category"] = performance
    if feedback:
        me["feedback"] = feedback
    if override:
        me["recommendation_override"] = override
        me["overridden"] = override != ap.get("recommendation")

    result: dict = {"outbox_ids": [], "status": wf.get("status")}
    if decision == "APPROVE":
        res = select_candidate(s, ctx, app_id, actor=reviewer, note=feedback)
        result["outbox_ids"] = list(res.get("outbox_ids") or [])
    elif decision == "REJECT":
        res = reject_candidate(s, ctx, app_id, actor=reviewer, note=feedback)
        result["outbox_ids"] = [x for x in [res.get("outbox_id")] if x]
    if decision:
        me.update({"final_decision": FINAL_DECISIONS[decision], "final_decision_code": decision,
                   "decided_at": now})
        # a dashboard decision closes the open Phase 4 decision request (its e-mail links stop working)
        for adr in s.scalars(select(AdminDecisionRequest).where(AdminDecisionRequest.application_id == app_id,
                                                                AdminDecisionRequest.status == "PENDING")).all():
            if decision in ("APPROVE", "REJECT") and reviewer in [r.lower() for r in adr.reviewers or []]:
                adr.status, adr.decided_at = "DECIDED", utcnow()
    wf = get_workflow_state(app)  # select/reject_candidate saved their own changes
    if decision == "HOLD":
        wf["status"] = "On Hold"
    note_bits = [f"category {performance}" if performance else "", f"AI recommendation overridden to {override}"
                 if override and me.get("overridden") else "", FINAL_DECISIONS[decision] if decision else ""]
    _append_history(wf, wf.get("status") or "Manual Review", reviewer,
                    "Manual evaluation: " + "; ".join(b for b in note_bits if b) if any(note_bits) else
                    "Manual evaluation feedback saved")
    wf["manual_evaluation"] = me
    _save_workflow_state(s, app, wf)
    rr = {**(rep.recruiter_review or {}), "reviewed_by": reviewer, "reviewed_at": now,
          "override_notes": feedback or (rep.recruiter_review or {}).get("override_notes", ""),
          "performance_category": me.get("performance_category"),
          "recommendation_override": me.get("recommendation_override"),
          "final_decision": me.get("final_decision")}
    rep.recruiter_review = rr
    rep.evaluation = {**(rep.evaluation or {}), "recruiter_review": rr}
    record_event(s, "MANUAL_EVALUATION_RECORDED", application_id=app_id, actor=reviewer,
                 payload={k: me.get(k) for k in ("performance_category", "recommendation_override", "overridden",
                                                 "final_decision", "ai_recommendation", "ai_overall_pct")})
    result["status"] = wf.get("status")
    result["manual_evaluation"] = me
    return result
