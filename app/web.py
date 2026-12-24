"""FastAPI web interface: Standardized Email-Based Recruitment Dashboard & Admin Role KB."""
from __future__ import annotations

import re
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import select, update

from app.agents.communication import dispatch_outbox, enqueue_email, safe_name
from app.context import AppContext
from app.db.models import (
    AgentTask, Application, ApprovalRequest, Candidate, CandidateDocument, ConversationContext,
    EmailAttachment, EmailMessage, EmailOutbox, InterviewSession, JobOpening, ScreeningResult, WorkflowEvent, utcnow,
)
from app.domain.states import AppState
from app.logging_setup import emit_activity, get_logger, start_cross_process_tailer
from app.orchestrator import Orchestrator
from app.services.approvals import verify_action_token, verify_review_token
from app.services.events_bus import publish_status, recent_events, subscribe_stream, unified_status
from app.services.role_kb import (
    EXPERIENCE_LEVELS, RoleKnowledgeEntry, ScoreWeightages, delete_role_kb, get_role_kb, list_role_kb, save_role_kb,
)
from app.services.workflow import record_event, transition

log = get_logger("web")

TEMPLATES_DIR = Path(__file__).resolve().parent / "web_templates"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

NA = "Not Available"
SCREENING_STATUSES = (
    "Accepted – Perfect Match",
    "Accepted – Partial Match",
    "Rejected – No Match",
    "Manual Review Required",
)


def _extract_standardized_fields(
    a: Application,
    cand: Candidate | None,
    job: JobOpening | None,
    src_email: EmailMessage | None,
    docs: list[CandidateDocument],
    sr: ScreeningResult | None,
    *,
    interview_completed: bool = False,
) -> dict[str, Any]:
    snap = a.profile_snapshot or {}
    prof = snap.get("profile") or (cand.profile if cand else {}) or {}
    role_scr = (sr.report or {}).get("role_screening") if sr else None

    cand_name = (cand.full_name if cand and cand.full_name else prof.get("candidate_name")) or NA
    cand_email = (cand.email if cand else a.reply_to_addr) or NA
    phone = (cand.phone if cand and cand.phone else prof.get("phone")) or NA
    location = prof.get("location") or NA

    if job is not None:
        job_role = job.title
    elif a.review_reason and "Role Not Identified" in a.review_reason:
        job_role = "Role Not Identified"
    else:
        job_role = "Role Not Identified"

    yrs = role_scr.get("total_experience_years") if role_scr else prof.get("total_experience_years")
    total_exp = f"{yrs:g} yrs" if yrs is not None else NA

    skills = prof.get("technical_skills") or []
    hist = prof.get("employment_history") or []
    current_company = NA
    prev_exp: list[str] = []
    for i, item in enumerate(hist):
        if not isinstance(item, dict):
            continue
        comp = item.get("company") or ""
        title = item.get("title") or ""
        dates = " – ".join(x for x in (item.get("start"), item.get("end")) if x)
        if i == 0 and comp:
            current_company = comp
        label = " | ".join(x for x in (title, comp, dates) if x)
        if label:
            prev_exp.append(label)

    edu_items = prof.get("education") or []
    education = [
        ", ".join(x for x in (e.get("degree"), e.get("institution"), e.get("year")) if x)
        for e in edu_items
        if isinstance(e, dict)
    ]
    education = [e for e in education if e]
    certifications = [c for c in (prof.get("certifications") or []) if isinstance(c, str) and c.strip()]

    primary_doc = next((d for d in docs if d.is_primary_resume), docs[0] if docs else None)
    received_at = src_email.received_at if src_email else a.created_at
    screening_status = (
        role_scr.get("screening_status") or role_scr.get("screening_recommendation")
        if role_scr
        else "Manual Review Required"
    )
    if a.state in {AppState.JOB_MATCH_REVIEW.value, AppState.IDENTITY_REVIEW.value}:
        screening_status = "Manual Review Required"

    approval_status = unified_status(a.state, role_scr)
    if approval_status == "Interview Scheduled" and interview_completed:
        approval_status = "Interview Completed"
    onb_wf_status = ((a.profile_snapshot or {}).get("onboarding_workflow") or {}).get("status")
    if onb_wf_status:
        approval_status = onb_wf_status

    return {
        "id": a.id,
        "state": a.state,
        "approval_status": approval_status,
        "source": a.source,
        "candidate_name": cand_name,
        "email": cand_email,
        "phone": phone,
        "location": location,
        "job_role": job_role,
        "job_id": a.job_id or "",
        "experience_level": (role_scr.get("candidate_experience_level") if role_scr else None) or NA,
        "total_experience": total_exp,
        "technical_skills": skills,
        "current_company": current_company,
        "previous_experience": prev_exp,
        "education": education,
        "certifications": certifications,
        "primary_doc": primary_doc,
        "doc_count": len(docs),
        "received_at": received_at,
        "matching_score": role_scr.get("resume_matching_score") if role_scr else (sr.weighted_score if sr else None),
        "matching_skills": role_scr.get("matching_skills", []) if role_scr else [],
        "related_skills": role_scr.get("related_skills", []) if role_scr else [],
        "missing_skills": role_scr.get("missing_skills", []) if role_scr else [],
        "ai_summary": role_scr.get("ai_screening_summary") if role_scr else NA,
        "recommendation": screening_status,
        "screening_status": screening_status,
        "screening_category": (role_scr.get("category") if role_scr else None) or screening_status,
        "role_screening": role_scr,
    }


def _application_rows(ctx: AppContext) -> list[dict[str, Any]]:
    with ctx.db.session() as s:
        apps = s.scalars(select(Application).order_by(Application.created_at.desc())).all()
        if not apps:
            return []
        cand_ids = {a.candidate_id for a in apps if a.candidate_id}
        job_ids = {a.job_id for a in apps if a.job_id}
        src_msg_ids = {a.source_message_id for a in apps if a.source_message_id}
        app_ids = [a.id for a in apps]

        cands = {c.id: c for c in s.scalars(select(Candidate).where(Candidate.id.in_(cand_ids))).all()} if cand_ids else {}
        jobs = {j.id: j for j in s.scalars(select(JobOpening).where(JobOpening.id.in_(job_ids))).all()} if job_ids else {}
        emails = {
            e.provider_message_id: e
            for e in s.scalars(select(EmailMessage).where(EmailMessage.provider_message_id.in_(src_msg_ids))).all()
        } if src_msg_ids else {}

        docs_by_app: dict[str, list[CandidateDocument]] = {}
        for d in s.scalars(
            select(CandidateDocument)
            .where(CandidateDocument.application_id.in_(app_ids))
            .order_by(CandidateDocument.created_at.desc())
        ).all():
            docs_by_app.setdefault(d.application_id, []).append(d)

        sr_by_app: dict[str, ScreeningResult] = {}
        for sr in s.scalars(
            select(ScreeningResult).where(
                ScreeningResult.application_id.in_(app_ids),
                ScreeningResult.superseded.is_(False),
            )
        ).all():
            sr_by_app[sr.application_id] = sr

        completed_app_ids = set(
            s.scalars(
                select(InterviewSession.application_id).where(
                    InterviewSession.application_id.in_(app_ids),
                    (InterviewSession.meeting_status == "LIVE_ENDED")
                    | InterviewSession.status.in_(("INTERVIEW_COMPLETED", "REPORT_READY")),
                )
            ).all()
        )

        return [
            _extract_standardized_fields(
                a,
                cands.get(a.candidate_id) if a.candidate_id else None,
                jobs.get(a.job_id) if a.job_id else None,
                emails.get(a.source_message_id),
                docs_by_app.get(a.id, []),
                sr_by_app.get(a.id),
                interview_completed=(a.id in completed_app_ids),
            )
            for a in apps
        ]


def _application_detail(ctx: AppContext, app_id: str) -> dict[str, Any] | None:
    with ctx.db.session() as s:
        a = s.get(Application, app_id)
        if not a:
            return None
        cand = s.get(Candidate, a.candidate_id) if a.candidate_id else None
        job = s.get(JobOpening, a.job_id) if a.job_id else None
        src_email = s.scalar(
            select(EmailMessage).where(EmailMessage.provider_message_id == a.source_message_id)
        )
        inbound_emails = s.scalars(
            select(EmailMessage)
            .where(EmailMessage.application_id == a.id, EmailMessage.direction == "IN")
            .order_by(EmailMessage.received_at.desc())
        ).all()
        docs = s.scalars(
            select(CandidateDocument)
            .where(CandidateDocument.application_id == a.id)
            .order_by(CandidateDocument.created_at.asc())
        ).all()
        sr = s.scalar(
            select(ScreeningResult).where(
                ScreeningResult.application_id == a.id,
                ScreeningResult.superseded.is_(False),
            )
        )
        events = s.scalars(
            select(WorkflowEvent).where(WorkflowEvent.application_id == a.id).order_by(WorkflowEvent.id)
        ).all()
        approvals = s.scalars(
            select(ApprovalRequest)
            .where(ApprovalRequest.application_id == a.id)
            .order_by(ApprovalRequest.created_at.desc())
        ).all()
        active_approval = next((ap for ap in approvals if ap.status == "PENDING"), None)
        interview_completed = bool(
            s.scalar(
                select(InterviewSession.id)
                .where(
                    InterviewSession.application_id == a.id,
                    (InterviewSession.meeting_status == "LIVE_ENDED")
                    | InterviewSession.status.in_(("INTERVIEW_COMPLETED", "REPORT_READY")),
                )
                .limit(1)
            )
        )
        std = _extract_standardized_fields(
            a, cand, job, src_email, list(reversed(docs)), sr, interview_completed=interview_completed
        )
        scheduling = _scheduling_view(s, a.id)
        if scheduling and (scheduling.get("has_scheduled") or scheduling.get("pending_selection")):
            # Review Update Part 1 / Section 2: story-based summary on the Confirmed Interview card
            try:
                from app.scheduling.candidate_brief import get_candidate_brief
                scheduling["candidate_summary"] = get_candidate_brief(ctx, s, a)
            except Exception as exc:  # never break the dashboard over the summary
                log.warning("Candidate summary unavailable for %s: %s", a.id, exc)
        phase3 = _phase3_view(s, a.id)
        from app.agents.onboarding_workflow import onboarding_view
        from app.db.models import EvaluationRun
        latest_eval = s.scalar(
            select(EvaluationRun)
            .where(EvaluationRun.application_id == a.id)
            .order_by(EvaluationRun.evaluation_version.desc())
            .limit(1)
        )
        eval_summary = None
        if latest_eval is not None:
            out = latest_eval.output or {}
            eval_summary = {
                "id": latest_eval.id,
                "status": latest_eval.status,
                "recommendation": out.get("recommendation") or "REVIEW_REQUIRED",
                "weighted_score": out.get("weighted_score"),
                "overall_summary": out.get("overall_summary") or "",
            }
        onboarding = onboarding_view(s, ctx, a, interview_completed=interview_completed)
        from app.agents.policy_agreement import get_active_policy_agreement
        _ag = get_active_policy_agreement(s, a.id)
        policy_agreement = {
            "approved": _ag is not None,
            "id": _ag.id if _ag else None,
            "version": _ag.policy_version if _ag else 0,
            "master_template_version": _ag.master_template_version if _ag else "vtab-policy-master-v1",
            "employment_type": _ag.employment_type if _ag else "",
            "filename": _ag.filename if _ag else "",
            "approved_by": _ag.approved_by if _ag else "",
            "approved_at": _ag.approved_at.strftime("%Y-%m-%d %H:%M UTC") if (_ag and _ag.approved_at) else "",
            "terms": dict(_ag.terms_json or {}) if _ag else {"designation": (job.title if job else "")},
        }
        ai_eval = _ai_evaluation_view(ctx, a, phase3)
        return {
            "ai_eval": ai_eval,
            "scheduling": scheduling,
            "phase3": phase3,
            "onboarding": onboarding,
            "policy_agreement": policy_agreement,
            "eval_summary": eval_summary,
            "app": a,
            "std": std,
            "candidate": cand,
            "job": job,
            "src_email": src_email,
            "inbound_emails": inbound_emails,
            "docs": docs,
            "screening": sr,
            "report": sr.report if sr else None,
            "events": events,
            "approvals": approvals,
            "active_approval": active_approval,
        }


def _ai_evaluation_view(ctx: AppContext, a: Application, phase3: dict | None) -> dict[str, Any] | None:
    """Review Update Part 2: AI Auto-Pilot result of the latest completed interview + the recruiter's review."""
    from app.agents.onboarding_workflow import get_workflow_state
    from app.interview.autopilot import FINAL_DECISIONS, PERFORMANCE_CATEGORIES, RECOMMENDATIONS
    from app.interview.consolidated_email import review_status
    for ps in (phase3 or {}).get("sessions") or []:
        ap = (ps.get("live_report") or {}).get("autopilot")
        if not ap:
            continue
        wf = get_workflow_state(a)
        me = wf.get("manual_evaluation") or {}
        return {
            "session_id": ps["id"], "ap": ap, "status": wf.get("status") or "",
            "review_status": review_status(ap, wf), "manual": me,
            "decided": bool(wf.get("selected_at") or wf.get("rejected_at")
                            or me.get("final_decision_code") in ("APPROVE", "REJECT")),
            "categories": PERFORMANCE_CATEGORIES, "recommendations": RECOMMENDATIONS,
            "decisions": FINAL_DECISIONS,
            "pdf_url": f"/dashboard/{a.id}/interview/{ps['id']}/live-report.pdf",
        }
    return None


def _phase3_view(s, app_id: str) -> dict[str, Any] | None:
    from app.db.models import CandidateQuestionSetSelection, Interview, InterviewReport, InterviewSession
    from app.interview.common_bank import common_bank_summary
    from app.interview.question_bank import ensure_both_sets_for_role
    app = s.get(Application, app_id)
    if app is None:
        return None
    scheduled_ivs = list(
        s.scalars(
            select(Interview)
            .where(Interview.application_id == app_id, Interview.status.in_(["SCHEDULED", "RESCHEDULED"]))
            .order_by(Interview.created_at.desc())
        ).all()
    )
    sessions = list(
        s.scalars(
            select(InterviewSession)
            .where(InterviewSession.application_id == app_id)
            .order_by(InterviewSession.created_at.desc())
        ).all()
    )
    available_sets = ensure_both_sets_for_role(s, job_id=app.job_id) if app.job_id else {}
    common_bank = common_bank_summary(s, job_id=app.job_id) if app.job_id else None
    cur_sel = s.scalar(
        select(CandidateQuestionSetSelection).where(
            CandidateQuestionSetSelection.application_id == app_id,
            CandidateQuestionSetSelection.is_active == True,  # noqa: E712
        )
    )
    role_cfg = get_role_kb(s, app.job_id) if app.job_id else None
    started = any(sess.status not in {"INTERVIEW_READY", "INVITATION_SENT"} for sess in sessions)
    sess_views = []
    for sess in sessions:
        rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sess.id))
        sess_views.append({
            "id": sess.id,
            "status": sess.status,
            "selected_set": sess.selected_set,
            "question_bank_version": sess.question_bank_version,
            "room_name": sess.jitsi_room_name,
            "meeting_status": getattr(sess, "meeting_status", None) or "SCHEDULED",
            "live_report": ((rep.evaluation or {}).get("live_interview") if rep else None),
            "report": {
                "id": rep.id,
                "summary": rep.summary,
                "evaluation": rep.evaluation,
                "recruiter_review": rep.recruiter_review,
            } if rep else None,
        })
    return {
        "can_launch": bool(scheduled_ivs),
        "has_confirmed_interview": bool(scheduled_ivs),
        "latest_interview_id": scheduled_ivs[0].id if scheduled_ivs else None,
        "common_bank": common_bank,
        "available_sets": available_sets,
        "current_selection": {
            "selected_set": cur_sel.selected_set,
            "version": cur_sel.question_bank_version,
            "status": cur_sel.status,
            "selected_by": cur_sel.selected_by,
            "selected_at": cur_sel.selected_at,
            "override_reason": cur_sel.override_reason,
        } if cur_sel else None,
        "interview_started": started,
        "required_skills": role_cfg.mandatory_skills if role_cfg else [],
        "sessions": sess_views,
    }


def _scheduling_view(s, app_id: str) -> dict[str, Any] | None:
    """Phase 2 panel data: attempts, offers (in the offer's timezone), interviews and lifecycle events."""
    from app.scheduling.core import get_application_scheduling_context, round_tz
    from app.scheduling.timeutil import fmt_range, resolve_tz
    from app.services.events_bus import unified_status
    sc = get_application_scheduling_context(s, app_id)
    if not sc or not sc.get("rounds"):
        return None
    rounds = {r.id: r for r in sc["rounds"]}
    slots = {x.id: x for x in sc["slots"]}
    reqs = [{"id": r.id, "attempt": r.attempt_number, "kind": r.kind, "status": r.status,
             "label": unified_status(r.status), "admin": r.assigned_admin,
             "round": rounds[r.interview_round_id].name,
             "preference": (r.candidate_preference or {}).get("summary", ""),
             "created": r.created_at} for r in sc["requests"]]
    offers = []
    for o in sc["offers"]:
        rnd = next((rounds[r.interview_round_id] for r in sc["requests"] if r.id == o.scheduling_request_id), None)
        tz = resolve_tz(o.display_timezone) or (round_tz(rnd) if rnd else None)
        offers.append({"id": o.id, "status": o.status, "expires": o.expires_at,
                       "options": [{"n": x["n"], "when": fmt_range(slots[x["slot_id"]].start_utc,
                                                                    slots[x["slot_id"]].end_utc, tz),
                                    "selected": x["slot_id"] == o.selected_slot_id}
                                   for x in o.options if x["slot_id"] in slots]})
    sessions = list(s.scalars(select(InterviewSession).where(InterviewSession.application_id == app_id)).all())
    completed_interview_ids = {
        sess.interview_id
        for sess in sessions
        if sess.meeting_status == "LIVE_ENDED" or sess.status in {"INTERVIEW_COMPLETED", "REPORT_READY"}
    }
    completed_round_ids = {
        sess.interview_round_id
        for sess in sessions
        if sess.meeting_status == "LIVE_ENDED" or sess.status in {"INTERVIEW_COMPLETED", "REPORT_READY"}
    }
    interviews = [{"id": iv.id, "status": "COMPLETED" if iv.id in completed_interview_ids else iv.status,
                   "round": rounds[iv.interview_round_id].name,
                   "when": fmt_range(iv.start_utc, iv.end_utc, round_tz(rounds[iv.interview_round_id])),
                   "meet_url": iv.meet_url, "event_id": iv.calendar_event_id} for iv in sc["interviews"]]
    events = [{"at": e.occurred_at, "type": e.event_type, "from": e.from_status, "to": e.to_status, "actor": e.actor}
              for e in sc["events"]][-40:]
    latest_pref = None
    for r in reversed(sc["requests"]):
        if r.candidate_preference:
            latest_pref = _format_candidate_pref(r.candidate_preference, rounds[r.interview_round_id].timezone, r.id)
            break
    return {"rounds": [{"name": r.name,
                        "status": "COMPLETED" if (r.id in completed_round_ids and r.status == "SCHEDULED") else r.status,
                        "interviewers": r.interviewers, "coordinator": r.coordinator,
                        "duration": r.duration_minutes, "type": r.interview_type, "tz": r.timezone}
                       for r in sc["rounds"]],
            "requests": reqs, "offers": offers, "interviews": interviews, "events": events, "latest_pref": latest_pref,
            "pending_selection": _pending_selection(s, app_id),
            "has_scheduled": any(iv.status == "SCHEDULED" for iv in sc["interviews"]),
            "round_tz": sc["rounds"][0].timezone if sc["rounds"] else ""}


def _pending_selection(s, app_id: str) -> dict | None:
    from app.scheduling.default_slots import pending_selection
    return pending_selection(s, app_id)


def _slot_ui(ctx: AppContext, s, rnd, app_obj, day: str | None = None) -> dict | None:
    """Calendar date picker payload: default daily slots of ``day`` with live cross-application availability."""
    if rnd is None:
        return None
    from app.scheduling.default_slots import SchedulingError as _SE, availability
    try:
        return availability(ctx, s, rnd, day or None, for_application_id=app_obj.id if app_obj else None)
    except _SE:
        return availability(ctx, s, rnd, None, for_application_id=app_obj.id if app_obj else None)


def _offer_options(s, offer, disp_tz) -> list[dict]:
    """Candidate-facing slot options; default slots are labelled Morning / Afternoon."""
    from app.db.models import AdminAvailabilitySlot
    from app.scheduling.timeutil import fmt_range
    out = []
    for opt in (offer.options or []):
        sl = s.get(AdminAvailabilitySlot, opt["slot_id"])
        if not sl:
            continue
        src = sl.source_text or ""
        kind = src.split(":")[1].title() if src.startswith("DEFAULT:") and src.count(":") >= 2 else ""
        out.append({"n": opt["n"], "slot_id": sl.id, "kind": kind,
                    "label": (f"{kind} – " if kind else "") + fmt_range(sl.start_utc, sl.end_utc, disp_tz)})
    return out


