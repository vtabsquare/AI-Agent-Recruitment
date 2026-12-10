"""Review Update Part 2 / Section 4 - ONE consolidated evaluation e-mail per completed interview.

Before this change a completed live interview produced three recruiter e-mails (Phase 3 report, live evaluation
report and the Phase 4 rubric e-mail). With CONSOLIDATED_EVALUATION_EMAIL=true they are replaced by one compact
e-mail with six sections (Candidate Information, Technical Evaluation, Previous Work Experience, Overall Evaluation,
AI Recommendation, Recruiter Review) and the evaluation PDF(s) attached.

Who sends it (whichever happens first; the idempotency key makes every later trigger a no-op):
  * Phase 4 evaluation delivered (PDF stored)  -> e-mail with the rubric score, both PDFs and the decision links;
  * Phase 4 disabled                           -> sent straight from the live evaluation when the interview ends;
  * Phase 4 needs human review / has no authorised admin / has not delivered within
    CONSOLIDATED_EVAL_FALLBACK_MINUTES          -> sent from the live evaluation data.

Idempotency key: consolidated_eval:{application_id}:{interview_session_id}:{recipient}. One outbox row per
recipient, never more, whatever the number of retries or parallel triggers.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import (
    Application, Candidate, EmailOutbox, InterviewReport, InterviewRound, InterviewSession, JobOpening, utcnow,
)

log = logging.getLogger("agent.consolidated_email")

TEMPLATE_KEY = "consolidated_evaluation"


def enabled(ctx: AppContext) -> bool:
    return bool(getattr(ctx.settings, "consolidated_evaluation_email", False))


def key_prefix(application_id: str, session_id: str) -> str:
    return f"consolidated_eval:{application_id}:{session_id}"


def sent_rows(s: Session, application_id: str, session_id: str) -> list[EmailOutbox]:
    pre = key_prefix(application_id, session_id) + ":"
    return list(s.scalars(select(EmailOutbox).where(EmailOutbox.idempotency_key.like(pre + "%"))
                          .order_by(EmailOutbox.created_at)).all())


def recipients(s: Session, ctx: AppContext, app: Application | None, rnd: InterviewRound | None
               ) -> tuple[list[str], str]:
    """Authorised evaluation admins (job reviewers first) - otherwise the round's recruiters as before."""
    from app.agents.onboarding_workflow import _recruiter_recipients
    if app is not None:
        auth = _recruiter_recipients(s, ctx, app)
        if auth:
            return auth, "EVALUATION"
    out: list[str] = []
    for e in list(rnd.interviewers or [] if rnd else []) + ([rnd.coordinator] if rnd and rnd.coordinator else []) \
            + list(ctx.settings.scheduling_admins or []):
        em = (e or "").strip().lower()
        if em and "@" in em and em not in out:
            out.append(em)
    if not out:
        from app.interview.live_interview import _recruiter_email
        em = (_recruiter_email(ctx, rnd) or "").strip().lower()
        if em and "@" in em:
            out.append(em)
    return out, "INTERVIEWER"


def _live_eval(s: Session, ctx: AppContext, sess: InterviewSession) -> dict:
    rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sess.id))
    ev = ((rep.evaluation or {}).get("live_interview") if rep else None) or {}
    if ev.get("autopilot"):
        return ev
    try:  # non-live (or pre-update) sessions: compute it now from the recorded answers
        from app.interview.live_interview import LiveInterviewService
        return LiveInterviewService(ctx).build_live_evaluation(s, sess)
    except Exception as exc:  # pragma: no cover - defensive
        log.warning("Live evaluation unavailable for %s: %s", sess.id, str(exc)[:200])
        return ev


def _fmt10(v) -> str:  # noqa: ANN001
    return f"{v:g}/10" if isinstance(v, (int, float)) else "Not assessed"


def review_status(ap: dict, wf: dict) -> str:
    me = (wf or {}).get("manual_evaluation") or {}
    if me.get("final_decision"):
        return f"Completed - {me['final_decision']} by {me.get('reviewed_by') or 'recruiter'}"
    if wf.get("selected_at"):
        return "Completed - Selected"
    if wf.get("rejected_at"):
        return "Completed - Rejected"
    if not ap:
        return "Pending recruiter review"
    thr = ap.get("threshold_pct", 0)
    route = ap.get("route")
    if not ap.get("autopilot_enabled", True):
        return "Pending recruiter review (AI Auto-Pilot is off)"
    if route == "MANUAL_REVIEW":
        return f"Moved to Manual Review (score {ap.get('overall_pct')}% is at or above the {thr:g}% threshold)"
    if route == "INSUFFICIENT_EVIDENCE":
        return "Moved to Manual Review (not enough interview evidence to score)"
    return (f"Not required - score {ap.get('overall_pct')}% is below the {thr:g}% threshold; "
            "you can still review or override on the dashboard")