def _format_candidate_pref(pref: dict | None, fallback_tz: str = "Asia/Kolkata", request_id: str = "") -> dict | None:
    if not pref:
        return None
    from datetime import datetime as _dt
    raw = str(pref.get("raw") or pref.get("summary") or "").strip()
    tz_name = str(pref.get("tz") or fallback_tz or "Asia/Kolkata").strip()
    d_val = str(pref.get("date") or "").strip()
    t_val = str(pref.get("time") or "").strip()
    if not (d_val and t_val):
        m = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", raw)
        if m:
            d_val, t_val = m.group(1), m.group(2)
    d_disp, t_disp = d_val, t_val
    if d_val:
        try:
            d_disp = _dt.strptime(d_val, "%Y-%m-%d").strftime("%d %B %Y").lstrip("0")
        except ValueError:
            pass
    if t_val:
        try:
            t_disp = _dt.strptime(t_val, "%H:%M").strftime("%I:%M %p").lstrip("0")
        except ValueError:
            pass
    return {
        "request_id": request_id,
        "date": d_val,
        "time": t_val,
        "date_display": d_disp,
        "time_display": t_disp,
        "tz": tz_name,
        "raw": raw,
        "summary": str(pref.get("summary") or raw),
    }


def _sign_role_cookie(secret: str, role: str, subject: str) -> str:
    import hashlib
    import hmac
    payload = f"{role}:{subject}"
    sig = hmac.new(secret.encode(), ("cookie:" + payload).encode(), hashlib.sha256).hexdigest()[:32]
    return f"{payload}:{sig}"


def _verify_role_cookie(secret: str, value: str, expected_role: str) -> str | None:
    import hashlib
    import hmac
    parts = (value or "").split(":")
    if len(parts) != 3 or parts[0] != expected_role:
        return None
    payload, sig = f"{parts[0]}:{parts[1]}", parts[2]
    expected = hmac.new(secret.encode(), ("cookie:" + payload).encode(), hashlib.sha256).hexdigest()[:32]
    return parts[1] if hmac.compare_digest(expected, sig) else None


def _dashboard_stats(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(rows),
        "perfect": sum(1 for r in rows if r["screening_status"] == "Accepted – Perfect Match"),
        "partial": sum(1 for r in rows if r["screening_status"] == "Accepted – Partial Match"),
        "rejected": sum(1 for r in rows if r["screening_status"] == "Rejected – No Match"),
        # screening manual review + candidates the AI Auto-Pilot moved to Manual Review after the interview
        "manual_review": sum(1 for r in rows if r["screening_status"] == "Manual Review Required"
                             or r.get("approval_status") == "Manual Review"),
    }


def create_app(
    ctx: AppContext,
    orch: Orchestrator,
    *,
    enable_background_sync: bool = True,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        stop_event = threading.Event()
        sync_thread: threading.Thread | None = None
        if enable_background_sync:
            interval = max(2.0, float(ctx.settings.gmail_poll_interval_seconds))
            start_cross_process_tailer(ctx.settings.log_file, stop_event)

            def _sync_loop() -> None:
                log.info("Background email sync started (every %.0fs)", interval)
                while not stop_event.is_set():
                    did_work = False
                    try:
                        stats = orch.cycle()
                        did_work = any(stats.values())
                    except Exception as exc:
                        log.warning("Background sync cycle error: %s", exc)
                    if not did_work:
                        stop_event.wait(interval)

            sync_thread = threading.Thread(target=_sync_loop, name="vtab-email-sync", daemon=True)
            sync_thread.start()
        try:
            yield
        finally:
            stop_event.set()
            if sync_thread is not None:
                sync_thread.join(timeout=2.0)

    app = FastAPI(
        title=f"{ctx.settings.company_name} – Email Recruitment Portal",
        docs_url="/api/docs",
        lifespan=lifespan,
    )

    @app.middleware("http")
    async def log_requests(request: Request, call_next):
        import time
        path = request.url.path
        if path in ("/events/stream", "/api/live-events", "/health"):
            return await call_next(request)
        t0 = time.monotonic()
        try:
            response = await call_next(request)
            dur = int((time.monotonic() - t0) * 1000)
            if request.method != "GET" or response.status_code >= 400:
                emit_activity(
                    "WEB",
                    f"{request.method} {path} -> {response.status_code}",
                    "FAILED" if response.status_code >= 400 else "SUCCESS",
                    level="WARNING" if response.status_code >= 400 else "INFO",
                    duration_ms=dur,
                )
            return response
        except Exception as exc:
            dur = int((time.monotonic() - t0) * 1000)
            emit_activity("WEB", f"{request.method} {path} error: {type(exc).__name__}", "FAILED",
                          level="ERROR", duration_ms=dur)
            raise

    @app.middleware("http")
    async def rbac_guard(request: Request, call_next):
        from fastapi.responses import JSONResponse
        from app.config import Mode
        path = request.url.path
        protected = (
            path == "/dashboard"
            or path.startswith("/dashboard/")
            or path.startswith("/admin")
            or path == "/activity-logs"
            or path.startswith("/recovery/")
            or (path.startswith("/api/") and (not path.startswith("/api/interviews/") or path.endswith("/report")))
            or path.startswith("/documents/")
            or path in ("/emails/poll", "/events/stream")
        )
        if not protected:
            return await call_next(request)

        rec_cookie = _verify_role_cookie(ctx.settings.approval_secret,
                                         request.cookies.get("vtab_recruiter_session", ""), "recruiter")
        rtok = request.cookies.get("vtab_reviewer_token", "")
        rev_ok = False
        if rtok:
            rinfo = verify_review_token(ctx.settings.approval_secret, rtok)
            if rinfo and rinfo.reviewer in ctx.settings.approver_allowlist:
                rev_ok = True
        is_recruiter = bool(rec_cookie or rev_ok)

        cand_cookie = _verify_role_cookie(ctx.settings.approval_secret,
                                          request.cookies.get("vtab_candidate_session", ""), "candidate")
        q_tok = request.query_params.get("token", "")
        is_candidate_token = q_tok.startswith("OFR-") or q_tok.startswith("INT-") or q_tok.startswith("PRC-")

        if not is_recruiter and (cand_cookie or is_candidate_token):
            if path.startswith("/api/"):
                return JSONResponse({"detail": "Unauthorized Access"}, status_code=403)
            return HTMLResponse(
                _candidate_status_page(
                    ok=False,
                    title="Unauthorized Access",
                    message="You do not have permission to access the Recruiter Dashboard.",
                ),
                status_code=403,
            )

        return await call_next(request)

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "mode": ctx.settings.mode.value}

    @app.get("/events/stream")
    def events_stream() -> StreamingResponse:
        return StreamingResponse(subscribe_stream(), media_type="text/event-stream")

    @app.get("/api/live-events")
    def api_live_events() -> JSONResponse:
        return JSONResponse({"events": recent_events()})

    @app.get("/")
    def root() -> RedirectResponse:
        return RedirectResponse(url="/dashboard", status_code=302)

    @app.head("/")
    def root_head() -> Response:
        return Response(status_code=200)

    _STATIC_DIR = Path(__file__).resolve().parent / "static"

    @app.api_route("/favicon.ico", methods=["GET", "HEAD"])
    def favicon() -> Response:
        p = _STATIC_DIR / "favicon.ico"
        if p.exists():
            return Response(content=p.read_bytes(), media_type="image/x-icon",
                            headers={"Cache-Control": "public, max-age=86400"})
        return Response(status_code=204)

    @app.api_route("/favicon.svg", methods=["GET", "HEAD"])
    def favicon_svg() -> Response:
        p = _STATIC_DIR / "favicon.svg"
        if p.exists():
            return Response(content=p.read_bytes(), media_type="image/svg+xml",
                            headers={"Cache-Control": "public, max-age=86400"})
        return Response(status_code=404)

    @app.api_route("/favicon.png", methods=["GET", "HEAD"])
    def favicon_png() -> Response:
        p = _STATIC_DIR / "favicon.png"
        if p.exists():
            return Response(content=p.read_bytes(), media_type="image/png",
                            headers={"Cache-Control": "public, max-age=86400"})
        return Response(status_code=404)

    @app.post("/emails/poll")
    def poll_emails_now() -> RedirectResponse:
        orch.run_until_idle()
        return RedirectResponse(url="/dashboard", status_code=303)

    @app.head("/dashboard")
    def dashboard_head() -> Response:
        return Response(status_code=200)

    @app.head("/dashboard/{app_id}")
    def dashboard_detail_head(app_id: str) -> Response:
        return Response(status_code=200)

    @app.get("/dashboard", response_class=HTMLResponse)
    def dashboard(request: Request, status: str = "", msg: str = "", err: str = ""):
        all_rows = _application_rows(ctx)
        rows = [r for r in all_rows if r["screening_status"] == status] if status else all_rows
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "company_name": ctx.settings.company_name,
                "mode": ctx.settings.mode.value.upper(),
                "mailbox": ctx.settings.mailbox,
                "applications": rows,
                "stats": _dashboard_stats(all_rows),
                "active_status": status,
                "screening_statuses": SCREENING_STATUSES,
                "detail": None,
                "approver_allowlist": ctx.settings.approver_allowlist,
                "flash_msg": msg,
                "flash_err": err,
            },
        )

    @app.get("/dashboard/{app_id}", response_class=HTMLResponse)
    def dashboard_detail(request: Request, app_id: str, status: str = "", msg: str = "", err: str = ""):
        all_rows = _application_rows(ctx)
        rows = [r for r in all_rows if r["screening_status"] == status] if status else all_rows
        detail = _application_detail(ctx, app_id)
        reviewer = ""
        rtok = request.cookies.get("vtab_reviewer_token", "")
        if rtok:
            rinfo = verify_review_token(ctx.settings.approval_secret, rtok)
            if rinfo and rinfo.application_id == app_id and rinfo.reviewer in ctx.settings.approver_allowlist:
                reviewer = rinfo.reviewer
        if not reviewer and detail and detail["active_approval"]:
            reviewer = detail["active_approval"].reviewers[0] if detail["active_approval"].reviewers else ""
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "company_name": ctx.settings.company_name,
                "mode": ctx.settings.mode.value.upper(),
                "mailbox": ctx.settings.mailbox,
                "applications": rows,
                "stats": _dashboard_stats(all_rows),
                "active_status": status,
                "screening_statuses": SCREENING_STATUSES,
                "detail": detail,
                "approver_allowlist": ctx.settings.approver_allowlist,
                "verified_reviewer": reviewer,
                "flash_msg": msg,
                "flash_err": err,
            },
            status_code=200 if detail else 404,
        )

    @app.get("/approvals/review", response_class=HTMLResponse)
    def review_from_email(token: str = ""):
        info = verify_review_token(ctx.settings.approval_secret, token)
        if info is None:
            return HTMLResponse(
                _approval_html_page(
                    ok=False,
                    title="Invalid Screening Link",
                    message="The screening review link signature is invalid or malformed.",
                    app_id="",
                ),
                status_code=403,
            )
        with ctx.db.session() as s:
            apr = s.get(ApprovalRequest, info.approval_id)
            app_obj = s.get(Application, info.application_id)
            if apr is None or app_obj is None or apr.application_id != app_obj.id:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Application Not Found",
                        message="No matching candidate screening record was found.",
                        app_id=info.application_id,
                    ),
                    status_code=404,
                )
            if info.reviewer not in apr.reviewers or info.reviewer not in ctx.settings.approver_allowlist:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Unauthorized Reviewer",
                        message="You are not an authorized reviewer for this job opening.",
                        app_id=app_obj.id,
                    ),
                    status_code=403,
                )
            if utcnow() > apr.expires_at:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Review Link Expired",
                        message=f"This review link expired at {apr.expires_at:%Y-%m-%d %H:%M} UTC.",
                        app_id=app_obj.id,
                    ),
                    status_code=410,
                )
        resp = RedirectResponse(url=f"/dashboard/{info.application_id}", status_code=303)
        resp.set_cookie("vtab_reviewer_token", token, httponly=True, samesite="lax", max_age=3600 * 24)
        return resp

    @app.post("/dashboard/{app_id}/decide")
    def decide_in_app(
        request: Request,
        app_id: str,
        decision: str = Form(...),
        reviewer: str = Form(""),
        note: str = Form(""),
    ) -> RedirectResponse:
        from urllib.parse import quote_plus
        dec = decision.strip().upper()
        if dec not in {"SHORTLIST", "REJECT"}:
            return RedirectResponse(url=f"/dashboard/{app_id}?err={quote_plus('Invalid decision.')}", status_code=303)

        rtok = request.cookies.get("vtab_reviewer_token", "")
        rinfo = verify_review_token(ctx.settings.approval_secret, rtok) if rtok else None
        actor = (rinfo.reviewer if rinfo and rinfo.application_id == app_id else reviewer).strip().lower()
        if not actor or actor not in ctx.settings.approver_allowlist:
            return RedirectResponse(
                url=f"/dashboard/{app_id}?err={quote_plus('Unauthorized reviewer: not in APPROVER_ALLOWLIST.')}",
                status_code=303,
            )

        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                raise HTTPException(status_code=404, detail="Application not found")
            apr = s.scalar(
                select(ApprovalRequest)
                .where(ApprovalRequest.application_id == app_id, ApprovalRequest.status == "PENDING")
                .order_by(ApprovalRequest.created_at.desc())
            )
            manual_review_states = {
                AppState.JOB_MATCH_REVIEW.value,
                AppState.IDENTITY_REVIEW.value,
                AppState.SCREENING_REVIEW.value,
            }
            if app_obj.state == AppState.APPROVAL_PENDING.value:
                if apr is None:
                    return RedirectResponse(
                        url=f"/dashboard/{app_id}?err={quote_plus('No pending approval request found.')}",
                        status_code=303,
                    )
                if actor not in apr.reviewers:
                    return RedirectResponse(
                        url=f"/dashboard/{app_id}?err={quote_plus('You are not an authorized reviewer for this job.')}",
                        status_code=303,
                    )
                if utcnow() > apr.expires_at:
                    return RedirectResponse(
                        url=f"/dashboard/{app_id}?err={quote_plus('Approval request has expired.')}",
                        status_code=303,
                    )
                claimed = s.execute(
                    update(ApprovalRequest)
                    .where(ApprovalRequest.id == apr.id, ApprovalRequest.status == "PENDING")
                    .values(
                        status="DECIDED",
                        decision=dec,
                        decided_by=actor,
                        decided_at=utcnow(),
                        decision_source_message_id="dashboard_action",
                        decision_note=note.strip()[:2000] or None,
                    )
                ).rowcount
                if claimed != 1:
                    return RedirectResponse(
                        url=f"/dashboard/{app_id}?err={quote_plus('Approval was already decided concurrently.')}",
                        status_code=303,
                    )
            elif dec == "REJECT" and app_obj.state in manual_review_states:
                pass
            else:
                return RedirectResponse(
                    url=f"/dashboard/{app_id}?err={quote_plus('This application has already been decided or is not awaiting approval.')}",
                    status_code=303,
                )

            cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
            job = s.get(JobOpening, app_obj.job_id) if app_obj.job_id else None
            cand_name = safe_name(cand.full_name if cand else None)
            job_title = job.title if job else (app_obj.job_hint or "Applied Position")
            evidence = {
                "approval_request_id": apr.id if apr else None,
                "approver": actor,
                "policy_version": apr.policy_version if apr else "policy-v1",
                "rubric_version": apr.rubric_version if apr else "v1",
                "screening_result_id": apr.screening_result_id if apr else None,
                "channel": "DASHBOARD",
                "note": note.strip()[:500] if note.strip() else "",
                "decided_at": str(utcnow()),
            }
            base = {"candidate_name": cand_name, "application_ref": app_obj.id, "job_title": job_title}
            if dec == "SHORTLIST":
                transition(
                    s,
                    app_obj,
                    AppState.SHORTLIST_APPROVED,
                    reason="approved inside recruitment dashboard",
                    actor=actor,
                    event_type="SHORTLIST_APPROVED",
                    source="DASHBOARD",
                    payload=evidence,
                )
                enqueue_email(
                    s,
                    ctx,
                    template_key="shortlist",
                    to_addr=app_obj.reply_to_addr,
                    variables=base,
                    idempotency_key=f"outcome:{app_obj.id}",
                    category="CANDIDATE_OUTCOME",
                    application=app_obj,
                    on_sent_action="MARK_SHORTLIST_SENT",
                )
                msg = f"Candidate {cand_name} has been Approved and shortlisted."
            else:
                transition(
                    s,
                    app_obj,
                    AppState.REJECTION_APPROVED,
                    reason="rejected inside recruitment dashboard",
                    actor=actor,
                    event_type="REJECTION_APPROVED",
                    source="DASHBOARD",
                    payload=evidence,
                )
                enqueue_email(
                    s,
                    ctx,
                    template_key="not_proceeding",
                    to_addr=app_obj.reply_to_addr,
                    variables=base,
                    idempotency_key=f"outcome:{app_obj.id}",
                    category="CANDIDATE_OUTCOME",
                    application=app_obj,
                    on_sent_action="MARK_REJECTION_SENT",
                )
                msg = f"Candidate {cand_name} has been Rejected."

        dispatch_outbox(ctx)
        if dec == "SHORTLIST":
            emit_activity("APPROVAL", f"Candidate Approved by {actor}", "SUCCESS",
                          level="SUCCESS", app_id=app_id, candidate=cand_name)
        else:
            emit_activity("APPROVAL", f"Candidate Rejected by {actor}", "WARNING",
                          level="WARNING", app_id=app_id, candidate=cand_name)
        publish_status(
            stage="Candidate Approved" if dec == "SHORTLIST" else "Candidate Rejected",
            message=msg,
            level="SUCCESS" if dec == "SHORTLIST" else "WARNING",
            application_id=app_id,
            candidate_name=cand_name,
            status="Approved – Next Stage" if dec == "SHORTLIST" else "Rejected",
        )
        return RedirectResponse(url=f"/dashboard/{app_id}?msg={quote_plus(msg)}", status_code=303)

    def _delete_one_application(s, app_id: str, actor: str) -> str | None:
        from sqlalchemy import delete as sql_delete
        from app.db import models as m

        # Acquire the Application row lock first so lock order matches background workers
        # (Application -> child tables), preventing AB-BA deadlocks during concurrent processing.
        app_obj = s.scalar(select(Application).where(Application.id == app_id).with_for_update())
        if not app_obj:
            return None
        cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
        cand_name = (cand.full_name if cand and cand.full_name else None) or app_obj.reply_to_addr or app_id
        cand_email = (cand.email if cand else app_obj.reply_to_addr) or ""

        docs = s.scalars(select(CandidateDocument).where(CandidateDocument.application_id == app_id)).all()
        for d in docs:
            if d.storage_path:
                shared = s.scalar(
                    select(CandidateDocument.id).where(
                        CandidateDocument.sha256 == d.sha256,
                        CandidateDocument.application_id != app_id,
                        CandidateDocument.storage_path != "",
                    )
                )
                if not shared:
                    try:
                        ctx.storage.delete(d.storage_path)
                    except Exception as exc:
                        log.warning("Could not delete storage object %s for %s: %s", d.storage_path, app_id, exc)
        if docs:
            s.execute(sql_delete(CandidateDocument).where(CandidateDocument.application_id == app_id))

        for model_cls in (m.CandidatePolicyAgreement, m.CandidateOfferLetter):
            for key in s.scalars(select(model_cls.storage_key).where(model_cls.application_id == app_id)).all():
                if key:
                    try:
                        ctx.storage.delete(key)
                    except Exception as exc:
                        log.warning("Could not delete %s storage object %s for %s: %s", model_cls.__name__, key, app_id, exc)

        for cls in (
            ScreeningResult, ApprovalRequest, ConversationContext, EmailOutbox, AgentTask, m.EmailThread,
            m.CandidatePolicyAgreement, m.CandidateOfferLetter,
        ):
            s.execute(sql_delete(cls).where(cls.application_id == app_id))

        # Phase 4 (Onboarding, Admin Decisions, Evaluation Runs, Recovery) -> Phase 3 (Interview Sessions)
        onb_req_ids = list(s.scalars(select(m.OnboardingRequest.id).where(m.OnboardingRequest.application_id == app_id)).all())
        if onb_req_ids:
            for cls in (m.OnboardingReminder, m.OnboardingResponse):
                s.execute(sql_delete(cls).where(cls.onboarding_request_id.in_(onb_req_ids)))
            s.execute(sql_delete(m.OnboardingRequest).where(m.OnboardingRequest.id.in_(onb_req_ids)))

        dec_req_ids = list(s.scalars(select(m.AdminDecisionRequest.id).where(m.AdminDecisionRequest.application_id == app_id)).all())
        if dec_req_ids:
            s.execute(sql_delete(m.AdminDecision).where(m.AdminDecision.decision_request_id.in_(dec_req_ids)))
            s.execute(sql_delete(m.AdminDecisionRequest).where(m.AdminDecisionRequest.id.in_(dec_req_ids)))

        eval_run_ids = list(s.scalars(select(m.EvaluationRun.id).where(m.EvaluationRun.application_id == app_id)).all())
        if eval_run_ids:
            for cls in (m.EvaluationReport, m.EvaluationCriteriaResult):
                s.execute(sql_delete(cls).where(cls.evaluation_run_id.in_(eval_run_ids)))
            s.execute(sql_delete(m.EvaluationRun).where(m.EvaluationRun.id.in_(eval_run_ids)))

        inc_ids = list(s.scalars(select(m.RecoveryIncident.id).where(m.RecoveryIncident.application_id == app_id)).all())
        if inc_ids:
            for cls in (m.AdminAlert, m.RecoveryAttempt):
                s.execute(sql_delete(cls).where(cls.incident_id.in_(inc_ids)))
            s.execute(sql_delete(m.RecoveryIncident).where(m.RecoveryIncident.id.in_(inc_ids)))

        s.execute(sql_delete(m.CandidateQuestionSetSelection).where(m.CandidateQuestionSetSelection.application_id == app_id))
        sess_ids = list(s.scalars(select(m.InterviewSession.id).where(m.InterviewSession.application_id == app_id)).all())
        if sess_ids:
            run_ids = list(s.scalars(select(m.CodeExecutionRun.id).where(m.CodeExecutionRun.interview_session_id.in_(sess_ids))).all())
            if run_ids:
                s.execute(sql_delete(m.CodeTestResult).where(m.CodeTestResult.run_id.in_(run_ids)))
            for cls in (
                m.CodeExecutionRun, m.CodingSubmission, m.InterviewAnswer, m.InterviewArtifact,
                m.InterviewAuditEvent, m.InterviewConsent, m.InterviewDeviceCheck,
                m.InterviewParticipant, m.InterviewQuestionEvent, m.InterviewReport,
                m.ProctorIncident, m.ProctorSession, m.RecordingArtifact, m.SandboxSession,
                m.SessionCodingTask, m.SessionQuestionSet, m.TranscriptSegment,
            ):
                s.execute(sql_delete(cls).where(cls.interview_session_id.in_(sess_ids)))
            s.execute(sql_delete(m.InterviewSession).where(m.InterviewSession.id.in_(sess_ids)))

        from app.scheduling.agent import purge_application_scheduling
        purge_application_scheduling(ctx, s, app_id)

        em_ids = list(s.scalars(select(EmailMessage.id).where(EmailMessage.application_id == app_id)).all())
        if em_ids:
            s.execute(sql_delete(EmailAttachment).where(EmailAttachment.email_message_id.in_(em_ids)))
            s.execute(sql_delete(EmailMessage).where(EmailMessage.id.in_(em_ids)))

        cand_id = app_obj.candidate_id
        s.execute(sql_delete(Application).where(Application.id == app_id))

        if cand_id:
            other_apps = s.scalar(select(Application.id).where(Application.candidate_id == cand_id))
            if not other_apps:
                s.execute(sql_delete(Candidate).where(Candidate.id == cand_id))

        record_event(
            s,
            "CANDIDATE_RECORD_DELETED",
            application_id=app_id,
            source="DASHBOARD",
            actor=actor,
            payload={"candidate_name": cand_name, "candidate_email": cand_email, "application_id": app_id},
        )
        emit_activity("DASHBOARD", "Candidate Record Deleted", "INFO",
                      level="INFO", app_id=app_id, candidate=cand_name)
        return cand_name

    @app.post("/dashboard/bulk-delete")
    async def bulk_delete_candidates(request: Request) -> RedirectResponse:
        from urllib.parse import quote_plus
        from starlette.concurrency import run_in_threadpool

        form = await request.form()
        reviewer = str(form.get("reviewer") or "")
        app_ids = [str(x).strip() for x in form.getlist("app_ids") if str(x).strip()]
        rtok = request.cookies.get("vtab_reviewer_token", "")
        rinfo = verify_review_token(ctx.settings.approval_secret, rtok) if rtok else None
        actor = (rinfo.reviewer if rinfo else reviewer).strip().lower()
        if not actor or actor not in ctx.settings.approver_allowlist:
            return RedirectResponse(
                url=f"/dashboard?err={quote_plus('Unauthorized: only allowlisted users may delete candidate records.')}",
                status_code=303,
            )
        if not app_ids:
            return RedirectResponse(url="/dashboard?err=No+candidates+selected.", status_code=303)

        def _do_bulk() -> int:
            import time as _time
            from sqlalchemy.exc import OperationalError
            last_exc = None
            for attempt in range(3):
                try:
                    cnt = 0
                    with ctx.db.session() as s:
                        for aid in dict.fromkeys(app_ids):
                            if _delete_one_application(s, aid, actor) is not None:
                                cnt += 1
                    return cnt
                except OperationalError as exc:
                    last_exc = exc
                    log.warning("Bulk delete retry %d/3 after DB lock/timeout: %s", attempt + 1, exc)
                    _time.sleep(0.4 * (attempt + 1))
            raise last_exc

        try:
            deleted = await run_in_threadpool(_do_bulk)
        except Exception as exc:
            log.warning("Bulk delete deferred because record is currently busy: %s", exc)
            return RedirectResponse(
                url=f"/dashboard?err={quote_plus('Candidate record is currently being processed by the AI agent. Please try deleting again in a few seconds.')}",
                status_code=303,
            )
        return RedirectResponse(
            url=f"/dashboard?msg={quote_plus(f'Deleted {deleted} selected candidate record(s).')}",
            status_code=303,
        )

    @app.post("/dashboard/{app_id}/delete")
    def delete_candidate_record(
        request: Request,
        app_id: str,
        reviewer: str = Form(""),
    ) -> RedirectResponse:
        import time as _time
        from urllib.parse import quote_plus
        from sqlalchemy.exc import OperationalError
        rtok = request.cookies.get("vtab_reviewer_token", "")
        rinfo = verify_review_token(ctx.settings.approval_secret, rtok) if rtok else None
        actor = (rinfo.reviewer if rinfo else reviewer).strip().lower()
        if not actor and ctx.settings.approver_allowlist:
            # Allow authorized operator in local/admin session only if explicitly selected or single allowlisted admin
            actor = reviewer.strip().lower()
        if not actor or actor not in ctx.settings.approver_allowlist:
            return RedirectResponse(
                url=f"/dashboard?err={quote_plus('Unauthorized: only allowlisted users may delete candidate records.')}",
                status_code=303,
            )

        cand_name = None
        last_exc = None
        for attempt in range(3):
            try:
                with ctx.db.session() as s:
                    cand_name = _delete_one_application(s, app_id, actor)
                last_exc = None
                break
            except OperationalError as exc:
                last_exc = exc
                log.warning("Delete %s retry %d/3 after DB lock/timeout: %s", app_id, attempt + 1, exc)
                _time.sleep(0.4 * (attempt + 1))
        if last_exc is not None:
            return RedirectResponse(
                url=f"/dashboard?err={quote_plus('Candidate record is currently being processed by the AI agent. Please try deleting again in a few seconds.')}",
                status_code=303,
            )
        if cand_name is None:
            return RedirectResponse(
                url=f"/dashboard?err={quote_plus('Candidate application not found.')}",
                status_code=303,
            )

        return RedirectResponse(
            url=f"/dashboard?msg={quote_plus(f'Deleted candidate record {cand_name} ({app_id}). Activity logs preserved.')}",
            status_code=303,
        )

    @app.post("/dashboard/{app_id}/override")
    def override_screening_status(
        app_id: str,
        new_status: str = Form(...),
        note: str = Form(""),
    ) -> RedirectResponse:
        if new_status not in SCREENING_STATUSES:
            raise HTTPException(status_code=422, detail="Invalid screening status")
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                raise HTTPException(status_code=404, detail="Application not found")
            sr = s.scalar(
                select(ScreeningResult).where(
                    ScreeningResult.application_id == app_id,
                    ScreeningResult.superseded.is_(False),
                )
            )
            if sr:
                rep = dict(sr.report or {})
                rs = dict(rep.get("role_screening") or {})
                rs["screening_status"] = new_status
                rs["screening_recommendation"] = new_status
                if note.strip():
                    rs["recruiter_override_note"] = note.strip()[:500]
                rep["role_screening"] = rs
                sr.report = rep
            record_event(
                s,
                "RECRUITER_SCREENING_OVERRIDE",
                application=app_obj,
                actor="recruiter_dashboard",
                payload={"new_status": new_status, "note": note.strip()[:500]},
            )
        return RedirectResponse(url=f"/dashboard/{app_id}", status_code=303)

    @app.get("/documents/{doc_id}/download")
    def download_resume(doc_id: str) -> Response:
        return _serve_document(ctx, doc_id, inline=False)

    @app.get("/documents/{doc_id}/view")
    def view_resume(doc_id: str) -> Response:
        return _serve_document(ctx, doc_id, inline=True)

    @app.get("/approvals/decide", response_class=HTMLResponse)
    def decide_approval_link(token: str = ""):
        info = verify_action_token(ctx.settings.approval_secret, token)
        if info is None:
            return HTMLResponse(
                _approval_html_page(
                    ok=False,
                    title="Invalid Approval Link",
                    message="The approval link signature is invalid or malformed.",
                    app_id="",
                ),
                status_code=403,
            )

        with ctx.db.session() as s:
            apr = s.get(ApprovalRequest, info.approval_id)
            app_obj = s.get(Application, info.application_id)
            if apr is None or app_obj is None or apr.application_id != app_obj.id:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Approval Not Found",
                        message="No matching approval request or application was found.",
                        app_id=info.application_id,
                    ),
                    status_code=404,
                )
            if info.reviewer not in apr.reviewers or info.reviewer not in ctx.settings.approver_allowlist:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Unauthorized Reviewer",
                        message="You are not an authorized reviewer for this job opening.",
                        app_id=app_obj.id,
                    ),
                    status_code=403,
                )
            if apr.status != "PENDING":
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Already Decided",
                        message=(
                            f"This approval request is already {apr.status}"
                            f"{f' ({apr.decision} by {apr.decided_by})' if apr.decision else ''}."
                        ),
                        app_id=app_obj.id,
                    ),
                    status_code=409,
                )
            if utcnow() > apr.expires_at:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Approval Expired",
                        message=f"This approval link expired at {apr.expires_at:%Y-%m-%d %H:%M} UTC.",
                        app_id=app_obj.id,
                    ),
                    status_code=410,
                )
            if app_obj.state != AppState.APPROVAL_PENDING.value:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Invalid Application State",
                        message=f"Application is currently in state {app_obj.state}, not awaiting approval.",
                        app_id=app_obj.id,
                    ),
                    status_code=409,
                )

            claimed = s.execute(
                update(ApprovalRequest)
                .where(ApprovalRequest.id == apr.id, ApprovalRequest.status == "PENDING")
                .values(
                    status="DECIDED",
                    decision=info.decision,
                    decided_by=info.reviewer,
                    decided_at=utcnow(),
                    decision_source_message_id="email_button_link",
                )
            ).rowcount
            if claimed != 1:
                return HTMLResponse(
                    _approval_html_page(
                        ok=False,
                        title="Already Decided",
                        message="This approval request was decided concurrently.",
                        app_id=app_obj.id,
                    ),
                    status_code=409,
                )

            cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
            job = s.get(JobOpening, app_obj.job_id) if app_obj.job_id else None
            cand_name = safe_name(cand.full_name if cand else None)
            job_title = job.title if job else "Role"
            evidence = {
                "approval_request_id": apr.id,
                "approver": info.reviewer,
                "policy_version": apr.policy_version,
                "rubric_version": apr.rubric_version,
                "screening_result_id": apr.screening_result_id,
                "channel": "EMAIL_BUTTON",
                "decided_at": str(utcnow()),
            }
            base = {"candidate_name": cand_name, "application_ref": app_obj.id, "job_title": job_title}
            if info.decision == "SHORTLIST":
                transition(
                    s,
                    app_obj,
                    AppState.SHORTLIST_APPROVED,
                    reason="approved via email action button",
                    actor=info.reviewer,
                    event_type="SHORTLIST_APPROVED",
                    source="EMAIL_BUTTON",
                    payload=evidence,
                )
                enqueue_email(
                    s,
                    ctx,
                    template_key="shortlist",
                    to_addr=app_obj.reply_to_addr,
                    variables=base,
                    idempotency_key=f"outcome:{app_obj.id}",
                    category="CANDIDATE_OUTCOME",
                    application=app_obj,
                    on_sent_action="MARK_SHORTLIST_SENT",
                )
                action_label = "Approved (Shortlisted)"
                msg = f"Candidate {cand_name} ({app_obj.id}) for {job_title} has been APPROVED and shortlisted."
            else:
                transition(
                    s,
                    app_obj,
                    AppState.REJECTION_APPROVED,
                    reason="rejected via email action button",
                    actor=info.reviewer,
                    event_type="REJECTION_APPROVED",
                    source="EMAIL_BUTTON",
                    payload=evidence,
                )
                enqueue_email(
                    s,
                    ctx,
                    template_key="not_proceeding",
                    to_addr=app_obj.reply_to_addr,
                    variables=base,
                    idempotency_key=f"outcome:{app_obj.id}",
                    category="CANDIDATE_OUTCOME",
                    application=app_obj,
                    on_sent_action="MARK_REJECTION_SENT",
                )
                action_label = "Rejected"
                msg = f"Candidate {cand_name} ({app_obj.id}) for {job_title} has been REJECTED."

        dispatch_outbox(ctx)
        return HTMLResponse(
            _approval_html_page(
                ok=True,
                title=f"Decision Recorded: {action_label}",
                message=msg,
                app_id=info.application_id,
            )
        )

    @app.get("/api/applications")
    def api_applications() -> JSONResponse:
        rows = _application_rows(ctx)
        serializable = []
        for r in rows:
            item = dict(r)
            item["received_at"] = item["received_at"].isoformat() if item["received_at"] else None
            item["primary_doc"] = (
                {"id": item["primary_doc"].id, "filename": item["primary_doc"].original_filename}
                if item["primary_doc"]
                else None
            )
            serializable.append(item)
        return JSONResponse({"applications": serializable})

    @app.get("/admin/kb", response_class=HTMLResponse)
    def admin_kb_page(request: Request, edit: str = ""):
        with ctx.db.session() as s:
            roles = list_role_kb(s)
            editing = get_role_kb(s, edit) if edit else None
        return templates.TemplateResponse(
            request,
            "admin_kb.html",
            {
                "company_name": ctx.settings.company_name,
                "roles": roles,
                "editing": editing,
                "experience_levels": EXPERIENCE_LEVELS,
                "errors": [],
                "success": None,
            },
        )

    @app.post("/admin/kb", response_class=HTMLResponse)
    def admin_kb_save(
        request: Request,
        job_id: str = Form(""),
        title: str = Form(""),
        aliases: str = Form(""),
        department: str = Form(""),
        location: str = Form(""),
        status: str = Form("ACTIVE"),
        public_description: str = Form(""),
        experience_level: str = Form("Mid-Level"),
        min_experience_years: float = Form(0.0),
        max_experience_years: float = Form(5.0),
        mandatory_skills: str = Form(""),
        optional_skills: str = Form(""),
        responsibilities: str = Form(""),
        w_technical_skills: int = Form(40),
        w_relevant_experience: int = Form(25),
        w_project_experience: int = Form(20),
        w_role_responsibilities: int = Form(10),
        w_education_certification: int = Form(5),
        verbal_question_count: int = Form(15),
        coding_question_count: int = Form(5),
        programming_languages: str = Form("python, java"),
        sql_dialects: str = Form("postgresql, mysql, sqlserver"),
    ):
        split_csv = lambda raw: [x.strip() for x in raw.split(",") if x.strip()]  # noqa: E731
        split_lines = lambda raw: [x.strip() for x in raw.splitlines() if x.strip()]  # noqa: E731
        errors: list[str] = []
        entry: RoleKnowledgeEntry | None = None
        try:
            weights = ScoreWeightages(
                technical_skills=w_technical_skills,
                relevant_experience=w_relevant_experience,
                project_experience=w_project_experience,
                role_responsibilities=w_role_responsibilities,
                education_certification=w_education_certification,
            )
            clean_id = job_id.strip().upper().replace(" ", "-")
            if not clean_id.startswith("JOB-"):
                clean_id = f"JOB-{clean_id}"
            entry = RoleKnowledgeEntry(
                job_id=clean_id,
                title=title.strip(),
                aliases=split_csv(aliases) or [title.strip()],
                department=department.strip(),
                location=location.strip(),
                status=status,  # type: ignore[arg-type]
                public_description=public_description.strip(),
                experience_level=experience_level,  # type: ignore[arg-type]
                min_experience_years=min_experience_years,
                max_experience_years=max_experience_years,
                mandatory_skills=split_csv(mandatory_skills),
                optional_skills=split_csv(optional_skills),
                responsibilities=split_lines(responsibilities),
                weightages=weights,
                verbal_question_count=verbal_question_count,
                coding_question_count=coding_question_count,
                programming_languages=[x.lower() for x in split_csv(programming_languages)] or ["python"],
                sql_dialects=[x.lower() for x in split_csv(sql_dialects)] or ["postgresql", "mysql", "sqlserver"],
            )
        except ValidationError as exc:
            for err in exc.errors():
                errors.append(err["msg"])

        if not errors and entry is not None:
            with ctx.db.session() as s:
                save_role_kb(s, ctx.settings, entry, actor="admin_ui")
                roles = list_role_kb(s)
            return templates.TemplateResponse(
                request,
                "admin_kb.html",
                {
                    "company_name": ctx.settings.company_name,
                    "roles": roles,
                    "editing": None,
                    "experience_levels": EXPERIENCE_LEVELS,
                    "errors": [],
                    "success": f"Saved role '{entry.title}' ({entry.job_id}) to Knowledge Base.",
                },
            )

        with ctx.db.session() as s:
            roles = list_role_kb(s)
        return templates.TemplateResponse(
            request,
            "admin_kb.html",
            {
                "company_name": ctx.settings.company_name,
                "roles": roles,
                "editing": None,
                "experience_levels": EXPERIENCE_LEVELS,
                "errors": errors,
                "success": None,
            },
            status_code=422,
        )

    @app.post("/admin/kb/{job_id}/delete", response_class=HTMLResponse)
    def admin_kb_delete(request: Request, job_id: str):
        with ctx.db.session() as s:
            removed = delete_role_kb(s, job_id, actor="admin_ui")
            roles = list_role_kb(s)
        return templates.TemplateResponse(
            request,
            "admin_kb.html",
            {
                "company_name": ctx.settings.company_name,
                "roles": roles,
                "editing": None,
                "experience_levels": EXPERIENCE_LEVELS,
                "errors": [] if removed else [f"Role '{job_id}' was not found."],
                "success": f"Deleted role '{removed.title}' ({job_id}) from Knowledge Base." if removed else None,
            },
            status_code=200 if removed else 404,
        )

    @app.get("/activity-logs", response_class=HTMLResponse)
    def activity_logs_page(
        request: Request,
        q: str = "",
        actor: str = "",
        event_type: str = "",
        date_from: str = "",
        date_to: str = "",
    ):
        from datetime import datetime
        with ctx.db.session() as s:
            events = s.scalars(
                select(WorkflowEvent).order_by(WorkflowEvent.occurred_at.desc(), WorkflowEvent.id.desc()).limit(500)
            ).all()
            cand_map = {c.id: (c.full_name or c.email) for c in s.scalars(select(Candidate)).all()}

        rows = []
        actors_set: set[str] = set()
        types_set: set[str] = set()
        for ev in events:
            actors_set.add(ev.actor)
            types_set.add(ev.event_type)
            row = _format_activity_row(ev, cand_map)
            if actor and ev.actor != actor:
                continue
            if event_type and ev.event_type != event_type:
                continue
            if date_from:
                try:
                    dt_from = datetime.strptime(date_from, "%Y-%m-%d")
                    if ev.occurred_at < dt_from:
                        continue
                except ValueError:
                    pass
            if date_to:
                try:
                    dt_to = datetime.strptime(date_to, "%Y-%m-%d").replace(hour=23, minute=59, second=59)
                    if ev.occurred_at > dt_to:
                        continue
                except ValueError:
                    pass
            if q:
                ql = q.lower()
                hay = f"{row['action_label']} {row['description']} {row['related_candidate']} {row['actor']} {ev.application_id or ''}".lower()
                if ql not in hay:
                    continue
            rows.append(row)

        return templates.TemplateResponse(
            request,
            "activity_logs.html",
            {
                "company_name": ctx.settings.company_name,
                "logs": rows,
                "actors": sorted(actors_set),
                "event_types": sorted(types_set),
                "q": q,
                "selected_actor": actor,
                "selected_type": event_type,
                "date_from": date_from,
                "date_to": date_to,
            },
        )

    # ------------------------------------------------------------------ Phase 2 interactive scheduling pages
    @app.get("/scheduling/admin", response_class=HTMLResponse)
    def admin_scheduling_page(request: Request, token: str = ""):
        from app.db.models import AdminAvailabilityRequest, InterviewRound, SchedulingRequest
        from app.scheduling.core import round_tz
        from app.scheduling.parsing import token_hash as sched_tok_hash, verify_sched_token

        aar_id = verify_sched_token(ctx.settings.approval_secret, token)
        if not aar_id:
            return HTMLResponse(
                _approval_html_page(ok=False, title="Invalid Scheduling Link",
                                    message="The scheduling link is invalid or malformed."),
                status_code=403,
            )
        with ctx.db.session() as s:
            aar = s.get(AdminAvailabilityRequest, aar_id)
            if not aar or aar.token_hash != sched_tok_hash(token):
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Invalid Scheduling Link",
                                        message="This scheduling link does not match an active request."),
                    status_code=403,
                )
            if aar.admin_email not in ctx.settings.scheduling_admins:
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Unauthorized",
                                        message="You are not an authorized scheduling admin."),
                    status_code=403,
                )
            if aar.purpose == "CANDIDATE_SELECTION":
                return RedirectResponse(url=f"/scheduling/admin/confirm?token={token}", status_code=303)
            if utcnow() > aar.expires_at:
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Link Expired",
                                        message=f"This scheduling link expired at {aar.expires_at:%Y-%m-%d %H:%M} UTC."),
                    status_code=410,
                )
            if aar.status not in ("PENDING", "CLARIFICATION_REQUESTED"):
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Already Submitted",
                                        message=f"Availability has already been submitted ({aar.status})."),
                    status_code=409,
                )
            req = s.get(SchedulingRequest, aar.scheduling_request_id)
            app_obj = s.get(Application, aar.application_id)
            rnd = s.get(InterviewRound, req.interview_round_id)
            job = s.get(JobOpening, app_obj.job_id)
            cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
            pref = req.candidate_preference or {}
            pref_block = (f"Candidate preference: {pref.get('raw', '')}" if pref else "")
            candidate_pref = _format_candidate_pref(pref, rnd.timezone, req.id)
            resp = templates.TemplateResponse(
                request,
                "scheduling_admin.html",
                {
                    "token": token,
                    "candidate_name": safe_name(cand.full_name if cand else None),
                    "candidate_email": app_obj.reply_to_addr or "",
                    "job_title": job.title if job else "Role",
                    "round_name": rnd.name,
                    "interview_type": rnd.interview_type,
                    "duration": rnd.duration_minutes,
                    "request_ref": req.id,
                    "attempt": f"{req.attempt_number} ({req.kind.lower()})",
                    "company_tz": rnd.timezone,
                    "working_days": ", ".join(d.capitalize() for d in ctx.settings.working_days),
                    "working_hours": ctx.settings.working_hours,
                    "preference_block": pref_block,
                    "candidate_pref": candidate_pref,
                    "slot_ui": _slot_ui(ctx, s, rnd, app_obj, request.query_params.get("date")),
                    "form_vals": {},
                    "option_errors": {},
                    "error": "",
                    "success": "",
                    "status_label": "",
                },
            )
            resp.set_cookie(
                "vtab_recruiter_session",
                _sign_role_cookie(ctx.settings.approval_secret, "recruiter", aar.admin_email),
                httponly=True,
                samesite="lax",
                max_age=3600 * 12,
            )
            resp.delete_cookie("vtab_candidate_session")
            return resp

    @app.post("/scheduling/admin", response_class=HTMLResponse)
    async def admin_scheduling_submit(request: Request):
        from datetime import datetime as _dt, timedelta as _td
        from app.db.models import AdminAvailabilityRequest, CandidateSlotOffer, InterviewRound, SchedulingRequest, new_id
        from app.domain.states import SchedState as Q
        from app.scheduling.core import (
            approve_admin_slots, cancel_reminders, round_tz, sched_event, send_candidate_slot_options,
            validate_admin_slots, walk,
        )
        from app.scheduling.parsing import (
            ParsedSlot, sign_offer_token, token_hash as sched_tok_hash, verify_sched_token,
        )
        from app.scheduling.timeutil import local_to_utc, utc_to_local

        form = await request.form()
        token = str(form.get("token", ""))
        form_vals = {k: str(v) for k, v in form.items()}
        aar_id = verify_sched_token(ctx.settings.approval_secret, token)
        if not aar_id:
            return HTMLResponse(
                _approval_html_page(ok=False, title="Invalid Scheduling Link",
                                    message="The scheduling link is invalid or malformed."),
                status_code=403,
            )
        with ctx.db.session() as s:
            aar = s.get(AdminAvailabilityRequest, aar_id)
            if not aar or aar.token_hash != sched_tok_hash(token):
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Invalid Scheduling Link",
                                        message="This scheduling link does not match an active request."),
                    status_code=403,
                )
            if aar.admin_email not in ctx.settings.scheduling_admins:
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Unauthorized",
                                        message="You are not an authorized scheduling admin."),
                    status_code=403,
                )
            if utcnow() > aar.expires_at:
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Link Expired",
                                        message="This scheduling link has expired."),
                    status_code=410,
                )
            if aar.status not in ("PENDING", "CLARIFICATION_REQUESTED"):
                return HTMLResponse(
                    _approval_html_page(ok=False, title="Already Submitted",
                                        message=f"Availability has already been submitted ({aar.status})."),
                    status_code=409,
                )

            req = s.get(SchedulingRequest, aar.scheduling_request_id)
            app_obj = s.get(Application, aar.application_id)
            rnd = s.get(InterviewRound, req.interview_round_id)
            job = s.get(JobOpening, app_obj.job_id)
            cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
            cand_name = safe_name(cand.full_name if cand else None)
            pref = req.candidate_preference or {}
            pref_block = (f"Candidate preference: {pref.get('raw', '')}" if pref else "")
            candidate_pref = _format_candidate_pref(pref, rnd.timezone, req.id)

            def _rerender(err: str, opt_errs: dict[str, str] | None = None):
                return templates.TemplateResponse(
                    request,
                    "scheduling_admin.html",
                    {
                        "token": token,
                        "candidate_name": cand_name,
                        "candidate_email": app_obj.reply_to_addr or "",
                        "job_title": job.title if job else "Role",
                        "round_name": rnd.name,
                        "interview_type": rnd.interview_type,
                        "duration": rnd.duration_minutes,
                        "request_ref": req.id,
                        "attempt": f"{req.attempt_number} ({req.kind.lower()})",
                        "company_tz": rnd.timezone,
                        "working_days": ", ".join(d.capitalize() for d in ctx.settings.working_days),
                        "working_hours": ctx.settings.working_hours,
                        "preference_block": pref_block,
                        "candidate_pref": candidate_pref,
                        "slot_ui": _slot_ui(ctx, s, rnd, app_obj, form_vals.get("slot_date")),
                        "form_vals": form_vals,
                        "option_errors": opt_errs or {},
                        "error": err,
                        "success": "",
                        "status_label": "",
                    },
                    status_code=400,
                )

            if aar.purpose == "CANDIDATE_SELECTION":
                return RedirectResponse(url=f"/scheduling/admin/confirm?token={token}", status_code=303)
            if form_vals.get("mode") == "default_slots":
                from app.scheduling.default_slots import SchedulingError as _SE, send_default_slots
                keys = [str(v) for v in form.getlist("slot_keys")]
                if not form_vals.get("slot_date"):
                    return _rerender("Please pick an interview date in the calendar.", {"slots": "Pick a date."})
                if not keys:
                    return _rerender("Select at least one available slot to send.", {"slots": "Select a slot."})
                try:
                    send_default_slots(ctx, s, req, form_vals["slot_date"], keys, actor=aar.admin_email, aar=aar)
                except _SE as exc:
                    return _rerender(str(exc), {"slots": str(exc)})
                return templates.TemplateResponse(
                    request,
                    "scheduling_admin.html",
                    {
                        "token": token,
                        "candidate_name": cand_name,
                        "job_title": job.title if job else "Role",
                        "form_vals": {},
                        "error": "",
                        "success": f"Interview slots for {form_vals['slot_date']} have been sent to {cand_name}.",
                        "status_label": "AWAITING_CANDIDATE_SELECTION",
                    },
                )

            none_avail = form_vals.get("none_available") == "1"
            none_reason = form_vals.get("none_reason", "").strip()
            if none_avail:
                if not none_reason:
                    return _rerender("Please mention the reason or your preferred availability.", {"none": "Please enter a reason or preferred availability."})
                aar.status = "DECLINED"
                aar.response_summary = none_reason[:1000]
                aar.responded_at = utcnow()
                cancel_reminders(s, target_id=aar.id)
                tz = round_tz(rnd)
                expires = utcnow() + _td(hours=ctx.settings.offer_expiry_hours)
                offer = CandidateSlotOffer(
                    id=new_id("OFR"),
                    scheduling_request_id=req.id,
                    application_id=app_obj.id,
                    options=[],
                    display_timezone=getattr(tz, "key", rnd.timezone),
                    expires_at=expires,
                )
                s.add(offer)
                s.flush()
                exp_local = utc_to_local(expires, tz)
                offer_token = sign_offer_token(ctx.settings.approval_secret, offer.id, expires)
                cand_url = f"{ctx.settings.app_base_url.rstrip('/')}/scheduling/candidate?token={offer_token}"
                enqueue_email(
                    s, ctx, template_key="sched_candidate_offer", to_addr=app_obj.reply_to_addr,
                    category="CANDIDATE_SCHEDULING", application=app_obj, idempotency_key=f"offer:{offer.id}",
                    scheduling_request_id=req.id,
                    variables={
                        "candidate_name": cand_name,
                        "intro": f"The interviewer shared the following note: {none_reason}. Please propose a custom date and time that works for you.",
                        "job_title": job.title if job else "Role",
                        "round_name": rnd.name,
                        "interview_type": rnd.interview_type.lower(),
                        "duration": rnd.duration_minutes,
                        "display_tz": getattr(tz, "key", rnd.timezone),
                        "options": "No pre-selected slots — please use the scheduling link to propose a custom date & time.",
                        "options_list": [],
                        "candidate_sched_url": cand_url,
                        "expires_at": f"{exp_local:%a %d %b %Y %H:%M} {exp_local.tzname()}",
                        "offer_ref": offer.id,
                    },
                )
                walk(s, req, Q.ADMIN_SLOTS_DECLINED, Q.CANDIDATE_SLOTS_SENT, Q.AWAITING_CANDIDATE_RESPONSE,
                     reason=f"admin unavailable ({none_reason[:80]}); asked candidate for preference")
                sched_event(s, app_obj.id, "ADMIN_UNAVAILABLE_REASON", req=req, actor=aar.admin_email,
                            payload={"reason": none_reason})
                return templates.TemplateResponse(
                    request,
                    "scheduling_admin.html",
                    {
                        "token": token,
                        "candidate_name": cand_name,
                        "job_title": job.title if job else "Role",
                        "form_vals": {},
                        "error": "",
                        "success": "Your availability note has been saved and sent to the candidate to propose a custom date.",
                        "status_label": "AWAITING_CANDIDATE_SELECTION",
                    },
                )

            tz = round_tz(rnd)
            parsed: list[ParsedSlot] = []
            opt_keys: list[str] = []
            opt_errs: dict[str, str] = {}
            for idx in (1, 2, 3):
                if form_vals.get(f"opt{idx}_checked") == "1":
                    d_str = form_vals.get(f"opt{idx}_date", "").strip()
                    t_str = form_vals.get(f"opt{idx}_time", "").strip()
                    if not d_str or not t_str:
                        msg = f"Please select both date and time for Option {idx}."
                        return _rerender(msg, {f"opt{idx}": msg})
                    try:
                        loc_start = _dt.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H:%M")
                        start_utc = local_to_utc(loc_start, tz)
                    except Exception as exc:
                        msg = f"Invalid date/time for Option {idx}: {exc}"
                        return _rerender(msg, {f"opt{idx}": msg})
                    end_utc = start_utc + _td(minutes=rnd.duration_minutes)
                    parsed.append(ParsedSlot(source=f"Option {idx}: {d_str} {t_str}", start_utc=start_utc,
                                             end_utc=end_utc, tz=rnd.timezone))
                    opt_keys.append(f"opt{idx}")
            if form_vals.get("custom_checked") == "1":
                d_str = form_vals.get("custom_date", "").strip()
                t_str = form_vals.get("custom_time", "").strip()
                if not d_str or not t_str:
                    msg = "Please select both date and time for Option 4 (Custom Date)."
                    return _rerender(msg, {"custom": msg})
                try:
                    loc_start = _dt.strptime(f"{d_str} {t_str}", "%Y-%m-%d %H:%M")
                    start_utc = local_to_utc(loc_start, tz)
                except Exception as exc:
                    msg = f"Invalid custom date/time: {exc}"
                    return _rerender(msg, {"custom": msg})
                end_utc = start_utc + _td(minutes=rnd.duration_minutes)
                remarks = form_vals.get("custom_remarks", "").strip()
                parsed.append(ParsedSlot(source=f"Custom: {d_str} {t_str}" + (f" ({remarks})" if remarks else ""),
                                         start_utc=start_utc, end_utc=end_utc, tz=rnd.timezone))
                opt_keys.append("custom")

            if not parsed:
                return _rerender("Select at least one available slot (Options 1–3, Custom Date, or None available).")

            checked = validate_admin_slots(ctx, s, req, parsed, duration=rnd.duration_minutes)
            valid_slots = [sl for sl, err in checked if err is None]
            errors: list[str] = []
            for ok_key, (sl, err) in zip(opt_keys, checked):
                if err is not None:
                    msg = f"{sl.source}: {err}"
                    errors.append(msg)
                    opt_errs[ok_key] = msg
            if errors or not valid_slots:
                return _rerender(" ; ".join(errors) or "No valid interview slots provided.", opt_errs)

            aar.status = "RESPONDED"
            aar.responded_at = utcnow()
            aar.response_summary = form_vals.get("custom_remarks", "").strip() or f"{len(valid_slots)} slot(s) via web"
            cancel_reminders(s, target_id=aar.id)
            walk(s, req, Q.ADMIN_AVAILABILITY_RECEIVED, reason=f"{len(valid_slots)} slot(s) submitted via web")
            approved = [sl for sl in approve_admin_slots(s, req, aar, checked, aar.admin_email) if sl.status == "APPROVED"]
            intro = ("Here are the available interview times for your upcoming interview."
                     if req.kind == "INITIAL" else "Here are the revised interview times approved by our team.")
            send_candidate_slot_options(ctx, s, req, [sl.id for sl in approved], intro=intro,
                                        revised=req.kind != "INITIAL")
            return templates.TemplateResponse(
                request,
                "scheduling_admin.html",
                {
                    "token": token,
                    "candidate_name": cand_name,
                    "job_title": job.title if job else "Role",
                    "form_vals": {},
                    "error": "",
                    "success": f"Availability submitted! {len(approved)} slot(s) have been sent to {cand_name}.",
                    "status_label": "AWAITING_CANDIDATE_SELECTION",
                },
            )

    def _aar_from_token(s, token: str):
        from app.db.models import AdminAvailabilityRequest
        from app.scheduling.parsing import token_hash as sched_tok_hash, verify_sched_token
        aar_id = verify_sched_token(ctx.settings.approval_secret, token)
        aar = s.get(AdminAvailabilityRequest, aar_id) if aar_id else None
        if aar is None or aar.token_hash != sched_tok_hash(token) \
                or aar.admin_email not in ctx.settings.scheduling_admins:
            return None
        return aar

    @app.get("/scheduling/admin/slots")
    def admin_scheduling_slots(token: str = "", date: str = ""):
        """Live default-slot availability for the recruiter's calendar date picker (token-authorised)."""
        from app.db.models import InterviewRound, SchedulingRequest
        with ctx.db.session() as s:
            aar = _aar_from_token(s, token)
            if aar is None:
                return JSONResponse({"detail": "invalid scheduling link"}, status_code=403)
            req = s.get(SchedulingRequest, aar.scheduling_request_id)
            rnd = s.get(InterviewRound, req.interview_round_id)
            return JSONResponse(_slot_ui(ctx, s, rnd, s.get(Application, aar.application_id), date))

    def _confirm_page(request: Request, s, aar, *, token: str, error: str = "", success: str = "",
                      status_code: int = 200):
        from app.db.models import Interview, InterviewRound, SchedulingRequest
        from app.scheduling.core import round_tz
        from app.scheduling.default_slots import pending_selection
        from app.scheduling.timeutil import fmt_range
        req = s.get(SchedulingRequest, aar.scheduling_request_id)
        app_obj = s.get(Application, aar.application_id)
        rnd = s.get(InterviewRound, req.interview_round_id)
        job = s.get(JobOpening, app_obj.job_id) if app_obj.job_id else None
        cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
        iv = s.scalar(select(Interview).where(
            Interview.scheduling_request_id == req.id, Interview.status == "SCHEDULED"
        ))
        brief = None
        try:
            from app.scheduling.candidate_brief import get_candidate_brief
            brief = get_candidate_brief(ctx, s, app_obj)
        except Exception as exc:  # the summary must never block confirmation
            log.warning("Candidate summary unavailable for %s: %s", app_obj.id, exc)
        confirmed_info = None
        if iv is not None:
            from app.scheduling.agent import _live_recruiter_url
            rec_url = _live_recruiter_url(ctx, s, iv, aar.admin_email) or iv.meet_url or ""
            confirmed_info = {
                "id": iv.id,
                "when": fmt_range(iv.start_utc, iv.end_utc, round_tz(rnd)),
                "meet_url": rec_url,
            }
        return templates.TemplateResponse(request, "scheduling_confirm.html", {
            "token": token,
            "candidate_name": safe_name(cand.full_name if cand else None),
            "candidate_email": app_obj.reply_to_addr or "", "job_title": job.title if job else "Role",
            "round_name": rnd.name, "request_ref": req.id, "application_id": app_obj.id,
            "selection": pending_selection(s, app_obj.id), "aar_status": aar.status,
            "confirmed_info": confirmed_info, "brief": brief,
            "error": error, "success": success,
        }, status_code=status_code)

    @app.get("/scheduling/admin/confirm", response_class=HTMLResponse)
    def admin_confirm_page(request: Request, token: str = ""):
        with ctx.db.session() as s:
            aar = _aar_from_token(s, token)
            if aar is None or aar.purpose != "CANDIDATE_SELECTION":
                return HTMLResponse(_approval_html_page(ok=False, title="Invalid Confirmation Link",
                                                        message="This confirmation link is invalid."), status_code=403)
            resp = _confirm_page(request, s, aar, token=token)
            resp.set_cookie("vtab_recruiter_session",
                            _sign_role_cookie(ctx.settings.approval_secret, "recruiter", aar.admin_email),
                            httponly=True, samesite="lax", max_age=3600 * 12)
            return resp

    @app.post("/scheduling/admin/confirm", response_class=HTMLResponse)
    async def admin_confirm_submit(request: Request):
        from app.db.models import SchedulingRequest
        from app.scheduling.default_slots import SchedulingError as _SE, confirm_interview, decline_selection
        form = await request.form()
        token, action = str(form.get("token", "")), str(form.get("action", ""))
        confirmed = False
        with ctx.db.session() as s:
            aar = _aar_from_token(s, token)
            if aar is None or aar.purpose != "CANDIDATE_SELECTION":
                return HTMLResponse(_approval_html_page(ok=False, title="Invalid Confirmation Link",
                                                        message="This confirmation link is invalid."), status_code=403)
            if aar.status != "PENDING":
                return _confirm_page(request, s, aar, token=token, error=f"This request has already been handled ({aar.status}).",
                                     status_code=409)
            req = s.get(SchedulingRequest, aar.scheduling_request_id)
            try:
                if action == "confirm":
                    iv = confirm_interview(ctx, s, req, actor=aar.admin_email)
                    confirmed = iv is not None
                    msg = ("Interview confirmed. The slot is permanently reserved and confirmation emails have been "
                           "sent to the candidate and the recruiter." + (f" Interview ID: {iv.id}" if iv else ""))
                elif action == "decline":
                    decline_selection(ctx, s, req, actor=aar.admin_email, reason=str(form.get("reason", "")))
                    msg = "The slot was released. Pick another date to send fresh interview slots to the candidate."
                else:
                    return _confirm_page(request, s, aar, token=token, error="Unknown action.", status_code=400)
            except _SE as exc:
                return _confirm_page(request, s, aar, token=token, error=str(exc), status_code=409)
        if confirmed:
            from app.agents.communication import dispatch_outbox
            try:
                dispatch_outbox(ctx, limit=10)
            except Exception as exc:
                log.warning("Post-confirm outbox dispatch deferred: %s", exc)
        with ctx.db.session() as s:
            aar = _aar_from_token(s, token)
            return _confirm_page(request, s, aar, token=token, success=msg)

    @app.get("/scheduling/candidate", response_class=HTMLResponse)
    def candidate_scheduling_page(request: Request, token: str = ""):
        from app.db.models import AdminAvailabilitySlot, CandidateSlotOffer, InterviewRound, SchedulingRequest
        from app.scheduling.core import round_tz
        from app.scheduling.parsing import verify_offer_token
        from app.scheduling.timeutil import fmt_range, resolve_tz, utc_to_local

        offer_id = verify_offer_token(ctx.settings.approval_secret, token)
        if not offer_id:
            return HTMLResponse(
                _candidate_status_page(ok=False, title="Invalid Scheduling Link",
                                       message="The scheduling link is invalid or malformed."),
                status_code=403,
            )
        with ctx.db.session() as s:
            offer = s.get(CandidateSlotOffer, offer_id)
            if not offer:
                return HTMLResponse(
                    _candidate_status_page(ok=False, title="Invalid Scheduling Link",
                                           message="This scheduling link does not match an active offer."),
                    status_code=403,
                )
            if utcnow() > offer.expires_at:
                if offer.status == "ACTIVE":
                    offer.status = "EXPIRED"
                req_obj = s.get(SchedulingRequest, offer.scheduling_request_id)
                app_obj = s.get(Application, offer.application_id)
                job = s.get(JobOpening, app_obj.job_id) if app_obj and app_obj.job_id else None
                cand = s.get(Candidate, app_obj.candidate_id) if app_obj and app_obj.candidate_id else None
                disp_tz = resolve_tz(offer.display_timezone) or round_tz(s.get(InterviewRound, req_obj.interview_round_id))
                exp_local = utc_to_local(offer.expires_at, disp_tz)
                resp = HTMLResponse(
                    _expired_scheduling_page(
                        candidate_name=safe_name(cand.full_name if cand else None) if cand else "",
                        job_title=job.title if job else "",
                        request_ref=req_obj.id if req_obj else offer.scheduling_request_id,
                        expires_text=f"{exp_local:%a %d %b %Y %H:%M} {exp_local.tzname()}",
                    ),
                    status_code=410,
                )
                resp.set_cookie("vtab_candidate_session",
                                _sign_role_cookie(ctx.settings.approval_secret, "candidate", offer.id),
                                httponly=True, samesite="lax", max_age=3600 * 24)
                return resp
            if offer.status != "ACTIVE":
                resp = HTMLResponse(
                    _candidate_status_page(
                        ok=True,
                        title="Already Submitted",
                        message=(
                            "Your interview availability response has already been recorded successfully. "
                            "Your response is with the recruitment team. You will receive an email notification "
                            "once your interview is scheduled."
                        ),
                    ),
                    status_code=409,
                )
                resp.set_cookie("vtab_candidate_session",
                                _sign_role_cookie(ctx.settings.approval_secret, "candidate", offer.id),
                                httponly=True, samesite="lax", max_age=3600 * 24)
                return resp
            req = s.get(SchedulingRequest, offer.scheduling_request_id)
            app_obj = s.get(Application, offer.application_id)
            rnd = s.get(InterviewRound, req.interview_round_id) if req else None
            if not req or not app_obj or not rnd:
                return HTMLResponse(
                    _candidate_status_page(ok=False, title="Scheduling Link Unavailable",
                                           message="This interview scheduling request is no longer active."),
                    status_code=410,
                )
            job = s.get(JobOpening, app_obj.job_id) if app_obj.job_id else None
            cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
            disp_tz = resolve_tz(offer.display_timezone) or round_tz(rnd)
            exp_local = utc_to_local(offer.expires_at, disp_tz)
            options_list = _offer_options(s, offer, disp_tz)
            intro = (
                "The Admin has provided the following interview availability. Please select your preferred slot."
                if options_list else
                "Please propose your preferred interview date and time below."
            )
            resp = templates.TemplateResponse(
                request,
                "scheduling_candidate.html",
                {
                    "token": token,
                    "candidate_name": safe_name(cand.full_name if cand else None),
                    "job_title": job.title if job else "Role",
                    "round_name": rnd.name,
                    "interview_type": rnd.interview_type,
                    "duration": rnd.duration_minutes,
                    "display_tz": getattr(disp_tz, "key", rnd.timezone),
                    "expires_at": f"{exp_local:%a %d %b %Y %H:%M} {exp_local.tzname()}",
                    "intro": intro,
                    "options_list": options_list,
                    "yes_no": bool(ctx.settings.scheduling_recruiter_confirmation and options_list),
                    "selected_val": "",
                    "form_vals": {},
                    "error": "",
                    "success": "",
                    "confirmed_when": "",
                    "interview_ref": "",
                    "meet_url": "",
                },
            )
            resp.set_cookie("vtab_candidate_session",
                            _sign_role_cookie(ctx.settings.approval_secret, "candidate", offer.id),
                            httponly=True, samesite="lax", max_age=3600 * 24)
            return resp

    @app.post("/scheduling/candidate", response_class=HTMLResponse)
    async def candidate_scheduling_submit(request: Request):
        from app.db.models import AdminAvailabilitySlot, CandidateSlotOffer, Interview, InterviewRound, MeetingLink, SchedulingRequest
        from app.domain.states import SchedState as Q
        from app.scheduling.agent import CalendarRetry, _book
        from app.scheduling.core import (
            cancel_reminders, create_scheduling_request, request_admin_availability, round_tz, sched_event,
            sched_transition, walk,
        )
        from app.scheduling.parsing import verify_offer_token
        from app.scheduling.timeutil import fmt_range, resolve_tz, utc_to_local

        form = await request.form()
        token = str(form.get("token", ""))
        form_vals = {k: str(v) for k, v in form.items()}
        selection = form_vals.get("selection", "").strip()
        offer_id = verify_offer_token(ctx.settings.approval_secret, token)
        if not offer_id:
            return HTMLResponse(
                _candidate_status_page(ok=False, title="Invalid Scheduling Link",
                                       message="The scheduling link is invalid or malformed."),
                status_code=403,
            )
        with ctx.db.session() as s:
            offer = s.get(CandidateSlotOffer, offer_id)
            if not offer:
                return HTMLResponse(
                    _candidate_status_page(ok=False, title="Invalid Scheduling Link",
                                           message="This scheduling link does not match an active offer."),
                    status_code=403,
                )
            if utcnow() > offer.expires_at:
                if offer.status == "ACTIVE":
                    offer.status = "EXPIRED"
                req_obj = s.get(SchedulingRequest, offer.scheduling_request_id)
                app_obj = s.get(Application, offer.application_id)
                job = s.get(JobOpening, app_obj.job_id) if app_obj and app_obj.job_id else None
                cand = s.get(Candidate, app_obj.candidate_id) if app_obj and app_obj.candidate_id else None
                disp_tz = resolve_tz(offer.display_timezone) or round_tz(s.get(InterviewRound, req_obj.interview_round_id))
                exp_local = utc_to_local(offer.expires_at, disp_tz)
                return HTMLResponse(
                    _expired_scheduling_page(
                        candidate_name=safe_name(cand.full_name if cand else None) if cand else "",
                        job_title=job.title if job else "",
                        request_ref=req_obj.id if req_obj else offer.scheduling_request_id,
                        expires_text=f"{exp_local:%a %d %b %Y %H:%M} {exp_local.tzname()}",
                    ),
                    status_code=410,
                )
            if offer.status != "ACTIVE":
                return HTMLResponse(
                    _candidate_status_page(
                        ok=True,
                        title="Already Submitted",
                        message=(
                            "Your interview availability response has already been recorded successfully. "
                            "Your response is with the recruitment team. You will receive an email notification "
                            "once your interview is scheduled."
                        ),
                    ),
                    status_code=409,
                )

            req = s.get(SchedulingRequest, offer.scheduling_request_id)
            app_obj = s.get(Application, offer.application_id)
            rnd = s.get(InterviewRound, req.interview_round_id) if req else None
            if not req or not app_obj or not rnd:
                return HTMLResponse(
                    _candidate_status_page(ok=False, title="Scheduling Link Unavailable",
                                           message="This interview scheduling request is no longer active."),
                    status_code=410,
                )
            job = s.get(JobOpening, app_obj.job_id) if app_obj.job_id else None
            cand = s.get(Candidate, app_obj.candidate_id) if app_obj.candidate_id else None
            cand_name = safe_name(cand.full_name if cand else None)
            disp_tz = resolve_tz(offer.display_timezone) or round_tz(rnd)
            exp_local = utc_to_local(offer.expires_at, disp_tz)
            options_list = _offer_options(s, offer, disp_tz)
            yes_no = bool(ctx.settings.scheduling_recruiter_confirmation and options_list)

            def _rerender(err: str):
                return templates.TemplateResponse(
                    request,
                    "scheduling_candidate.html",
                    {
                        "token": token,
                        "candidate_name": cand_name,
                        "job_title": job.title if job else "Role",
                        "round_name": rnd.name,
                        "interview_type": rnd.interview_type,
                        "duration": rnd.duration_minutes,
                        "display_tz": getattr(disp_tz, "key", rnd.timezone),
                        "expires_at": f"{exp_local:%a %d %b %Y %H:%M} {exp_local.tzname()}",
                        "intro": "Please select your preferred interview slot.",
                        "options_list": options_list,
                        "yes_no": yes_no,
                        "selected_val": selection,
                        "form_vals": form_vals,
                        "error": err,
                        "success": "",
                        "confirmed_when": "",
                        "interview_ref": "",
                        "meet_url": "",
                    },
                    status_code=400,
                )

            if not selection:
                return _rerender("Please select an option, custom date, or provide a reason.")

            if selection.startswith("option_"):
                try:
                    chosen_n = int(selection.split("_", 1)[1])
                except ValueError:
                    return _rerender("Invalid option selected.")
                match = next((o for o in (offer.options or []) if o["n"] == chosen_n), None)
                if not match:
                    return _rerender("Selected option is no longer available.")
                slot = s.get(AdminAvailabilitySlot, match["slot_id"])
                if not slot:
                    return _rerender("Selected slot could not be found.")
                if ctx.settings.scheduling_recruiter_confirmation:
                    from app.scheduling.default_slots import SlotUnavailable, candidate_accepts_slot
                    req_id, slot_start, slot_end = req.id, slot.start_utc, slot.end_utc
                    job_title = job.title if job else "Role"
                    try:
                        outcome = candidate_accepts_slot(ctx, s, req, offer, slot, actor=app_obj.reply_to_addr,
                                                         via="web")
                    except SlotUnavailable:
                        return _rerender("Sorry, that slot was just booked for another interview. "
                                         "Please choose another available slot.")
                    except ValueError:
                        return HTMLResponse(
                            _candidate_status_page(
                                ok=True,
                                title="Already Submitted",
                                message=(
                                    "Your interview availability response has already been recorded successfully. "
                                    "Your response is with the recruitment team. You will receive an email notification "
                                    "once your interview is scheduled."
                                ),
                            ),
                            status_code=409,
                        )
                    if outcome.auto_confirmed and outcome.interview is not None:
                        iv = outcome.interview
                        return templates.TemplateResponse(request, "scheduling_candidate.html", {
                            "token": token, "candidate_name": cand_name, "job_title": job_title,
                            "form_vals": {}, "selected_val": "", "error": "",
                            "success": "Your interview is confirmed! A confirmation email with the meeting details "
                                       "has been sent to you and to the recruiter.",
                            "confirmed": True,
                            "confirmed_when": fmt_range(iv.start_utc or slot_start, iv.end_utc or slot_end, disp_tz),
                            "interview_ref": iv.id, "meet_url": iv.meet_url or "",
                            "round_name": rnd.name, "duration": rnd.duration_minutes,
                        })
                    return templates.TemplateResponse(request, "scheduling_candidate.html", {
                        "token": token, "candidate_name": cand_name, "job_title": job_title,
                        "form_vals": {}, "selected_val": "", "error": "",
                        "success": "Thank you! Your availability has been sent to the recruiter. You will receive "
                                   "the final interview confirmation email once the recruiter confirms the slot.",
                        "confirmed_when": "", "pending_when": fmt_range(slot_start, slot_end, disp_tz),
                        "interview_ref": "", "meet_url": "", "request_ref": req_id,
                    })
                offer.status = "ACCEPTED"
                offer.selected_slot_id = slot.id
                offer.response_kind = "ACCEPT_SLOT"
                offer.responded_at = utcnow()
                for o in offer.options:
                    if o["slot_id"] != slot.id:
                        other = s.get(AdminAvailabilitySlot, o["slot_id"])
                        if other and other.status == "OFFERED":
                            other.status = "RELEASED"
                cancel_reminders(s, req_id=req.id)
                sched_transition(s, req, Q.CANDIDATE_ACCEPTED, reason=f"candidate accepted option {chosen_n} via web",
                                 actor=app_obj.reply_to_addr, payload={"slot": slot.id, "offer": offer.id})
                sched_event(s, app_obj.id, "CANDIDATE_ACCEPTED", req=req, actor=app_obj.reply_to_addr,
                            payload={"slot": slot.id})
                try:
                    _book(ctx, s, req, slot)
                except CalendarRetry:
                    enqueue_task(s, "BOOK_INTERVIEW", {"request_id": req.id, "slot_id": slot.id},
                                 idempotency_key=f"book:{req.id}:{slot.id}", application_id=app_obj.id, max_attempts=8)
                except Exception as exc:
                    log.warning("Deferred booking for %s after calendar/booking error: %s", req.id, exc)
                    enqueue_task(s, "BOOK_INTERVIEW", {"request_id": req.id, "slot_id": slot.id},
                                 idempotency_key=f"book:{req.id}:{slot.id}", application_id=app_obj.id, max_attempts=8)
                iv = s.scalar(select(Interview).where(Interview.scheduling_request_id == req.id))
                return templates.TemplateResponse(
                    request,
                    "scheduling_candidate.html",
                    {
                        "token": token,
                        "candidate_name": cand_name,
                        "job_title": job.title if job else "Role",
                        "form_vals": {},
                        "selected_val": "",
                        "error": "",
                        "success": "Your interview slot is confirmed! Confirmation emails have been sent.",
                        "confirmed_when": fmt_range(slot.start_utc, slot.end_utc, disp_tz),
                        "interview_ref": iv.id if iv else req.id,
                        "meet_url": iv.meet_url if iv and iv.meet_url else "",
                    },
                )

            pref_date, pref_time = "", ""
            if selection == "custom":
                c_date = form_vals.get("custom_date", "").strip()
                c_time = form_vals.get("custom_time", "").strip()
                c_rem = form_vals.get("custom_remarks", "").strip()
                if not c_date or not c_time:
                    return _rerender("Please choose both your preferred date and time.")
                pref_date, pref_time = c_date, c_time
                raw_pref = f"Preferred custom slot: {c_date} {c_time} {getattr(disp_tz, 'key', rnd.timezone)}"
                if c_rem:
                    raw_pref += f" — Remarks: {c_rem}"
                summary = f"{c_date} {c_time}"
            elif selection == "none" and yes_no:
                from app.scheduling.default_slots import candidate_not_available
                candidate_not_available(ctx, s, req, offer, actor=app_obj.reply_to_addr,
                                        reason=form_vals.get("none_reason", ""))
                return templates.TemplateResponse(request, "scheduling_candidate.html", {
                    "token": token, "candidate_name": cand_name, "job_title": job.title if job else "Role",
                    "form_vals": {}, "selected_val": "", "error": "",
                    "success": "Thank you for letting us know. The recruiter has been notified and will send you "
                               "new interview slots.",
                    "confirmed_when": "", "interview_ref": "", "meet_url": "",
                })
            elif selection == "none":
                n_reason = form_vals.get("none_reason", "").strip()
                if not n_reason:
                    return _rerender("Please mention your preferred interview date, time, or reason.")
                raw_pref = n_reason
                summary = n_reason[:120]
            else:
                return _rerender("Invalid selection.")

            offer.status = "RESCHEDULE_REQUESTED"
            offer.response_kind = "RESCHEDULE_REQUEST"
            offer.responded_at = utcnow()
            cancel_reminders(s, req_id=req.id)
            sched_transition(s, req, Q.CANDIDATE_RESCHEDULE_REQUESTED, reason="candidate requested custom slot via web",
                             actor=app_obj.reply_to_addr)
            sched_event(s, app_obj.id, "CANDIDATE_RESCHEDULE_REQUESTED", req=req, actor=app_obj.reply_to_addr,
                        payload={"raw": raw_pref})
            pref_dict = {
                "raw": raw_pref,
                "summary": summary,
                "date": pref_date,
                "time": pref_time,
                "tz": getattr(disp_tz, "key", rnd.timezone),
            }
            new_req = create_scheduling_request(
                ctx, s, app_obj, rnd, kind="RESCHEDULE",
                reason=f"candidate requested custom date via web: {summary}",
                parent=req, preference=pref_dict,
            )
            walk(s, new_req, Q.RESCHEDULE_PREFERENCE_CAPTURED, reason="candidate custom date captured")
            request_admin_availability(ctx, s, new_req, heading="Reschedule availability needed (candidate custom request)")
            return templates.TemplateResponse(
                request,
                "scheduling_candidate.html",
                {
                    "token": token,
                    "candidate_name": cand_name,
                    "job_title": job.title if job else "Role",
                    "form_vals": {},
                    "selected_val": "",
                    "error": "",
                    "success": "Your preferred date/time request has been sent to the interviewer for approval.",
                    "confirmed_when": "",
                    "interview_ref": "",
                    "meet_url": "",
                },
            )

    def _dashboard_actor(request: Request, rnd) -> str:
        who = _verify_role_cookie(ctx.settings.approval_secret, request.cookies.get("vtab_recruiter_session", ""),
                                  "recruiter")
        if who and "@" in who:
            return who.lower()
        return (rnd.coordinator if rnd is not None and rnd.coordinator else "dashboard")

    def _dash_round(s, app_id: str):
        from app.db.models import InterviewRound
        from app.scheduling.core import active_request
        req = active_request(s, app_id)
        if req is not None:
            return s.get(InterviewRound, req.interview_round_id)
        return s.scalar(select(InterviewRound).where(InterviewRound.application_id == app_id)
                        .order_by(InterviewRound.round_order.desc()))

    @app.get("/dashboard/{app_id}/scheduling/slots")
    def dashboard_slots(app_id: str, date: str = ""):
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                raise HTTPException(status_code=404, detail="Application not found")
            rnd = _dash_round(s, app_id)
            if rnd is None:
                return JSONResponse({"detail": "Interview scheduling has not started for this candidate."},
                                    status_code=409)
            return JSONResponse(_slot_ui(ctx, s, rnd, app_obj, date))

    @app.post("/dashboard/{app_id}/scheduling/send-slots")
    async def dashboard_send_slots(app_id: str, request: Request):
        from urllib.parse import quote_plus
        from app.db.models import Interview
        from app.scheduling.default_slots import SchedulingError as _SE, ensure_request, send_default_slots
        form = await request.form()
        day = str(form.get("slot_date", "")).strip()
        keys = [str(v) for v in form.getlist("slot_keys")]
        back = f"/dashboard/{app_id}"
        if not day:
            return RedirectResponse(url=f"{back}?err=Pick+an+interview+date#interview-scheduling", status_code=303)
        try:
            with ctx.db.session() as s:
                app_obj = s.get(Application, app_id)
                if not app_obj:
                    raise HTTPException(status_code=404, detail="Application not found")
                if s.scalar(select(Interview.id).where(Interview.application_id == app_id,
                                                       Interview.status == "SCHEDULED")):
                    raise _SE("an interview is already confirmed for this candidate")
                req = ensure_request(ctx, s, app_obj)
                rnd = _dash_round(s, app_id)
                send_default_slots(ctx, s, req, day, keys or None, actor=_dashboard_actor(request, rnd))
        except _SE as exc:
            return RedirectResponse(url=f"{back}?err={quote_plus(str(exc))}#interview-scheduling", status_code=303)
        return RedirectResponse(url=f"{back}?msg=Interview+slots+for+{day}+sent+to+the+candidate#interview-scheduling",
                                status_code=303)

    @app.post("/dashboard/{app_id}/scheduling/confirm")
    async def dashboard_confirm_interview(app_id: str, request: Request):
        from urllib.parse import quote_plus
        from app.db.models import SchedulingRequest
        from app.scheduling.default_slots import SchedulingError as _SE, confirm_interview, decline_selection
        form = await request.form()
        action = str(form.get("action", "confirm"))
        back = f"/dashboard/{app_id}"
        confirmed = False
        try:
            with ctx.db.session() as s:
                req = s.get(SchedulingRequest, str(form.get("request_id", "")))
                if req is None or req.application_id != app_id:
                    raise _SE("no candidate selection is awaiting confirmation")
                actor = _dashboard_actor(request, _dash_round(s, app_id))
                if action == "decline":
                    decline_selection(ctx, s, req, actor=actor, reason=str(form.get("reason", "")))
                    msg = "Slot released - pick another date and send fresh slots"
                else:
                    iv = confirm_interview(ctx, s, req, actor=actor)
                    confirmed = iv is not None
                    msg = "Interview confirmed and confirmation emails sent"
        except _SE as exc:
            return RedirectResponse(url=f"{back}?err={quote_plus(str(exc))}#interview-scheduling", status_code=303)
        if confirmed:
            from app.agents.communication import dispatch_outbox
            try:
                dispatch_outbox(ctx, limit=10)
            except Exception as exc:
                log.warning("Post-confirm outbox dispatch deferred for %s: %s", app_id, exc)
        return RedirectResponse(url=f"{back}?msg={quote_plus(msg)}#interview-scheduling", status_code=303)

    @app.post("/dashboard/{app_id}/scheduling/resend")
    def resend_scheduling_offer(app_id: str):
        from app.db.models import AdminAvailabilityRequest, CandidateSlotOffer, Interview, SchedulingRequest
        from app.domain.states import SchedState as Q
        from app.scheduling.core import cancel_reminders, request_admin_availability, walk

        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                raise HTTPException(status_code=404, detail="Application not found")
            existing_iv = s.scalar(select(Interview).where(Interview.application_id == app_id,
                                                            Interview.status == "SCHEDULED"))
            if existing_iv:
                return RedirectResponse(url=f"/dashboard/{app_id}?msg=Interview+already+confirmed", status_code=303)
            req = s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app_id)
                            .order_by(SchedulingRequest.created_at.desc())).first()
            if not req:
                return RedirectResponse(url=f"/dashboard/{app_id}?err=No+scheduling+request+found", status_code=303)
            for off in s.scalars(select(CandidateSlotOffer).where(CandidateSlotOffer.scheduling_request_id == req.id,
                                                                   CandidateSlotOffer.status == "ACTIVE")):
                off.status = "SUPERSEDED"
                cancel_reminders(s, target_id=off.id)
            for aar in s.scalars(select(AdminAvailabilityRequest).where(
                    AdminAvailabilityRequest.scheduling_request_id == req.id,
                    AdminAvailabilityRequest.status.in_(["PENDING", "CLARIFICATION_REQUESTED"]))):
                aar.status = "SUPERSEDED"
                cancel_reminders(s, target_id=aar.id)
            if Q(req.status) not in (Q.AWAITING_ADMIN_AVAILABILITY, Q.ADMIN_AVAILABILITY_REQUESTED):
                walk(s, req, Q.AWAITING_ADMIN_AVAILABILITY, reason="admin initiated resend scheduling offer")
            request_admin_availability(ctx, s, req, heading="Resend scheduling offer - confirm interview availability")
        return RedirectResponse(url=f"/dashboard/{app_id}?msg=New+scheduling+availability+request+sent+to+Admin", status_code=303)

    # ----------------------------------------------------------------------- Phase 3: AI Interview & Coding
    def _auth_interview_token(request: Request, session_id: str, *, allow_proctor: bool = False):
        from app.interview.tokens import verify_interview_token
        tok = request.query_params.get("token") or request.headers.get("X-Interview-Token", "")
        if not tok:
            return None
        info = verify_interview_token(ctx.settings.approval_secret, tok)
        if info is None or info.session_id != session_id:
            return None
        if info.prefix == "PRC" and not allow_proctor:
            return None
        return info

    @app.post("/dashboard/{app_id}/interview/select-set")
    def select_phase3_question_set(
        app_id: str,
        selected_set: str = Form(...),
        selected_by: str = Form("admin"),
        override_reason: str = Form(""),
    ):
        from urllib.parse import quote_plus
        from app.interview.service import InterviewService
        with ctx.db.session() as s:
            try:
                sel = InterviewService(ctx).select_question_set_for_application(
                    s,
                    application_id=app_id,
                    selected_set=selected_set,
                    selected_by=selected_by.strip() or "admin",
                    override_reason=override_reason,
                )
            except ValueError as exc:
                return RedirectResponse(url=f"/dashboard/{app_id}?err={quote_plus(str(exc))}", status_code=303)
        return RedirectResponse(
            url=f"/dashboard/{app_id}?msg={quote_plus(f'Selected Set {sel.selected_set} (v{sel.question_bank_version}) for interview.')}",
            status_code=303,
        )

    @app.post("/dashboard/{app_id}/interview/launch")
    def launch_phase3_interview(app_id: str):
        from urllib.parse import quote_plus
        from app.db.models import CandidateQuestionSetSelection, Interview
        from app.interview.service import InterviewService
        with ctx.db.session() as s:
            sel = s.scalar(
                select(CandidateQuestionSetSelection).where(
                    CandidateQuestionSetSelection.application_id == app_id,
                    CandidateQuestionSetSelection.is_active == True,  # noqa: E712
                )
            )
            if sel is None:
                return RedirectResponse(
                    url=f"/dashboard/{app_id}?err={quote_plus('Please select Set A or Set B in Interview Question Set Selection before launching.')}",
                    status_code=303,
                )
            iv = s.scalar(
                select(Interview)
                .where(Interview.application_id == app_id, Interview.status.in_(["SCHEDULED", "RESCHEDULED"]))
                .order_by(Interview.created_at.desc())
            )
            if iv is None:
                return RedirectResponse(url=f"/dashboard/{app_id}?err={quote_plus('No confirmed interview found.')}", status_code=303)
            svc = InterviewService(ctx)
            sess, _, _ = svc.create_session_for_interview(
                s, interview_id=iv.id, send_invitation=True, actor="recruiter", question_set=sel.selected_set
            )
            msg = f"Phase 3 interview workspace {sess.id} (Set {sess.selected_set}) ready and invitation queued."
        return RedirectResponse(url=f"/dashboard/{app_id}?msg={quote_plus(msg)}", status_code=303)

    @app.get("/interview/candidate", response_class=HTMLResponse)
    def candidate_interview_workspace(request: Request, token: str = ""):
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        from app.interview.tokens import verify_interview_token
        info = verify_interview_token(ctx.settings.approval_secret, token, expected_prefix="INT")
        if info is None:
            return HTMLResponse(
                _candidate_status_page(
                    ok=False,
                    title="Invalid or Expired Interview Link",
                    message="This interview link is invalid or has expired. Please contact the recruitment team for a new link.",
                ),
                status_code=403,
            )
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, info.session_id)
            if sess is None:
                return HTMLResponse(
                    _candidate_status_page(ok=False, title="Interview Not Found", message="No matching interview session was found."),
                    status_code=404,
                )
            if sess.jitsi_room_closed:
                resp410 = HTMLResponse(
                    _candidate_status_page(
                        ok=True,
                        title="Interview Completed",
                        message="This interview session has already been completed and closed. Thank you for participating.",
                    ),
                    status_code=410,
                )
                resp410.set_cookie(
                    "vtab_candidate_session",
                    _sign_role_cookie(ctx.settings.approval_secret, "candidate", info.subject_email),
                    httponly=True,
                    samesite="lax",
                    max_age=3600 * 12,
                )
                return resp410
            svc = InterviewService(ctx)
            svc.mark_link_opened(s, sess, actor=info.subject_email)
            ws = svc.get_workspace_state(s, sess)
        resp = templates.TemplateResponse(request, "interview_workspace.html", {"ws": ws, "token": token})
        resp.set_cookie(
            "vtab_candidate_session",
            _sign_role_cookie(ctx.settings.approval_secret, "candidate", info.subject_email),
            httponly=True,
            samesite="lax",
            max_age=3600 * 12,
        )
        return resp

    @app.get("/api/interviews/{session_id}/workspace")
    def api_interview_workspace(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            return JSONResponse(InterviewService(ctx).get_workspace_state(s, sess))

    @app.post("/api/interviews/{session_id}/consent")
    async def api_interview_consent(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                c = InterviewService(ctx).record_consent(
                    s,
                    sess,
                    transcription_consented=bool(body.get("transcription_consented", False)),
                    recording_consented=bool(body.get("recording_consented", False)),
                    proctoring_acknowledged=bool(body.get("proctoring_acknowledged", False)),
                    actor=info.subject_email,
                )
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)
            return JSONResponse({"status": sess.status, "transcription_consented": c.transcription_consented, "recording_consented": c.recording_consented})

    @app.post("/api/interviews/{session_id}/device-check")
    async def api_interview_device_check(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                dc = InterviewService(ctx).record_device_check(
                    s,
                    sess,
                    microphone_ok=bool(body.get("microphone_ok", False)),
                    camera_ok=bool(body.get("camera_ok", False)),
                    speaker_ok=bool(body.get("speaker_ok", False)),
                    network_ok=bool(body.get("network_ok", False)),
                    browser_info=str(body.get("browser_info", "")),
                    actor=info.subject_email,
                )
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)
            return JSONResponse({"status": sess.status, "microphone_ok": dc.microphone_ok})

    @app.post("/api/interviews/{session_id}/join")
    def api_interview_join(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                return JSONResponse(InterviewService(ctx).join_session(s, sess, actor=info.subject_email))
            except ValueError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=409)
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.post("/api/interviews/{session_id}/pause")
    def api_interview_pause(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            InterviewService(ctx).pause_session(s, sess, actor=info.subject_email)
            return JSONResponse({"status": sess.status})

    @app.post("/api/interviews/{session_id}/resume")
    def api_interview_resume(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                InterviewService(ctx).resume_session(s, sess, actor=info.subject_email)
                return JSONResponse({"status": sess.status})
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.get("/api/interviews/{session_id}/current-question")
    def api_interview_current_question(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            q = InterviewService(ctx).get_current_question(s, sess)
            if q is None:
                return JSONResponse({"question": None})
            return JSONResponse({"question": {"id": q.id, "sequence": q.sequence, "text": q.question_text, "type": q.question_type}})

    @app.post("/api/interviews/{session_id}/answers")
    async def api_interview_answers(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                res = InterviewService(ctx).submit_answer(
                    s,
                    sess,
                    raw_transcript=str(body.get("raw_transcript", "")),
                    normalized_transcript=str(body.get("normalized_transcript", "")),
                    confidence=float(body.get("confidence", 1.0)),
                    candidate_correction=str(body.get("candidate_correction", "")),
                    actor=info.subject_email,
                )
                return JSONResponse(res)
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)
            except ValueError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.post("/api/interviews/{session_id}/transcript-segments")
    async def api_interview_transcript_segments(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            seg = InterviewService(ctx).record_transcript_segment(
                s,
                sess,
                raw_text=str(body.get("raw_text", "")),
                normalized_text=str(body.get("normalized_text", "")),
                confidence=float(body.get("confidence", 1.0)),
                speaker=str(body.get("speaker", "CANDIDATE")),
                question_id=body.get("question_id"),
            )
            return JSONResponse({"segment_id": seg.id, "low_confidence_flag": seg.low_confidence_flag, "consented": seg.consented})

    @app.get("/api/interviews/{session_id}/coding-assessment")
    def api_interview_coding_assessment(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            ws = InterviewService(ctx).get_workspace_state(s, sess)
            return JSONResponse({"coding_assessment": ws.get("coding_assessment")})

    @app.post("/api/interviews/{session_id}/code-runs")
    async def api_interview_code_runs(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                res = InterviewService(ctx).run_code(
                    s,
                    sess,
                    language=str(body.get("language", "python")),
                    source_code=str(body.get("source_code", "")),
                    assessment_id=body.get("assessment_id"),
                    actor=info.subject_email,
                )
                return JSONResponse(res)
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)
            except ValueError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/api/interviews/{session_id}/code-runs/{run_id}")
    def api_interview_code_run_detail(session_id: str, run_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import CodeExecutionRun
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        with ctx.db.session() as s:
            run_row = s.get(CodeExecutionRun, run_id)
            if run_row is None or run_row.interview_session_id != session_id:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            return JSONResponse({
                "run_id": run_row.id,
                "status": run_row.status,
                "visible_passed": run_row.visible_passed,
                "visible_total": run_row.visible_total,
                "stdout": run_row.stdout,
                "stderr": run_row.stderr,
                "security_flags": run_row.security_flags,
            })

    @app.post("/api/interviews/{session_id}/code-submissions")
    async def api_interview_code_submissions(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                sub = InterviewService(ctx).submit_code(
                    s,
                    sess,
                    language=str(body.get("language", "python")),
                    source_code=str(body.get("source_code", "")),
                    assessment_id=body.get("assessment_id"),
                    actor=info.subject_email,
                )
                return JSONResponse({"submission_id": sub.id, "is_final": sub.is_final, "code_sha256": sub.code_sha256, "status": sess.status})
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=503)
            except ValueError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=409)

    @app.post("/api/interviews/{session_id}/complete")
    async def api_interview_complete(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        interrupted = False
        try:
            body = await request.json()
            interrupted = bool(body.get("interrupted", False))
        except Exception:
            pass
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            rep = InterviewService(ctx).complete_session(s, sess, interrupted=interrupted, actor=info.subject_email)
            return JSONResponse({"report_id": rep.id, "status": sess.status})

    @app.post("/api/interviews/{session_id}/proctor/presence")
    async def api_interview_proctor_presence(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None or info.prefix != "PRC":
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                ps = InterviewService(ctx).record_proctor_presence(
                    s,
                    sess,
                    proctor_email=info.subject_email,
                    presence_state=str(body.get("presence_state", "PRESENT")),
                )
                return JSONResponse({"proctor_session_id": ps.id, "presence_state": ps.presence_state})
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.post("/api/interviews/{session_id}/proctor/incidents")
    async def api_interview_proctor_incidents(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id, allow_proctor=True)
        if info is None or info.prefix != "PRC":
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                inc = InterviewService(ctx).record_proctor_incident(
                    s,
                    sess,
                    proctor_email=info.subject_email,
                    category=str(body.get("category", "operational")),
                    note=str(body.get("note", "")),
                    escalated=bool(body.get("escalated", False)),
                )
                return JSONResponse({"incident_id": inc.id, "category": inc.category})
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.get("/api/interviews/{session_id}/report")
    def api_interview_report(session_id: str):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewReport
        with ctx.db.session() as s:
            rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == session_id))
            if rep is None:
                return JSONResponse({"detail": "Report not found"}, status_code=404)
            return JSONResponse({
                "report_id": rep.id,
                "session_status": rep.session_status,
                "summary": rep.summary,
                "evaluation": rep.evaluation,
                "recruiter_review": rep.recruiter_review,
            })

    @app.post("/api/interviews/{session_id}/code-draft")
    async def api_interview_code_draft(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        body = await request.json()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            InterviewService(ctx).save_draft_code(
                s,
                sess,
                assessment_id=body.get("assessment_id"),
                language=str(body.get("language", "python")),
                source_code=str(body.get("source_code", "")),
            )
            return JSONResponse({"saved": True})

    @app.post("/api/interviews/{session_id}/audio")
    async def api_interview_audio(session_id: str, request: Request):
        from fastapi.responses import JSONResponse
        from app.db.models import InterviewSession
        from app.interview.service import InterviewService
        info = _auth_interview_token(request, session_id)
        if info is None:
            return JSONResponse({"detail": "Unauthorized"}, status_code=403)
        raw = await request.body()
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            try:
                art = InterviewService(ctx).save_audio_recording(s, sess, audio_bytes=raw)
                return JSONResponse({"recording_id": art.id, "storage_key": art.storage_key})
            except PermissionError as exc:
                return JSONResponse({"detail": str(exc)}, status_code=403)

    @app.get("/dashboard/{app_id}/interview/{session_id}/report.pdf")
    def download_interview_pdf_report(app_id: str, session_id: str):
        from app.db.models import InterviewReport, InterviewSession
        from app.interview.pdf_report import build_interview_pdf_bytes
        from app.interview.service import InterviewService
        with ctx.db.session() as s:
            rep = s.scalar(
                select(InterviewReport).where(
                    InterviewReport.interview_session_id == session_id,
                    InterviewReport.application_id == app_id,
                )
            )
            if rep is None:
                raise HTTPException(status_code=404, detail="Interview report not found")
            if not rep.evaluation:
                sess = s.get(InterviewSession, session_id)
                if sess is not None:
                    rep = InterviewService(ctx).generate_report(s, sess)
            pdf_bytes = build_interview_pdf_bytes(rep.summary or {}, rep.evaluation or {})
            if rep.pdf_storage_key:
                pdf_dest = ctx.settings.local_storage_dir / rep.pdf_storage_key
                pdf_dest.parent.mkdir(parents=True, exist_ok=True)
                pdf_dest.write_bytes(pdf_bytes)
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'attachment; filename="interview_report_{session_id}.pdf"'},
        )

    @app.post("/dashboard/{app_id}/interview/{session_id}/review")
    def save_interview_recruiter_review(
        app_id: str,
        session_id: str,
        reviewed_by: str = Form(""),
        override_notes: str = Form(""),
    ):
        from urllib.parse import quote_plus
        from app.db.models import InterviewReport
        from app.interview.pdf_report import build_interview_pdf_bytes
        with ctx.db.session() as s:
            rep = s.scalar(
                select(InterviewReport).where(
                    InterviewReport.interview_session_id == session_id,
                    InterviewReport.application_id == app_id,
                )
            )
            if rep is None:
                raise HTTPException(status_code=404, detail="Interview report not found")
            rr = {
                "reviewed_by": reviewed_by.strip(),
                "override_notes": override_notes.strip(),
                "reviewed_at": utcnow().isoformat(),
            }
            rep.recruiter_review = rr
            ev = dict(rep.evaluation or {})
            ev["recruiter_review"] = rr
            rep.evaluation = ev
            if rep.pdf_storage_key:
                pdf_dest = ctx.settings.local_storage_dir / rep.pdf_storage_key
                pdf_dest.parent.mkdir(parents=True, exist_ok=True)
                pdf_dest.write_bytes(build_interview_pdf_bytes(rep.summary or {}, ev))
        return RedirectResponse(url=f"/dashboard/{app_id}?msg={quote_plus('Recruiter review saved.')}", status_code=303)

    @app.get("/admin/questions", response_class=HTMLResponse)
    def admin_questions_index():
        from app.services.role_kb import list_role_kb
        with ctx.db.session() as s:
            roles = list_role_kb(s)
            first_id = roles[0].job_id if roles else "JOB-DATA-ANALYST"
        return RedirectResponse(url=f"/admin/kb/{first_id}/questions", status_code=303)

    @app.get("/admin/kb/{job_id}/questions", response_class=HTMLResponse)
    def admin_kb_questions_page(
        request: Request,
        job_id: str,
        qset: str = "",
        category: str = "",
        difficulty: str = "",
        q: str = "",
        msg: str = "",
        err: str = "",
    ):
        from app.db.models import InterviewQuestion
        from app.interview.common_bank import common_bank_summary, derive_question_category, ensure_common_question_bank
        from app.interview.enhanced_bank import DIFFICULTIES, QUESTION_CATEGORIES
        from app.interview.question_bank import ensure_role_question_bank
        from app.services.role_kb import list_role_kb

        req_set = qset.strip().upper()
        active_set = req_set if req_set in {"A", "B"} else "COMMON"
        diff_filter = difficulty.strip().upper() if difficulty.strip().upper() in DIFFICULTIES else ""
        cat_filter = category.strip() if category.strip() in QUESTION_CATEGORIES else ""
        search_q = q.strip().lower()

        with ctx.db.session() as s:
            all_roles = list_role_kb(s)
            role_cfg = get_role_kb(s, job_id)
            if active_set in {"A", "B"}:
                plan, assessments = ensure_role_question_bank(s, job_id=job_id, question_set=active_set)
            else:
                plan = ensure_common_question_bank(s, job_id=job_id)
                _, assessments = ensure_role_question_bank(s, job_id=job_id, question_set="A")
            bank_summary = common_bank_summary(s, job_id=job_id)
            bank_summary["coding_count"] = len(assessments)
            raw_qs = list(
                s.scalars(
                    select(InterviewQuestion)
                    .where(InterviewQuestion.plan_id == plan.id)
                    .order_by(InterviewQuestion.sequence.asc())
                ).all()
            )
            role_counts = []
            for r in all_roles:
                sm = common_bank_summary(s, job_id=r.job_id)
                role_counts.append({
                    "job_id": r.job_id,
                    "title": r.title,
                    "total": sm["total"],
                    "basic": sm["difficulty_distribution"]["BASIC"],
                    "intermediate": sm["difficulty_distribution"]["INTERMEDIATE"],
                    "advanced": sm["difficulty_distribution"]["ADVANCED"],
                })

        role_title = role_cfg.title if role_cfg else job_id
        enriched_qs = []
        for item in raw_qs:
            cat = derive_question_category(item)
            rub = item.rubric if isinstance(item.rubric, dict) else {}
            if diff_filter and item.difficulty != diff_filter:
                continue
            if cat_filter and cat != cat_filter:
                continue
            if search_q:
                hay = f"{item.question_text} {item.reference_answer or ''} {item.competency} {cat} {' '.join(item.skills or [])}".lower()
                if search_q not in hay:
                    continue
            enriched_qs.append({
                "id": item.id,
                "sequence": item.sequence,
                "role_title": role_title,
                "job_id": job_id,
                "category": cat,
                "bank_type": item.bank_type,
                "difficulty": item.difficulty,
                "competency": item.competency,
                "question_text": item.question_text,
                "reference_answer": item.reference_answer or "",
                "detailed_explanation": rub.get("detailed_explanation") or item.clarification_notes or item.reference_answer or "",
                "evaluation_criteria": rub.get("evaluation_criteria") or "; ".join(str(x) for x in (item.expected_key_points or [])[:3]),
                "sample_answer": rub.get("sample_answer") or item.reference_answer or "",
                "skills": list(item.skills or []),
                "is_active": item.is_active,
            })

        return templates.TemplateResponse(
            request,
            "admin_questions.html",
            {
                "job_id": job_id,
                "role_title": role_title,
                "active_set": active_set,
                "bank_summary": bank_summary,
                "plan": plan,
                "questions": enriched_qs,
                "assessments": assessments,
                "all_roles": all_roles,
                "role_counts": role_counts,
                "categories": QUESTION_CATEGORIES,
                "difficulties": DIFFICULTIES,
                "diff_filter": diff_filter,
                "cat_filter": cat_filter,
                "search_q": q.strip(),
                "msg": msg,
                "err": err,
            },
        )

    @app.post("/admin/kb/{job_id}/questions")
    def admin_kb_questions_add(
        job_id: str,
        question_text: str = Form(...),
        bank_type: str = Form("STANDARD"),
        difficulty: str = Form("INTERMEDIATE"),
        competency: str = Form("general"),
        reference_answer: str = Form(""),
        category: str = Form(""),
        detailed_explanation: str = Form(""),
        evaluation_criteria: str = Form(""),
        sample_answer: str = Form(""),
        skills_csv: str = Form(""),
        question_set: str = Form("COMMON"),
    ):
        from urllib.parse import quote_plus
        from app.interview.common_bank import add_common_question
        from app.interview.question_bank import add_admin_question
        req_set = question_set.strip().upper()
        if category.strip() and not reference_answer.strip():
            return RedirectResponse(
                url=f"/admin/kb/{job_id}/questions?err={quote_plus('Expected answer is required before saving.')}",
                status_code=303,
            )
        skills = [x.strip() for x in skills_csv.split(",") if x.strip()] if skills_csv else None
        with ctx.db.session() as s:
            if req_set in {"A", "B"}:
                add_admin_question(
                    s,
                    job_id=job_id,
                    question_text=question_text,
                    bank_type=bank_type,
                    difficulty=difficulty,
                    competency=competency,
                    question_set=req_set,
                )
                return RedirectResponse(url=f"/admin/kb/{job_id}/questions?qset={req_set}", status_code=303)
            add_common_question(
                s,
                job_id=job_id,
                question_text=question_text,
                bank_type=bank_type,
                difficulty=difficulty,
                competency=competency,
                reference_answer=reference_answer,
                category=category,
                detailed_explanation=detailed_explanation,
                evaluation_criteria=evaluation_criteria,
                sample_answer=sample_answer,
                skills=skills,
            )
        return RedirectResponse(url=f"/admin/kb/{job_id}/questions?msg={quote_plus('Question added to bank.')}", status_code=303)

    @app.post("/admin/kb/{job_id}/questions/{question_id}/edit")
    def admin_kb_questions_edit(
        job_id: str,
        question_id: str,
        question_text: str = Form(...),
        difficulty: str = Form("INTERMEDIATE"),
        category: str = Form("Technical"),
        competency: str = Form("general"),
        reference_answer: str = Form(...),
        detailed_explanation: str = Form(""),
        evaluation_criteria: str = Form(""),
        sample_answer: str = Form(""),
        skills_csv: str = Form(""),
    ):
        from urllib.parse import quote_plus
        from app.interview.common_bank import edit_common_question
        skills = [x.strip() for x in skills_csv.split(",") if x.strip()] if skills_csv else None
        try:
            with ctx.db.session() as s:
                updated = edit_common_question(
                    s,
                    job_id=job_id,
                    question_id=question_id,
                    question_text=question_text,
                    difficulty=difficulty,
                    category=category,
                    competency=competency,
                    reference_answer=reference_answer,
                    detailed_explanation=detailed_explanation,
                    evaluation_criteria=evaluation_criteria,
                    sample_answer=sample_answer,
                    skills=skills,
                )
                if updated is None:
                    return RedirectResponse(
                        url=f"/admin/kb/{job_id}/questions?err={quote_plus('Question not found.')}",
                        status_code=303,
                    )
        except ValueError as exc:
            return RedirectResponse(
                url=f"/admin/kb/{job_id}/questions?err={quote_plus(str(exc))}",
                status_code=303,
            )
        return RedirectResponse(url=f"/admin/kb/{job_id}/questions?msg={quote_plus('Question updated.')}", status_code=303)

    @app.post("/admin/kb/{job_id}/questions/{question_id}/delete")
    def admin_kb_questions_delete(job_id: str, question_id: str):
        from urllib.parse import quote_plus
        from app.interview.common_bank import delete_common_question
        with ctx.db.session() as s:
            ok = delete_common_question(s, job_id=job_id, question_id=question_id)
        if not ok:
            return RedirectResponse(
                url=f"/admin/kb/{job_id}/questions?err={quote_plus('Question not found.')}",
                status_code=303,
            )
        return RedirectResponse(url=f"/admin/kb/{job_id}/questions?msg={quote_plus('Question deleted.')}", status_code=303)

    @app.post("/admin/kb/{job_id}/questions/regenerate")
    def admin_kb_questions_regenerate(job_id: str, question_set: str = Form("COMMON")):
        from app.interview.common_bank import regenerate_common_question_bank
        from app.interview.question_bank import ensure_role_question_bank
        req_set = question_set.strip().upper()
        with ctx.db.session() as s:
            if req_set in {"A", "B"}:
                ensure_role_question_bank(s, job_id=job_id, question_set=req_set, force_regenerate=True)
                return RedirectResponse(url=f"/admin/kb/{job_id}/questions?qset={req_set}", status_code=303)
            regenerate_common_question_bank(s, job_id=job_id)
        return RedirectResponse(url=f"/admin/kb/{job_id}/questions", status_code=303)

    @app.post("/admin/kb/{job_id}/questions/{question_id}/toggle")
    def admin_kb_questions_toggle(job_id: str, question_id: str):
        from app.db.models import InterviewQuestion, InterviewQuestionPlan
        with ctx.db.session() as s:
            q = s.get(InterviewQuestion, question_id)
            if q is not None:
                q.is_active = not q.is_active
                plan = s.get(InterviewQuestionPlan, q.plan_id)
                if plan is not None:
                    plan.version += 1
        return RedirectResponse(url=f"/admin/kb/{job_id}/questions", status_code=303)

    # ----------------------------------------------------------------------- Live Jitsi interview (custom meet tool)
    from app.interview.live_routes import register_live_interview_routes
    register_live_interview_routes(app, ctx, templates=templates, status_page=_candidate_status_page,
                                   sign_role_cookie=_sign_role_cookie)

    # ----------------------------------------------------------------------- Phase 4 (evaluation/onboarding/recovery)
    from app.phase4_routes import register_phase4_routes
    register_phase4_routes(app, ctx)

    # ----------------------------------------------------------------------- Selection, Documents & Onboarding Workflow + Candidate Portals
    def _action_done(app_id: str, message: str) -> RedirectResponse:
        """Spec 2: every dashboard action ends with a visible success banner."""
        from urllib.parse import quote_plus
        return RedirectResponse(url=f"/dashboard/{app_id}?msg={quote_plus(message)}", status_code=303)

    def _action_failed(request: Request, app_id: str, message: str):
        """Spec 2: a failed action re-renders the candidate page with a clear error banner (still HTTP 400)."""
        resp = dashboard_detail(request, app_id, err=message)
        resp.status_code = 400
        return resp

    @app.post("/dashboard/{app_id}/select")
    def dashboard_select_candidate(request: Request, app_id: str, background_tasks: BackgroundTasks,
                                   note: str = Form(default="")):
        from app.agents.onboarding_workflow import _dispatch_best_effort, select_candidate
        err: str | None = None
        with ctx.db.session() as s:
            try:
                res = select_candidate(s, ctx, app_id, actor="recruiter", note=note)
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        oids = res.get("outbox_ids") or []
        if oids:
            background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
        if res.get("already_selected"):
            return _action_done(app_id, "Candidate was already selected - no emails were re-sent.")
        return _action_done(app_id, "Candidate selected. The selection and document verification emails "
                                    "(with the company policy documents) are being sent.")

    @app.post("/dashboard/{app_id}/manual-evaluation")
    def dashboard_manual_evaluation(
        app_id: str,
        background_tasks: BackgroundTasks,
        session_id: str = Form(...),
        reviewed_by: str = Form(""),
        performance_category: str = Form(""),
        feedback: str = Form(""),
        recommendation_override: str = Form(""),
        final_decision: str = Form(""),
    ):
        """Review Update Part 2 / 6C: optional manual evaluation and final decision next to the AI result."""
        from urllib.parse import quote_plus
        from app.agents.onboarding_workflow import _dispatch_best_effort
        from app.interview.autopilot import ManualEvaluationError, record_manual_evaluation
        try:
            with ctx.db.session() as s:
                res = record_manual_evaluation(s, ctx, app_id, session_id, reviewer=reviewed_by,
                                               performance=performance_category, feedback=feedback,
                                               override=recommendation_override, decision=final_decision)
        except ManualEvaluationError as e:
            if e.status_code in (403, 404):
                raise HTTPException(status_code=e.status_code, detail=str(e))
            return RedirectResponse(url=f"/dashboard/{app_id}?err={quote_plus(str(e))}", status_code=303)
        except ValueError as e:  # select/reject guard rails
            return RedirectResponse(url=f"/dashboard/{app_id}?err={quote_plus(str(e))}", status_code=303)
        oids = res.get("outbox_ids") or []
        if oids:
            background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
        return RedirectResponse(url=f"/dashboard/{app_id}?msg={quote_plus('Manual evaluation saved.')}",
                                status_code=303)

    @app.post("/dashboard/{app_id}/reject")
    def dashboard_reject_candidate(request: Request, app_id: str, background_tasks: BackgroundTasks,
                                   note: str = Form(default="")):
        from app.agents.onboarding_workflow import _dispatch_best_effort, reject_candidate
        err: str | None = None
        with ctx.db.session() as s:
            try:
                res = reject_candidate(s, ctx, app_id, actor="recruiter", note=note)
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        if res.get("outbox_id"):
            background_tasks.add_task(_dispatch_best_effort, ctx, res.get("outbox_id"))
        if res.get("already_rejected"):
            return _action_done(app_id, "Candidate was already rejected - no email was re-sent.")
        return _action_done(app_id, "Candidate rejected. The rejection email is being sent.")

    @app.get("/dashboard/{app_id}/onboarding/documents/{doc_key}")
    def dashboard_view_candidate_doc(app_id: str, doc_key: str):
        from app.agents.onboarding_workflow import get_workflow_state
        with ctx.db.session() as s:
            a = s.get(Application, app_id)
            if not a:
                raise HTTPException(status_code=404, detail="Application not found")
            doc = (get_workflow_state(a).get("documents") or {}).get(doc_key)
            if not doc or not doc.get("storage_key"):
                raise HTTPException(status_code=404, detail="Document not found")
            data = ctx.storage.get(doc["storage_key"])
            if data is None:
                raise HTTPException(status_code=404, detail="Document file missing in storage")
            mime = doc.get("mime") or "application/octet-stream"
            fname = doc.get("filename") or doc_key
        return Response(
            content=data,
            media_type=mime,
            headers={
                "Content-Disposition": f'inline; filename="{fname}"',
                "Cache-Control": "no-store",
            },
        )

    @app.post("/dashboard/{app_id}/onboarding/verify-documents")
    async def dashboard_verify_documents(request: Request, app_id: str, background_tasks: BackgroundTasks):
        from app.agents.onboarding_workflow import _dispatch_best_effort, verify_candidate_documents
        form = await request.form()
        action = str(form.get("action") or "APPROVE")
        doc_key = str(form.get("doc_key") or "")
        note = str(form.get("note") or "")
        correction_docs = [str(x) for x in form.getlist("correction_docs")]
        if action.startswith("APPROVE_ONE:"):
            doc_key = action.split(":", 1)[1]
            action = "APPROVE_ONE"
        elif action.startswith("CORRECT_ONE:"):
            correction_docs = [action.split(":", 1)[1]]
            action = "REQUEST_CORRECTION"
        err: str | None = None
        with ctx.db.session() as s:
            try:
                res = verify_candidate_documents(
                    s, ctx, app_id, action, actor="recruiter", doc_key=doc_key, correction_docs=correction_docs, note=note
                )
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        if res.get("outbox_id"):
            background_tasks.add_task(_dispatch_best_effort, ctx, res.get("outbox_id"))
        return _action_done(app_id, f"Document verification updated. Current status: {res.get('status') or 'updated'}.")

    @app.post("/dashboard/{app_id}/onboarding/approve-send")
    async def dashboard_approve_send_onboarding(request: Request, app_id: str, background_tasks: BackgroundTasks):
        from app.agents.onboarding_workflow import _dispatch_best_effort, approve_and_send_onboarding
        form = await request.form()
        data = {k: str(v) for k, v in form.items()}
        err: str | None = None
        with ctx.db.session() as s:
            try:
                res = approve_and_send_onboarding(s, ctx, app_id, data, actor="recruiter")
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        oids = res.get("outbox_ids") or ([res["outbox_id"]] if res.get("outbox_id") else [])
        if oids:
            background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
        if res.get("already_onboarded"):
            return _action_done(app_id, "Candidate is already onboarded - no email was re-sent.")
        return _action_done(app_id, "Onboarding approved. The onboarding confirmation email is being sent.")

    @app.post("/dashboard/{app_id}/onboarding/status")
    def dashboard_update_onboarding_status(request: Request, app_id: str, background_tasks: BackgroundTasks,
                                           status: str = Form(...), note: str = Form(default="")):
        from app.agents.onboarding_workflow import _dispatch_best_effort, update_joining_status
        err: str | None = None
        with ctx.db.session() as s:
            try:
                res = update_joining_status(s, ctx, app_id, status, actor="recruiter", note=note)
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        oids = res.get("outbox_ids") or ([res["outbox_id"]] if res.get("outbox_id") else [])
        if oids:
            background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
        if res.get("unchanged"):
            return _action_done(app_id, f"Status is already {status} - nothing changed.")
        return _action_done(app_id, f"Joining status updated to {status}.")

    @app.post("/dashboard/{app_id}/policy-agreement/approve")
    def dashboard_approve_policy_agreement(
        request: Request,
        app_id: str,
        employment_type: str = Form(""),
        designation: str = Form(""),
        internship_months: str = Form(""),
        internship_compensation: str = Form(""),
        training_months: str = Form(""),
        stipend: str = Form(""),
        probation_months: str = Form(""),
        probation_salary: str = Form(""),
        post_probation_months: str = Form(""),
        post_probation_salary: str = Form(""),
        work_start_time: str = Form(""),
        work_end_time: str = Form(""),
        work_location: str = Form(""),
        leave_policy: str = Form(""),
        salary_payout_day: str = Form(""),
        resignation_threshold_months: str = Form(""),
        early_resignation_penalty_months: str = Form(""),
        notice_period_days: str = Form(""),
        notice_failure_penalty_months: str = Form(""),
    ):
        """HR configures and approves candidate-specific policy terms and generates a versioned PDF."""
        from app.agents.policy_agreement import approve_and_generate_policy_agreement
        raw_terms = {
            "employment_type": employment_type,
            "designation": designation,
            "internship_months": internship_months,
            "internship_compensation": internship_compensation,
            "training_months": training_months,
            "stipend": stipend,
            "probation_months": probation_months,
            "probation_salary": probation_salary,
            "post_probation_months": post_probation_months,
            "post_probation_salary": post_probation_salary,
            "work_start_time": work_start_time,
            "work_end_time": work_end_time,
            "work_location": work_location,
            "leave_policy": leave_policy,
            "salary_payout_day": salary_payout_day,
            "resignation_threshold_months": resignation_threshold_months,
            "early_resignation_penalty_months": early_resignation_penalty_months,
            "notice_period_days": notice_period_days,
            "notice_failure_penalty_months": notice_failure_penalty_months,
        }
        err: str | None = None
        ver = 1
        with ctx.db.session() as s:
            try:
                ag = approve_and_generate_policy_agreement(ctx, s, app_id, raw_terms, actor="recruiter")
                ver = ag.policy_version
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        return _action_done(app_id, f"Policy Agreement v{ver} approved and generated.")

    @app.get("/dashboard/{app_id}/policy-agreement.pdf")
    def dashboard_download_policy_agreement_pdf(app_id: str):
        """Download the active approved candidate-specific Policy Agreement PDF (strictly scoped to app_id)."""
        from app.agents.policy_agreement import get_active_policy_agreement
        with ctx.db.session() as s:
            ag = get_active_policy_agreement(s, app_id)
            if not ag or ag.application_id != app_id or not ag.storage_key:
                raise HTTPException(status_code=404, detail="No approved policy agreement found for this candidate")
            pdf_bytes = ctx.storage.get(ag.storage_key)
            fname = ag.filename or f"Policy_Agreement_{app_id}_v{ag.policy_version}.pdf"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{fname}"'},
        )

    @app.get("/dashboard/{app_id}/offer-letter.pdf")
    def dashboard_download_offer_letter_pdf(app_id: str):
        """Download/preview the active candidate-specific Offer Letter PDF (strictly scoped to app_id)."""
        from app.agents.offer_letter import get_active_offer_letter
        from app.agents.onboarding_workflow import get_workflow_state
        with ctx.db.session() as s:
            ofr = get_active_offer_letter(s, app_id)
            if ofr and ofr.application_id == app_id and ofr.storage_key:
                pdf_bytes = ctx.storage.get(ofr.storage_key)
                fname = ofr.filename or f"Offer_Letter_{app_id}_v{ofr.offer_version}.pdf"
            else:
                app_obj = s.get(Application, app_id)
                wf = get_workflow_state(app_obj) if app_obj else {}
                prev_key = str(wf.get("offer_preview_storage_key") or "")
                if not prev_key:
                    raise HTTPException(status_code=404, detail="No offer letter generated for this candidate yet")
                pdf_bytes = ctx.storage.get(prev_key)
                fname = str(wf.get("offer_preview_filename") or f"Offer_Letter_Preview_{app_id}.pdf")
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{fname}"'},
        )

    @app.post("/dashboard/{app_id}/offer-letter/preview")
    def dashboard_preview_offer_letter(request: Request, app_id: str, joining_date: str = Form("")):
        """Generate a personalized Offer Letter PDF preview using only the recruiter's selected Joining Date."""
        from app.agents.offer_letter import preview_offer_letter
        err: str | None = None
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                err = "Application not found."
            else:
                try:
                    preview_offer_letter(s, ctx, app_obj, joining_date=joining_date, actor="recruiter")
                except ValueError as e:
                    err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        return _action_done(app_id, f"Offer Letter preview generated for Joining Date {joining_date}.")

    @app.post("/dashboard/{app_id}/offer-letter/send")
    def dashboard_send_offer_letter(request: Request, app_id: str, background_tasks: BackgroundTasks, joining_date: str = Form("")):
        """Send the previewed personalized Offer Letter PDF to the candidate's registered email."""
        from app.agents.offer_letter import issue_offer_letter
        from app.agents.onboarding_workflow import _dispatch_best_effort
        err: str | None = None
        outbox_id: str | None = None
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                err = "Application not found."
            else:
                try:
                    res = issue_offer_letter(
                        s, ctx, app_obj, joining_date=joining_date, require_preview=True, actor="recruiter"
                    )
                    outbox_id = res.get("outbox_id")
                except ValueError as e:
                    err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        if outbox_id:
            background_tasks.add_task(_dispatch_best_effort, ctx, outbox_id)
        return _action_done(app_id, "Offer Letter sent to the candidate's registered email.")

    @app.post("/dashboard/{app_id}/offer-letter/resend")
    def dashboard_resend_offer_letter(request: Request, app_id: str, background_tasks: BackgroundTasks):
        """Resend the active Offer Letter email to the candidate's registered email."""
        from app.agents.offer_letter import resend_offer_letter
        from app.agents.onboarding_workflow import _dispatch_best_effort
        err: str | None = None
        outbox_id: str | None = None
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                err = "Application not found."
            else:
                try:
                    res = resend_offer_letter(s, ctx, app_obj, actor="recruiter")
                    outbox_id = res.get("outbox_id")
                except ValueError as e:
                    err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        if outbox_id:
            background_tasks.add_task(_dispatch_best_effort, ctx, outbox_id)
        return _action_done(app_id, "Offer Letter re-sent to the candidate's registered email.")

    @app.post("/dashboard/{app_id}/officehub-sync/retry")
    def dashboard_retry_officehub_sync(request: Request, app_id: str):
        """Queue the OfficeAgent360 intern sync again (after it failed, or once the sync has been set up)."""
        from app.integrations.officehub import retry as retry_officehub_sync
        err: str | None = None
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                err = "Application not found."
            else:
                try:
                    task = retry_officehub_sync(ctx, s, app_obj)
                    if task is None:
                        err = "Nothing to retry: already added, not an internship, or the sync isn't set up."
                except ValueError as e:
                    err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        return _action_done(app_id, "Sending the intern to OfficeAgent360 again.")

    @app.post("/dashboard/{app_id}/onboarding/policy")
    def dashboard_record_policy_decision(request: Request, app_id: str, background_tasks: BackgroundTasks,
                                         decision: str = Form(...)):
        """Recruiter records the candidate's policy decision (e.g. replied outside the email thread or by phone)."""
        from app.agents.onboarding_workflow import _dispatch_best_effort
        from app.agents.policy_acceptance import ACCEPT, DECLINE, apply_policy_decision
        dec = (decision or "").strip().upper()
        err: str | None = None
        with ctx.db.session() as s:
            a = s.get(Application, app_id)
            if a is None:
                raise HTTPException(status_code=404, detail="Application not found")
            try:
                if dec not in (ACCEPT, DECLINE):
                    raise ValueError("Invalid policy decision.")
                res = apply_policy_decision(s, ctx, a, dec, actor="recruiter", source="RECRUITER")
            except ValueError as e:
                err = str(e)
        if err:
            return _action_failed(request, app_id, err)
        background_tasks.add_task(_dispatch_best_effort, ctx, "policy")
        labels = {"ACCEPTED": "Policy acceptance recorded. Onboarding can now continue.",
                  "DECLINED": "Candidate marked Not Interested. Onboarding has been stopped and recruiters notified.",
                  "DUPLICATE": "This policy decision was already recorded."}
        return _action_done(app_id, labels.get(res["result"], "Policy decision recorded for recruiter review."))

    @app.post("/dashboard/{app_id}/onboarding/retry-email/{outbox_id}")
    def dashboard_retry_onboarding_email(app_id: str, outbox_id: str, background_tasks: BackgroundTasks):
        from urllib.parse import quote_plus
        from app.agents.onboarding_workflow import _dispatch_best_effort, retry_onboarding_email
        with ctx.db.session() as s:
            ok = retry_onboarding_email(s, app_id, outbox_id, actor="recruiter")
        if ok:
            background_tasks.add_task(_dispatch_best_effort, ctx, outbox_id)
            return _action_done(app_id, "Email re-queued for delivery.")
        return RedirectResponse(url=f"/dashboard/{app_id}?err={quote_plus('This email cannot be retried.')}",
                                status_code=303)

    @app.get("/candidate/policy/respond", response_class=HTMLResponse)
    def candidate_policy_respond(background_tasks: BackgroundTasks, token: str = ""):
        from app.agents.onboarding_workflow import _dispatch_best_effort, candidate_documents_url
        from app.agents.policy_acceptance import (
            ACCEPT, apply_policy_decision, verify_policy_decision_token,
        )
        parsed = verify_policy_decision_token(ctx, token)
        if not parsed:
            return HTMLResponse(
                _candidate_status_page(
                    ok=False,
                    title="Invalid or Expired Link",
                    message="This policy response link is invalid or has expired. Please reply directly to the email or contact HR.",
                ),
                status_code=403,
            )
        app_id, decision = parsed
        with ctx.db.session() as s:
            app_obj = s.get(Application, app_id)
            if not app_obj:
                return HTMLResponse(_candidate_status_page(ok=False, title="Not Found", message="Application not found."), status_code=404)
            res = apply_policy_decision(
                s, ctx, app_obj, decision,
                actor=app_obj.reply_to_addr or "candidate",
                source="WEB_BUTTON",
            )
            upload_url = candidate_documents_url(ctx, app_obj)
        oids = res.get("outbox_ids") or []
        if oids:
            background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
        elif decision != ACCEPT:
            background_tasks.add_task(_dispatch_best_effort, ctx, "policy-decline")
        if decision == ACCEPT:
            return HTMLResponse(_candidate_status_page(
                ok=True,
                title="Policy Accepted",
                message=(
                    "Thank you! Your policy acceptance has been recorded and the Document Verification email "
                    "has been sent to your inbox. You can upload your documents directly using the button below."
                ),
                cta_url=upload_url,
                cta_label="Open Document Upload Portal",
            ))
        return HTMLResponse(_candidate_status_page(
            ok=True,
            title="Response Recorded",
            message="Thank you for letting us know. Your recruitment process has been closed and our HR team has been notified.",
        ))

    @app.get("/candidate/offer/respond", response_class=HTMLResponse)
    def candidate_offer_respond(background_tasks: BackgroundTasks, token: str = ""):
        from app.agents.offer_letter import (
            OFFER_ACCEPT,
            apply_offer_decision,
            verify_offer_decision_token,
        )
        from app.agents.onboarding_workflow import _dispatch_best_effort

        parsed = verify_offer_decision_token(ctx, token)
        if not parsed:
            return HTMLResponse(
                _candidate_status_page(
                    ok=False,
                    title="Invalid or Expired Offer Link",
                    message="This offer response link is invalid or has expired. Please contact our HR team for assistance.",
                ),
                status_code=403,
            )
        app_id, offer_id, decision = parsed
        try:
            with ctx.db.session() as s:
                app_obj = s.get(Application, app_id)
                if not app_obj:
                    return HTMLResponse(
                        _candidate_status_page(ok=False, title="Not Found", message="Application not found."),
                        status_code=404,
                    )
                res = apply_offer_decision(
                    s,
                    ctx,
                    app_obj,
                    offer_id,
                    decision,
                    actor=app_obj.reply_to_addr or "candidate",
                )
        except ValueError as e:
            return HTMLResponse(
                _candidate_status_page(ok=False, title="Offer Link Unavailable", message=str(e)),
                status_code=400,
            )

        oids = res.get("outbox_ids") or []
        if oids:
            background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])

        if decision == OFFER_ACCEPT:
            return HTMLResponse(_candidate_status_page(
                ok=True,
                title="Offer Accepted - Welcome Aboard!",
                message=(
                    "Thank you for accepting our offer! Your status has been updated to Onboarded and your "
                    "official onboarding confirmation email has been sent to your registered inbox."
                ),
            ))
        return HTMLResponse(_candidate_status_page(
            ok=True,
            title="Offer Declined",
            message="Your decision to decline the offer has been recorded, our recruiter has been notified, and your onboarding workflow has been closed.",
        ))

    @app.get("/candidate/documents/{app_id}", response_class=HTMLResponse)
    def candidate_documents_portal(request: Request, app_id: str, token: str = "", err: str = "", ok: str = ""):
        from app.agents.onboarding_workflow import onboarding_view, verify_candidate_portal_token
        if not verify_candidate_portal_token(ctx, token, app_id):
            return HTMLResponse("<h1>403 Forbidden</h1><p>Invalid or expired document upload link.</p>", status_code=403)
        with ctx.db.session() as s:
            a = s.get(Application, app_id)
            if not a:
                raise HTTPException(status_code=404, detail="Application not found")
            cand = s.get(Candidate, a.candidate_id) if a.candidate_id else None
            job = s.get(JobOpening, a.job_id) if a.job_id else None
            onb = onboarding_view(s, ctx, a)
            return templates.TemplateResponse(
                request,
                "candidate_documents.html",
                {
                    "company_name": ctx.settings.company_name,
                    "app_id": a.id,
                    "token": token,
                    "candidate_name": (cand.full_name if cand and cand.full_name else a.reply_to_addr) or "Candidate",
                    "job_title": job.title if job else (a.job_id or "Open Role"),
                    "doc_deadline": onb["doc_deadline"],
                    "documents": onb["documents"],
                    "documents_verified": onb["documents_verified"],
                    "portal_url": onb["portal_url"],
                    "error_msg": err,
                    "success_msg": ok,
                },
            )

    @app.post("/candidate/documents/{app_id}/upload", response_class=HTMLResponse)
    async def candidate_documents_upload(
        request: Request, app_id: str, background_tasks: BackgroundTasks, token: str = "", doc_key: str = Form(...), file: UploadFile = File(...)
    ):
        from urllib.parse import quote
        from app.agents.onboarding_workflow import _dispatch_best_effort, upload_candidate_document, verify_candidate_portal_token
        if not verify_candidate_portal_token(ctx, token, app_id):
            return HTMLResponse("<h1>403 Forbidden</h1><p>Invalid or expired document upload link.</p>", status_code=403)
        raw = await file.read()
        try:
            with ctx.db.session() as s:
                res = upload_candidate_document(s, ctx, app_id, doc_key, file.filename or f"{doc_key}.pdf", raw)
            oids = res.get("outbox_ids") or []
            if oids:
                background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
            msg = "All required documents uploaded and submitted for verification." if res.get("auto_submitted") else "Document uploaded successfully."
            return RedirectResponse(
                url=f"/candidate/documents/{app_id}?token={quote(token)}&ok={quote(msg)}",
                status_code=303,
            )
        except ValueError as e:
            return RedirectResponse(
                url=f"/candidate/documents/{app_id}?token={quote(token)}&err={quote(str(e))}",
                status_code=303,
            )

    @app.post("/candidate/documents/{app_id}/submit", response_class=HTMLResponse)
    def candidate_documents_submit(app_id: str, background_tasks: BackgroundTasks, token: str = ""):
        from urllib.parse import quote
        from app.agents.onboarding_workflow import _dispatch_best_effort, submit_candidate_documents, verify_candidate_portal_token
        if not verify_candidate_portal_token(ctx, token, app_id):
            return HTMLResponse("<h1>403 Forbidden</h1><p>Invalid or expired document upload link.</p>", status_code=403)
        try:
            with ctx.db.session() as s:
                res = submit_candidate_documents(s, ctx, app_id)
            oids = res.get("outbox_ids") or []
            if oids:
                background_tasks.add_task(_dispatch_best_effort, ctx, oids[0])
            return RedirectResponse(
                url=f"/candidate/documents/{app_id}?token={quote(token)}&ok={quote('Documents submitted for recruiter verification.')}",
                status_code=303,
            )
        except ValueError as e:
            return RedirectResponse(
                url=f"/candidate/documents/{app_id}?token={quote(token)}&err={quote(str(e))}",
                status_code=303,
            )
        except Exception as e:
            log.exception("Document submit failed for %s: %s", app_id, e)
            return RedirectResponse(
                url=f"/candidate/documents/{app_id}?token={quote(token)}&err={quote('Unable to submit documents right now. Please try again.')}",
                status_code=303,
            )

    @app.get("/candidate/status/{app_id}", response_class=HTMLResponse)
    def candidate_status_portal(request: Request, app_id: str, token: str = ""):
        from app.agents.onboarding_workflow import (
            STATUS_NEXT_STEPS, onboarding_view, verify_candidate_portal_token,
        )
        if not verify_candidate_portal_token(ctx, token, app_id):
            return HTMLResponse("<h1>403 Forbidden</h1><p>Invalid or expired candidate status link.</p>", status_code=403)
        with ctx.db.session() as s:
            a = s.get(Application, app_id)
            if not a:
                raise HTTPException(status_code=404, detail="Application not found")
            cand = s.get(Candidate, a.candidate_id) if a.candidate_id else None
            job = s.get(JobOpening, a.job_id) if a.job_id else None
            onb = onboarding_view(s, ctx, a)
            cur = onb["status"] or unified_status(a.state)
            stage_defs = [
                ("Interview", {"Selected", "Documents Pending", "Documents Submitted", "Onboarding Details", "Onboarded", "Joining Instructions Sent", "Joining Confirmed", "Joined"}),
                ("Selected", {"Documents Pending", "Documents Submitted", "Onboarding Details", "Onboarded", "Joining Instructions Sent", "Joining Confirmed", "Joined"}),
                ("Documents Pending", {"Documents Submitted", "Onboarding Details", "Onboarded", "Joining Instructions Sent", "Joining Confirmed", "Joined"}),
                ("Documents & Verification", {"Onboarding Details", "Onboarded", "Joining Instructions Sent", "Joining Confirmed", "Joined"}),
                ("Onboarded", {"Joining Instructions Sent", "Joining Confirmed", "Joined"}),
                ("Joined", set()),
            ]
            stages = []
            for label, after_set in stage_defs:
                if label == cur or (label == "Documents & Verification" and cur == "Documents Submitted") or (label == "Onboarded" and cur in ("Joining Instructions Sent", "Joining Confirmed")):
                    st_cls = "active"
                elif cur in after_set:
                    st_cls = "done"
                else:
                    st_cls = ""
                stages.append({"label": label, "state": st_cls})
            public_status = "Under Review" if cur == "Manual Review" else cur
            safe_history = []
            for item in (onb.get("history") or []):
                note = str(item.get("note") or "")
                st_name = "Under Review" if item.get("status") == "Manual Review" else item.get("status")
                if note.startswith("AI Auto-Pilot:"):
                    note = "Interview completed and currently under recruiter review."
                safe_history.append({**item, "status": st_name, "note": note})
            return templates.TemplateResponse(
                request,
                "candidate_status.html",
                {
                    "company_name": ctx.settings.company_name,
                    "app_id": a.id,
                    "candidate_name": (cand.full_name if cand and cand.full_name else a.reply_to_addr) or "Candidate",
                    "job_title": job.title if job else (a.job_id or "Open Role"),
                    "current_status": public_status,
                    "next_steps": STATUS_NEXT_STEPS.get(cur, onb.get("next_steps", "")),
                    "upload_url": onb.get("upload_url", ""),
                    "stages": stages,
                    "history": safe_history,
                },
            )

    return app


def _serve_document(ctx: AppContext, doc_id: str, *, inline: bool) -> Response:
    with ctx.db.session() as s:
        doc = s.get(CandidateDocument, doc_id)
        if not doc or not doc.storage_path:
            raise HTTPException(status_code=404, detail="Resume document not found")
        data = ctx.storage.get(doc.storage_path)
        filename = doc.original_filename or f"{doc.id}.{doc.detected_type}"
        dtype = doc.detected_type
        app_id = doc.application_id
    emit_activity("RESUME", f"Resume {'Viewed' if inline else 'Downloaded'}: {filename}", "SUCCESS",
                  level="INFO", app_id=app_id)
    mime = {
        "pdf": "application/pdf",
        "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "doc": "application/msword",
    }.get(dtype, "application/octet-stream")
    disp = "inline" if inline else "attachment"
    return Response(
        content=data,
        media_type=mime,
        headers={"Content-Disposition": f'{disp}; filename="{filename}"'},
    )


def _expired_scheduling_page(*, candidate_name: str = "", job_title: str = "",
                             request_ref: str = "", expires_text: str = "") -> str:
    import html
    details = []
    if candidate_name:
        details.append(f"<div><strong>Candidate:</strong> {html.escape(candidate_name)}</div>")
    if job_title:
        details.append(f"<div><strong>Position:</strong> {html.escape(job_title)}</div>")
    if request_ref:
        details.append(f"<div><strong>Scheduling Request ID:</strong> {html.escape(request_ref)}</div>")
    if expires_text:
        details.append(f"<div><strong>Expired At:</strong> {html.escape(expires_text)}</div>")
    detail_html = (
        f'<div style="background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:14px 16px;'
        f'margin-bottom:20px;font-size:0.92rem;line-height:1.65;">{"".join(details)}</div>'
        if details else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>VTAB Square Recruitment</title><link rel="icon" type="image/svg+xml" href="/favicon.svg" /><link rel="shortcut icon" href="/favicon.ico" /></head>
<body style="margin:0;padding:40px 16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f4f7fb;color:#182230;">
  <div style="max-width:580px;margin:0 auto;background:#fff;border:1px solid #dce3ec;border-radius:12px;padding:28px;box-shadow:0 4px 16px rgba(15,23,42,0.05);">
    <div style="font-size:12px;letter-spacing:1px;text-transform:uppercase;color:#2563eb;font-weight:700;margin-bottom:8px;">VTAB Square Recruitment</div>
    <div style="padding:16px 18px;border-radius:8px;background:#fef2f2;border:1px solid #fecaca;color:#991b1b;margin-bottom:18px;">
      <h2 style="margin:0 0 8px;font-size:1.25rem;">Interview Scheduling Link Expired</h2>
      <p style="margin:0;font-size:0.95rem;line-height:1.5;">Your interview scheduling link has expired because the response was not received within 24 hours. Please contact the recruitment team to request a new interview scheduling link.</p>
    </div>
    {detail_html}
    <p style="margin:0;font-size:0.85rem;color:#64748b;">If you still need to schedule your interview, please reply to the original recruitment email.</p>
  </div>
</body>
</html>"""


def _candidate_status_page(*, ok: bool, title: str, message: str, cta_url: str = "", cta_label: str = "") -> str:
    import html
    color = "#065f46" if ok else "#991b1b"
    bg = "#ecfdf5" if ok else "#fef2f2"
    border = "#a7f3d0" if ok else "#fecaca"
    cta_html = ""
    if cta_url and cta_label:
        cta_html = (
            f'<div style="margin-top:14px;"><a href="{html.escape(cta_url)}" '
            'style="display:inline-block;padding:10px 18px;border-radius:8px;background:#0b2e6b;color:#fff;'
            f'text-decoration:none;font-weight:600;font-size:0.92rem;">{html.escape(cta_label)}</a></div>'
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>VTAB Square Recruitment</title><link rel="icon" type="image/svg+xml" href="/favicon.svg" /><link rel="shortcut icon" href="/favicon.ico" /></head>
<body style="margin:0;padding:40px 16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f4f7fb;color:#182230;">
  <div style="max-width:540px;margin:0 auto;background:#fff;border:1px solid #dce3ec;border-radius:12px;padding:28px;box-shadow:0 4px 16px rgba(15,23,42,0.05);box-sizing:border-box;">
    <div style="font-size:12px;letter-spacing:1px;text-transform:uppercase;color:#2563eb;font-weight:700;margin-bottom:8px;">VTAB Square Recruitment</div>
    <div style="padding:16px 18px;border-radius:8px;background:{bg};border:1px solid {border};color:{color};margin-bottom:16px;overflow-wrap:anywhere;word-break:break-word;">
      <h2 style="margin:0 0 8px;font-size:1.2rem;">{html.escape(title)}</h2>
      <p style="margin:0;font-size:0.95rem;line-height:1.5;overflow-wrap:anywhere;word-break:break-word;">{html.escape(message)}</p>
      {cta_html}
    </div>
    <p style="margin:0;font-size:0.85rem;color:#64748b;">You may safely close this window. Our recruitment team will reach out to you via email.</p>
  </div>
</body>
</html>"""


def _approval_html_page(*, ok: bool, title: str, message: str, app_id: str = "") -> str:
    import html
    color = "#065f46" if ok else "#991b1b"
    bg = "#ecfdf5" if ok else "#fef2f2"
    border = "#a7f3d0" if ok else "#fecaca"
    dash_link = f"/dashboard/{html.escape(app_id)}" if app_id else "/dashboard"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>VTAB Square Recruitment</title>
  <link rel="icon" type="image/svg+xml" href="/favicon.svg" />
  <link rel="shortcut icon" href="/favicon.ico" />
</head>
<body style="margin:0;padding:40px 16px;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;background:#f4f7fb;color:#182230;">
  <div style="max-width:560px;margin:0 auto;background:#fff;border:1px solid #dce3ec;border-radius:12px;padding:28px;box-shadow:0 4px 16px rgba(15,23,42,0.05);">
    <div style="padding:14px 18px;border-radius:8px;background:{bg};border:1px solid {border};color:{color};margin-bottom:20px;">
      <h2 style="margin:0 0 6px;font-size:1.25rem;">{html.escape(title)}</h2>
      <p style="margin:0;font-size:0.96rem;">{html.escape(message)}</p>
    </div>
    <a href="{dash_link}" style="display:inline-block;background:#1d4ed8;color:#fff;text-decoration:none;padding:10px 18px;border-radius:8px;font-weight:600;font-size:0.95rem;">
      View in Recruitment Dashboard
    </a>
  </div>
</body>
</html>"""


_EVENT_LABELS = {
    "APPLICATION_RECEIVED": ("Candidate Email Received", "INFO"),
    "DOCUMENTS_EXTRACTED": ("Resume Uploaded & Processed", "SUCCESS"),
    "DOCUMENTS_INVALID": ("Resume Validation Failed", "WARNING"),
    "SCREENING_REPORT_CREATED": ("AI Resume Screening Completed", "SUCCESS"),
    "KNOWLEDGE_BASE_ADDED": ("Knowledge Base Added", "SUCCESS"),
    "KNOWLEDGE_BASE_UPDATED": ("Knowledge Base Updated", "INFO"),
    "KNOWLEDGE_BASE_DELETED": ("Knowledge Base Deleted", "WARNING"),
    "SHORTLIST_APPROVED": ("Candidate Approved", "SUCCESS"),
    "REJECTION_APPROVED": ("Candidate Rejected", "WARNING"),
    "CANDIDATE_RECORD_DELETED": ("Candidate Record Deleted", "WARNING"),
    "INTERVIEW_SCHEDULED": ("Interview Scheduled", "INFO"),
    "INTERVIEW_FEEDBACK_SUBMITTED": ("Interview Feedback Submitted", "INFO"),
    "CANDIDATE_ONBOARDING_EMAIL_SENT": ("Candidate Onboarding Email Sent", "SUCCESS"),
    "RECRUITER_SCREENING_OVERRIDE": ("Recruiter Screening Override", "INFO"),
}


def _format_activity_row(ev: WorkflowEvent, cand_map: dict[str, str]) -> dict[str, Any]:
    label, status = _EVENT_LABELS.get(ev.event_type, (ev.event_type.replace("_", " ").title(), "INFO"))
    p = ev.payload or {}
    cand_name = p.get("candidate_name") or (cand_map.get(ev.candidate_id) if ev.candidate_id else None)
    if ev.application_id and cand_name:
        related = f"{cand_name} ({ev.application_id})"
    elif ev.application_id:
        related = ev.application_id
    elif p.get("job_id"):
        related = f"{p.get('title', '')} ({p.get('job_id')})".strip()
    else:
        related = "-"

    desc_parts = [label]
    if p.get("reason"):
        desc_parts.append(str(p["reason"]))
    elif p.get("title"):
        desc_parts.append(f"Role: {p['title']}")
    elif p.get("suggested_outcome"):
        desc_parts.append(f"Outcome: {p['suggested_outcome']}")
    elif ev.to_state:
        desc_parts.append(f"State -> {ev.to_state}")

    return {
        "id": ev.id,
        "occurred_at": ev.occurred_at,
        "event_type": ev.event_type,
        "action_label": label,
        "description": " — ".join(desc_parts),
        "related_candidate": related,
        "actor": ev.actor or "system",
        "status": status,
    }