def build_variables(s: Session, ctx: AppContext, sess: InterviewSession, *, run=None, note: str = "") -> dict:  # noqa: ANN001
    from app.agents.onboarding_workflow import get_workflow_state
    st = ctx.settings
    app = s.get(Application, sess.application_id)
    cand = s.get(Candidate, app.candidate_id) if app and app.candidate_id else None
    job = s.get(JobOpening, app.job_id) if app and app.job_id else None
    live = _live_eval(s, ctx, sess)
    ap = live.get("autopilot") or {}
    cats = {c["key"]: c for c in ap.get("categories") or []}
    det = ap.get("technical_detail") or {}
    when = (sess.live_ended_at or sess.completed_at or utcnow())
    base = (st.app_base_url or "http://127.0.0.1:8000").rstrip("/")
    wf = get_workflow_state(app) if app else {}
    p4 = ""
    if run is not None and (run.output or {}).get("weighted_score") is not None:
        p4 = f"{run.output['weighted_score']} / {float((run.rubric_snapshot or {}).get('scale_max') or 10):g}"
    exp = cats.get("experience") or {}
    tech_rows = [(k, _fmt10(det.get(k))) for k in ("Technical Knowledge", "Practical Skills", "Problem-Solving")]
    if "Coding" in det:
        tech_rows.append(("Coding", _fmt10(det["Coding"])))
    tech_lines = "\n".join(f"  {k:<21}: {v}" for k, v in tech_rows)
    rationale = (ap.get("rationale") or [""])[0]
    return {
        "candidate_name": (cand.full_name if cand and cand.full_name else live.get("candidate_name")) or "Candidate",
        "job_title": (job.title if job else live.get("job_title")) or "-",
        "interview_date": when.strftime("%d %b %Y, %H:%M UTC"),
        "application_ref": sess.application_id,
        "session_ref": sess.id,
        "tech_rows": tech_rows,
        "tech_lines": tech_lines,
        "technical_pct": f"{cats['technical']['pct']}%" if (cats.get("technical") or {}).get("pct") is not None else "-",
        "experience_pct": f"{exp['pct']}%" if exp.get("pct") is not None else "Not assessed",
        "experience_summary": ap.get("experience_summary") or "-",
        "communication_pct": (f"{cats['communication']['pct']}%"
                              if (cats.get("communication") or {}).get("pct") is not None else "-"),
        "total_score": f"{ap.get('total_score', live.get('total_score', 0))}/{ap.get('max_score', live.get('max_score', 0))}",
        "average_score": f"{ap.get('average_score', live.get('average_score', 0))}/10",
        "overall_pct": f"{ap.get('overall_pct', live.get('overall_pct', 0))}%",
        "performance_category": ap.get("performance_category") or "-",
        "phase4_score": p4,
        "phase4_line": f"  Rubric score (Ph. 4)  : {p4}\n" if p4 else "",
        "ai_recommendation": ap.get("recommendation") or "Hold",
        "ai_reason": rationale,
        "recruiter_review": review_status(ap, wf),
        "note": note or "",
        "note_line": f"\nNote: {note}\n" if note else "",
        "dashboard_url": f"{base}/dashboard/{sess.application_id}",
        "decision_block": "",
        "decision_links": [],
        "email_token": "",
        "token_line": "",
        "decision_ref": "",
        "subject_ref": "",
        "expires_at": "",
    }


def send_consolidated(s: Session, ctx: AppContext, sess: InterviewSession, *, trigger: str, run=None,  # noqa: ANN001
                      report=None, adr=None, note: str = "") -> list[EmailOutbox]:  # noqa: ANN001
    """Queue the single consolidated e-mail (idempotent). Returns the outbox rows (existing ones on a retry)."""
    from app.agents.communication import enqueue_email
    existing = sent_rows(s, sess.application_id, sess.id)
    if existing:
        log.info("Consolidated evaluation e-mail for %s already queued (%s) - %s trigger ignored",
                 sess.id, existing[0].id, trigger)
        return existing
    app = s.get(Application, sess.application_id)
    rnd = s.get(InterviewRound, sess.interview_round_id)
    if adr is not None:
        to_list, category = [r.lower() for r in adr.reviewers], "EVALUATION"
    else:
        to_list, category = recipients(s, ctx, app, rnd)
    if not to_list:
        log.warning("No recruiter/admin recipient configured for the evaluation of %s", sess.id)
        return []
    base_vars = build_variables(s, ctx, sess, run=run, note=note)
    atts = []
    if sess.live_report_pdf_path:
        atts.append({"path": sess.live_report_pdf_path, "filename": f"live_interview_report_{sess.id}.pdf",
                     "mime": "application/pdf"})
    if report is not None and report.pdf_storage_key:
        atts.append({"path": report.pdf_storage_key, "storage_key": report.pdf_storage_key,
                     "filename": f"evaluation_{sess.application_id}_v{report.report_version}.pdf",
                     "mime": "application/pdf"})
    rows: list[EmailOutbox] = []
    for to in dict.fromkeys(to_list):
        variables = dict(base_vars)
        on_sent = None
        if adr is not None and run is not None and report is not None:
            variables.update(_decision_vars(ctx, adr, run, report, to))
            on_sent = f"P4_EVAL_SENT:{run.id}"
        try:
            row = enqueue_email(s, ctx, template_key=TEMPLATE_KEY, to_addr=to, variables=variables,
                                idempotency_key=f"{key_prefix(sess.application_id, sess.id)}:{to}",
                                category=category, application=app, use_application_thread=False,
                                on_sent_action=on_sent, attachments=atts or None)
        except Exception as exc:
            log.warning("Consolidated evaluation e-mail to %s not queued: %s", to, str(exc)[:200])
            continue
        if row is not None:
            rows.append(row)
    if rows:
        from app.services.workflow import record_event
        record_event(s, "CONSOLIDATED_EVALUATION_EMAIL_QUEUED", application_id=sess.application_id,
                     actor="evaluation", payload={"session_id": sess.id, "trigger": trigger,
                                                  "recipients": [r.to_addr for r in rows],
                                                  "outbox_ids": [r.id for r in rows]})
    return rows


def _decision_vars(ctx: AppContext, adr, run, report, to: str) -> dict:  # noqa: ANN001
    from app.agents.p4_common import link, p4_token
    from app.domain.phase4_states import ADMIN_DECISIONS
    tok = {a: p4_token(ctx, "EVAL", adr.id, run.application_id, to, a, adr.report_version, adr.expires_at)
           for a in ADMIN_DECISIONS}
    links = [("Approve", link(ctx, "/phase4/decision", tok["APPROVE_ONBOARDING"])),
             ("Decline", link(ctx, "/phase4/decision", tok["DECLINE_ONBOARDING"])),
             ("Request review", link(ctx, "/phase4/decision", tok["REQUEST_REVIEW"])),
             ("Request clarification", link(ctx, "/phase4/decision", tok["REQUEST_CLARIFICATION"]))]
    email_token = p4_token(ctx, "EVAL", adr.id, run.application_id, to, "ANY", adr.report_version, adr.expires_at)
    block = "  Decision links (personal, single use, expire {} UTC):\n".format(
        adr.expires_at.strftime("%Y-%m-%d %H:%M")) + "\n".join(f"    {k}: {u}" for k, u in links) + "\n"
    return {"decision_links": links, "decision_block": block, "email_token": email_token,
            "token_line": f"\nEVAL-DECISION-TOKEN: {email_token}\n", "decision_ref": adr.id,
            "subject_ref": f" [{adr.id}]", "expires_at": adr.expires_at.strftime("%Y-%m-%d %H:%M")}


# --------------------------------------------------------------------------- triggers
def on_live_report(s: Session, ctx: AppContext, sess: InterviewSession) -> list[EmailOutbox]:
    """Interview ended. Without Phase 4 the consolidated e-mail goes now; with Phase 4 it waits for the rubric."""
    if not enabled(ctx) or ctx.settings.evaluation_enabled:
        return []
    return send_consolidated(s, ctx, sess, trigger="live_report")


def send_fallback(s: Session, ctx: AppContext, session_id: str, *, reason: str, note: str = "") -> list[EmailOutbox]:
    if not enabled(ctx):
        return []
    sess = s.get(InterviewSession, session_id)
    if sess is None:
        return []
    return send_consolidated(s, ctx, sess, trigger=f"fallback:{reason}", note=note)


def sweep_delayed(s: Session, ctx: AppContext) -> int:
    """Phase 4 delayed: ended live interviews older than the fallback window without an e-mail get one now."""
    if not enabled(ctx):
        return 0
    from app.db.models import EvaluationRun
    cutoff = utcnow() - timedelta(minutes=max(1, int(ctx.settings.consolidated_eval_fallback_minutes)))
    since = utcnow() - timedelta(days=7)
    rows = s.scalars(select(InterviewSession).where(
        InterviewSession.meeting_status == "LIVE_ENDED", InterviewSession.live_ended_at <= cutoff,
        InterviewSession.live_ended_at >= since).limit(50)).all()
    n = 0
    for sess in rows:
        if sent_rows(s, sess.application_id, sess.id):
            continue
        run = s.scalar(select(EvaluationRun).where(EvaluationRun.interview_session_id == sess.id)
                       .order_by(EvaluationRun.evaluation_version.desc()))
        if run is not None and run.status in ("ADMIN_EMAIL_PENDING", "ADMIN_EMAIL_SENT", "ADMIN_REVIEW_PENDING"):
            continue
        if send_consolidated(s, ctx, sess, trigger="fallback:phase4_delayed",
                             note="The detailed rubric evaluation (Phase 4) is still in progress; it will appear on "
                                  "the dashboard when ready. No second e-mail will be sent."):
            n += 1
    return n
