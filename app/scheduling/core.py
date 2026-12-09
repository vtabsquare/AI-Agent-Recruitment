"""Scheduling Agent - core tools (spec section 22) and state handling.

Business rules enforced here (deterministic, never by the model):
* Admin approval is mandatory before ANY slot is offered to a candidate.
* Every reschedule creates a NEW scheduling request and asks the admin AGAIN.
* A candidate can only book an exact, unexpired, admin-approved slot from the current offer.
* The calendar is re-checked immediately before booking; event + Meet link are verified.
* Every attempt/offer/approval is kept (never overwritten); every change is a scheduling_events row.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.agents.communication import enqueue_email, operator_alert, safe_name
from app.context import AppContext
from app.db.models import (
    AdminAvailabilityRequest, AdminAvailabilitySlot, Application, Candidate, CandidateSlotOffer, InterviewRound,
    Interview, JobOpening, SchedulingAttempt, SchedulingEvent, SchedulingReminder, SchedulingRequest, new_id, utcnow,
)
from app.domain.states import (
    ADMIN_WAIT_STATES, SCHED_ACTIVE, SCHED_TERMINAL, AppState, SchedState, is_allowed, sched_allowed,
)
from app.logging_setup import emit_activity, get_logger
from app.scheduling.parsing import ParsedSlot, sign_offer_token, sign_sched_token, token_hash
from app.scheduling.timeutil import fmt_range, parse_working_hours, resolve_tz, utc_to_local, weekday_key
from app.services.events_bus import publish_status
from app.services.workflow import ConcurrentModification, record_event, transition

log = get_logger("scheduling")
Q = SchedState


class SchedulingError(Exception):
    pass


# ============================================================================== events & transitions
def sched_event(s: Session, app_id: str, event_type: str, *, req: SchedulingRequest | None = None,
                from_status: str | None = None, to_status: str | None = None, actor: str = "agent",
                payload: dict | None = None, round_id: str | None = None) -> None:
    s.add(SchedulingEvent(application_id=app_id, interview_round_id=round_id or (req.interview_round_id if req else None),
                          scheduling_request_id=req.id if req else None, event_type=event_type,
                          from_status=from_status, to_status=to_status, actor=actor, payload=payload or {}))
    s.flush()


def sched_transition(s: Session, req: SchedulingRequest, target: SchedState, *, reason: str, actor: str = "agent",
                     payload: dict | None = None) -> None:
    current = SchedState(req.status)
    if current == target:
        return
    if not sched_allowed(current, target):
        raise SchedulingError(f"{req.id}: {current.value} -> {target.value} is not an allowed scheduling transition")
    res = s.execute(update(SchedulingRequest)
                    .where(SchedulingRequest.id == req.id, SchedulingRequest.version == req.version,
                           SchedulingRequest.status == current.value)
                    .values(status=target.value, version=req.version + 1, updated_at=utcnow(),
                            closed_at=utcnow() if target in SCHED_TERMINAL else None))
    if res.rowcount != 1:
        raise ConcurrentModification(f"scheduling request {req.id} modified concurrently")
    s.refresh(req)
    sched_event(s, req.application_id, "STATUS_CHANGED", req=req, from_status=current.value, to_status=target.value,
                actor=actor, payload={"reason": reason, **(payload or {})})
    log.info("Scheduling %s: %s -> %s (%s)", req.id, current.value, target.value, reason)
    if target in SCHED_TERMINAL:
        att = s.scalar(select(SchedulingAttempt).where(SchedulingAttempt.scheduling_request_id == req.id))
        if att and att.ended_at is None:
            att.ended_at, att.outcome = utcnow(), target.value


def walk(s: Session, req: SchedulingRequest, *targets: SchedState, reason: str, actor: str = "agent") -> None:
    for t in targets:
        sched_transition(s, req, t, reason=reason, actor=actor)


def app_to(s: Session, app: Application, target: AppState, reason: str, actor: str = "agent",
           event_type: str | None = None) -> None:
    if app.state == target.value:
        return
    if is_allowed(AppState(app.state), target):
        transition(s, app, target, reason=reason, actor=actor, event_type=event_type, source="SCHEDULING")
    else:
        log.warning("Application %s: %s -> %s not allowed (%s)", app.id, app.state, target.value, reason)


def live(stage: str, message: str, *, app: Application, cand: str, level: str = "INFO", status: str | None = None):
    emit_activity("SCHEDULING", f"{stage}: {message}" if message else stage,
                  "SUCCESS" if level in ("SUCCESS", "INFO") else level, level=level, app_id=app.id, candidate=cand)
    from app.services.events_bus import unified_status
    publish_status(stage=stage, message=message, level=level, application_id=app.id, candidate_name=cand,
                   status=status or unified_status(app.state))


# ============================================================================== context helpers
def candidate_name(s: Session, app: Application) -> str:
    c = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    return safe_name(c.full_name if c else None)


def round_tz(r: InterviewRound):
    return resolve_tz(r.timezone)


def _round_configs(ctx: AppContext, job: JobOpening) -> list[dict]:
    """Interview rounds from config/jobs.json (`interview_rounds`), or one default round."""
    st = ctx.settings
    cfg_rounds: list[dict] = []
    try:
        data = json.loads(st.jobs_config_file.read_text(encoding="utf-8"))
        for j in data.get("jobs", []):
            if j.get("job_id") == job.id:
                cfg_rounds = j.get("interview_rounds") or []
    except (OSError, ValueError):
        cfg_rounds = []
    admins = st.scheduling_admins
    default_admins = [r for r in (job.authorized_reviewers or []) if r in admins] or admins[:1]
    if not cfg_rounds:
        cfg_rounds = [{"key": "interview", "name": "Interview", "order": 1}]
    out = []
    for i, r in enumerate(sorted(cfg_rounds, key=lambda x: x.get("order", 0))):
        interviewers = [e.strip().lower() for e in (r.get("interviewers") or default_admins) if "@" in str(e)]
        coordinator = next((e for e in [r.get("coordinator", "").lower()] + interviewers if e in admins), None)
        out.append({
            "key": str(r.get("key") or f"round{i + 1}"), "name": r.get("name") or f"Interview round {i + 1}",
            "order": int(r.get("order") or i + 1), "type": (r.get("type") or st.interview_type).upper(),
            "duration": int(r.get("duration_minutes") or st.interview_duration_minutes),
            "buffer": int(r.get("buffer_minutes") or st.interview_buffer_minutes),
            "timezone": r.get("timezone") or st.scheduling_timezone,
            "interviewers": interviewers, "coordinator": coordinator,
            "alternates": [e.lower() for e in (r.get("alternate_admins") or []) if e.lower() in admins],
        })
    return out


def get_interview_round(s: Session, interview_round_id: str) -> InterviewRound | None:
    return s.get(InterviewRound, interview_round_id)


def ensure_round(ctx: AppContext, s: Session, app: Application, job: JobOpening, cfg: dict) -> InterviewRound:
    r = s.scalar(select(InterviewRound).where(InterviewRound.application_id == app.id,
                                              InterviewRound.round_key == cfg["key"]))
    if r:
        return r
    r = InterviewRound(id=new_id("RND"), application_id=app.id, job_id=job.id, round_key=cfg["key"], name=cfg["name"],
                       round_order=cfg["order"], interview_type=cfg["type"], duration_minutes=cfg["duration"],
                       buffer_minutes=cfg["buffer"], timezone=cfg["timezone"], interviewers=cfg["interviewers"],
                       coordinator=cfg["coordinator"] or "", alternate_admins=cfg["alternates"])
    s.add(r)
    s.flush()
    sched_event(s, app.id, "INTERVIEW_ROUND_CREATED", round_id=r.id,
                payload={"round": cfg["key"], "interviewers": cfg["interviewers"], "coordinator": cfg["coordinator"]})
    return r


def active_request(s: Session, app_id: str, round_id: str | None = None) -> SchedulingRequest | None:
    q = select(SchedulingRequest).where(SchedulingRequest.application_id == app_id,
                                        SchedulingRequest.status.in_([x.value for x in SCHED_ACTIVE]))
    if round_id:
        q = q.where(SchedulingRequest.interview_round_id == round_id)
    return s.scalar(q.order_by(SchedulingRequest.created_at.desc()))


def active_offer(s: Session, req: SchedulingRequest) -> CandidateSlotOffer | None:
    return s.scalar(select(CandidateSlotOffer).where(CandidateSlotOffer.scheduling_request_id == req.id,
                                                     CandidateSlotOffer.status == "ACTIVE")
                    .order_by(CandidateSlotOffer.created_at.desc()))


def scheduled_interview(s: Session, round_id: str) -> Interview | None:
    return s.scalar(select(Interview).where(Interview.interview_round_id == round_id, Interview.status == "SCHEDULED")
                    .order_by(Interview.created_at.desc()))


def get_application_scheduling_context(s: Session, application_id: str) -> dict:
    app = s.get(Application, application_id)
    if not app:
        return {}
    rounds = s.scalars(select(InterviewRound).where(InterviewRound.application_id == app.id)
                       .order_by(InterviewRound.round_order)).all()
    reqs = s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app.id)
                     .order_by(SchedulingRequest.created_at)).all()
    interviews = s.scalars(select(Interview).where(Interview.application_id == app.id)
                           .order_by(Interview.created_at)).all()
    offers = s.scalars(select(CandidateSlotOffer).where(CandidateSlotOffer.application_id == app.id)
                       .order_by(CandidateSlotOffer.created_at)).all()
    events = s.scalars(select(SchedulingEvent).where(SchedulingEvent.application_id == app.id)
                       .order_by(SchedulingEvent.id)).all()
    slots = s.scalars(select(AdminAvailabilitySlot).where(AdminAvailabilitySlot.application_id == app.id)
                      .order_by(AdminAvailabilitySlot.start_utc)).all()
    return {"app": app, "rounds": rounds, "requests": reqs, "interviews": interviews, "offers": offers,
            "events": events, "slots": slots}


# ============================================================================== reminders
def schedule_scheduling_reminder(s: Session, *, app_id: str, req_id: str | None, target_id: str,
                                 recipient_type: str, recipient: str, sequence: int, due_at: datetime,
                                 is_final: bool = False, interview_id: str | None = None) -> None:
    key = f"{target_id}:{recipient_type}:{recipient}:{sequence}"
    if s.scalar(select(SchedulingReminder.id).where(SchedulingReminder.idempotency_key == key)):
        return
    s.add(SchedulingReminder(application_id=app_id, scheduling_request_id=req_id, interview_id=interview_id,
                             target_id=target_id, recipient_type=recipient_type, recipient=recipient,
                             sequence=sequence, is_final=is_final, due_at=due_at, idempotency_key=key))


def cancel_reminders(s: Session, *, req_id: str | None = None, target_id: str | None = None,
                     interview_id: str | None = None, app_id: str | None = None) -> None:
    q = update(SchedulingReminder).where(SchedulingReminder.status == "PENDING")
    if req_id:
        q = q.where(SchedulingReminder.scheduling_request_id == req_id)
    if target_id:
        q = q.where(SchedulingReminder.target_id == target_id)
    if interview_id:
        q = q.where(SchedulingReminder.interview_id == interview_id)
    if app_id:
        q = q.where(SchedulingReminder.application_id == app_id)
    s.execute(q.values(status="CANCELLED"))


# ============================================================================== admin availability
def _window_text(req: SchedulingRequest, tz) -> str:
    if not (req.window_start and req.window_end):
        return "next available working days"
    a, b = utc_to_local(req.window_start, tz), utc_to_local(req.window_end, tz)
    return f"{a:%a %d %b %Y} to {b:%a %d %b %Y}"


def request_admin_availability(ctx: AppContext, s: Session, req: SchedulingRequest, *, heading: str,
                               admin: str | None = None, extra: str = "") -> AdminAvailabilityRequest:
    """Email the (authorized) admin asking for exact availability; issue a fresh single-use token."""
    st = ctx.settings
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    job = s.get(JobOpening, app.job_id)
    admin = (admin or req.assigned_admin).lower()
    if admin not in st.scheduling_admins:
        raise SchedulingError(f"{admin} is not an authorized scheduling admin")
    req.assigned_admin = admin
    for old in s.scalars(select(AdminAvailabilityRequest).where(
            AdminAvailabilityRequest.scheduling_request_id == req.id,
            AdminAvailabilityRequest.status.in_(["PENDING", "CLARIFICATION_REQUESTED"]))):
        old.status = "SUPERSEDED"
        cancel_reminders(s, target_id=old.id)
    aar_id = new_id("AAR")
    expires = utcnow() + timedelta(hours=max(st.approval_expiry_hours, 24))
    token = sign_sched_token(st.approval_secret, aar_id, expires)
    aar = AdminAvailabilityRequest(id=aar_id, scheduling_request_id=req.id, application_id=app.id, admin_email=admin,
                                   token_hash=token_hash(token), expires_at=expires)
    s.add(aar)
    s.flush()
    tz = round_tz(rnd)
    pref = req.candidate_preference or {}
    pref_block = ""
    if pref:
        pref_block = (f"=== Candidate's preference (reschedule request) ===\n"
                      f"Candidate wrote: \"{pref.get('raw', '')[:400]}\"\n"
                      f"Understood as  : {pref.get('summary', '')}\n"
                      f"Please propose slots matching this preference if you can, or alternatives you approve.\n\n")
    if extra:
        pref_block = extra.strip() + "\n\n" + pref_block
    cand = candidate_name(s, app)
    admin_sched_url = f"{st.app_base_url.rstrip('/')}/scheduling/admin?token={token}"
    enqueue_email(s, ctx, template_key="sched_admin_availability", to_addr=admin, category="SCHEDULING_ADMIN",
                  idempotency_key=f"aar:{aar_id}", application=app, scheduling_request_id=req.id, variables={
                      "heading": heading, "candidate_name": cand, "candidate_email": app.reply_to_addr or "",
                      "job_title": job.title, "round_name": rnd.name,
                      "round_order": rnd.round_order, "interview_type": rnd.interview_type,
                      "duration": rnd.duration_minutes, "buffer": rnd.buffer_minutes,
                      "interviewers": ", ".join(rnd.interviewers) or admin, "window": _window_text(req, tz),
                      "company_tz": rnd.timezone, "candidate_tz": req.candidate_timezone or "not specified",
                      "working_days": ", ".join(d.capitalize() for d in st.working_days),
                      "working_hours": st.working_hours, "min_notice": st.min_notice_hours,
                      "attempt": f"{req.attempt_number} ({req.kind.lower()})", "request_ref": req.id,
                      "application_ref": app.id, "preference_block": pref_block,
                      "admin_sched_url": admin_sched_url,
                      "expires_at": f"{expires:%Y-%m-%d %H:%M}", "token": token})
    # Admin reminders + final escalation
    now = utcnow()
    hours = st.admin_reminder_hours or []
    for i, h in enumerate(hours, start=1):
        schedule_scheduling_reminder(s, app_id=app.id, req_id=req.id, target_id=aar_id, recipient_type="ADMIN",
                                     recipient=admin, sequence=i, due_at=now + timedelta(hours=h))
    esc_due = now + timedelta(hours=(hours[-1] + 24) if hours else 24)
    schedule_scheduling_reminder(s, app_id=app.id, req_id=req.id, target_id=aar_id, recipient_type="ADMIN_ESCALATE",
                                 recipient=admin, sequence=len(hours) + 1, due_at=esc_due, is_final=True)
    # state path
    cur = SchedState(req.status)
    if cur == Q.SCHEDULING_REQUEST_CREATED:
        walk(s, req, Q.ADMIN_AVAILABILITY_REQUESTED, Q.AWAITING_ADMIN_AVAILABILITY, reason=heading)
    elif cur == Q.RESCHEDULE_PREFERENCE_CAPTURED:
        walk(s, req, Q.RESCHEDULE_ADMIN_AVAILABILITY_REQUESTED, Q.AWAITING_ADMIN_AVAILABILITY, reason=heading)
    elif cur in (Q.SCHEDULING_ON_HOLD, Q.NO_RESPONSE_ESCALATED):
        walk(s, req, Q.ADMIN_AVAILABILITY_REQUESTED, Q.AWAITING_ADMIN_AVAILABILITY, reason=heading)
    else:
        sched_transition(s, req, Q.AWAITING_ADMIN_AVAILABILITY, reason=heading)
    sched_event(s, app.id, "ADMIN_AVAILABILITY_REQUESTED", req=req, payload={"admin": admin, "aar": aar_id,
                                                                            "heading": heading})
    live("Admin Availability Requested", f"{heading} -> {admin} (attempt {req.attempt_number})", app=app, cand=cand)
    return aar


def create_scheduling_request(ctx: AppContext, s: Session, app: Application, rnd: InterviewRound, *, kind: str,
                              reason: str, parent: SchedulingRequest | None = None,
                              preference: dict | None = None, candidate_tz: str | None = None,
                              admin: str | None = None) -> SchedulingRequest:
    st = ctx.settings
    if active_request(s, app.id, rnd.id):
        raise SchedulingError(f"an active scheduling request already exists for round {rnd.round_key}")
    attempt = (s.scalar(select(func.max(SchedulingRequest.attempt_number))
                        .where(SchedulingRequest.interview_round_id == rnd.id)) or 0) + 1
    now = utcnow()
    req = SchedulingRequest(id=new_id("SRQ"), application_id=app.id, interview_round_id=rnd.id,
                            parent_request_id=parent.id if parent else None, attempt_number=attempt, kind=kind,
                            status=Q.SCHEDULING_REQUIRED.value, assigned_admin=(admin or rnd.coordinator),
                            candidate_preference=preference or {},
                            candidate_timezone=candidate_tz or (parent.candidate_timezone if parent else None),
                            window_start=now + timedelta(hours=st.min_notice_hours),
                            window_end=now + timedelta(days=st.scheduling_window_days), reason=reason)
    s.add(req)
    s.flush()
    s.add(SchedulingAttempt(scheduling_request_id=req.id, parent_request_id=req.parent_request_id,
                            application_id=app.id, interview_round_id=rnd.id, attempt_number=attempt, reason=reason))
    sched_event(s, app.id, "SCHEDULING_REQUEST_CREATED", req=req, to_status=req.status,
                payload={"kind": kind, "attempt": attempt, "parent": req.parent_request_id, "reason": reason})
    sched_transition(s, req, Q.SCHEDULING_REQUEST_CREATED, reason=reason)
    if preference:
        sched_transition(s, req, Q.RESCHEDULE_PREFERENCE_CAPTURED, reason="candidate preference captured",
                         payload={"preference": preference.get("summary")})
    rnd.status = "SCHEDULING"
    app_to(s, app, AppState.SCHEDULING_IN_PROGRESS, reason=f"scheduling {rnd.name} ({kind.lower()} attempt {attempt})")
    return req


# ============================================================================== slot validation / approval
def validate_admin_slots(ctx: AppContext, s: Session, req: SchedulingRequest, parsed: list[ParsedSlot],
                         *, duration: int) -> list[tuple[ParsedSlot, str | None]]:
    """Return [(slot, None-if-valid-else-reason)]. Checks notice, horizon, duration, working time,
    holidays, overlaps within the reply, and interviewer calendars (if visible)."""
    st = ctx.settings
    rnd = s.get(InterviewRound, req.interview_round_id)
    tz = round_tz(rnd)
    now = utcnow()
    wh_start, wh_end = parse_working_hours(st.working_hours)
    results: list[tuple[ParsedSlot, str | None]] = []
    for p in parsed:
        if p.error:
            results.append((p, p.error))
            continue
        local_s, local_e = utc_to_local(p.start_utc, tz), utc_to_local(p.end_utc, tz)
        length = int((p.end_utc - p.start_utc).total_seconds() // 60)
        reason = None
        if p.start_utc < now + timedelta(hours=st.min_notice_hours):
            reason = f"starts too soon (minimum notice {st.min_notice_hours} hours)"
        elif p.start_utc > now + timedelta(days=st.max_slot_days_ahead):
            reason = f"more than {st.max_slot_days_ahead} days ahead"
        elif length != duration:
            reason = f"length {length} min differs from the {duration}-minute interview (add DURATION: {length} to change)"
        elif local_s.date().isoformat() in st.holidays:
            reason = f"{local_s.date().isoformat()} is a company holiday"
        elif st.enforce_working_hours and weekday_key(local_s.date()) not in st.working_days:
            reason = f"{local_s:%A} is not a working day"
        elif st.enforce_working_hours and (local_s.time() < wh_start or local_e.time() > wh_end or
                                           local_e.date() != local_s.date()):
            reason = f"outside working hours {st.working_hours} ({rnd.timezone})"
        results.append((p, reason))
    # overlaps within the same reply (incl. buffer) -> conflicting availability
    buf = timedelta(minutes=rnd.buffer_minutes)
    valid = [(i, p) for i, (p, r) in enumerate(results) if r is None]
    for a_i, a in valid:
        for b_i, b in valid:
            if a_i < b_i and a.start_utc < b.end_utc + buf and b.start_utc < a.end_utc + buf:
                results[a_i] = (a, "overlaps another slot in your reply (conflicting availability)")
                results[b_i] = (b, "overlaps another slot in your reply (conflicting availability)")
    # interviewer calendars
    still = [(i, p) for i, (p, r) in enumerate(results) if r is None]
    if still and ctx.calendar is not None:
        try:
            busy = ctx.calendar.busy(rnd.interviewers or [req.assigned_admin],
                                     min(p.start_utc for _, p in still) - buf, max(p.end_utc for _, p in still) + buf)
        except Exception as e:  # calendar unavailable: slots are re-checked before booking anyway
            log.warning("Could not check interviewer calendars now (%s); re-checked before booking", e)
            busy = None
        if busy:
            for i, p in still:
                for email, blocks in busy.items():
                    if any(bs < p.end_utc + buf and be > p.start_utc - buf for bs, be in blocks):
                        results[i] = (p, f"{email} is busy at that time (calendar)")
                        break
    return results


def approve_admin_slots(s: Session, req: SchedulingRequest, aar: AdminAvailabilityRequest,
                        validated: list[tuple[ParsedSlot, str | None]], approver: str,
                        approve_now: bool = True) -> list[AdminAvailabilitySlot]:
    out = []
    for p, reason in validated:
        row = AdminAvailabilitySlot(id=new_id("SLT"), scheduling_request_id=req.id, admin_request_id=aar.id,
                                    application_id=req.application_id,
                                    start_utc=p.start_utc or utcnow(), end_utc=p.end_utc or (utcnow() + timedelta(minutes=1)),
                                    timezone=p.tz or "UTC", source_text=p.source,
                                    status="INVALID" if reason else ("APPROVED" if approve_now else "PROPOSED"),
                                    invalid_reason=reason)
        if not reason and approve_now:
            row.approved_by, row.approved_at = approver, utcnow()
        s.add(row)
        out.append(row)
    s.flush()
    return out


# ============================================================================== candidate offers
def offer_lines(s: Session, slot_ids: list[str], tz, company_tz) -> str:
    lines = []
    for n, sid in enumerate(slot_ids, start=1):
        sl = s.get(AdminAvailabilitySlot, sid)
        line = f"  Option {n}: {fmt_range(sl.start_utc, sl.end_utc, tz)}"
        if company_tz and getattr(company_tz, "key", None) != getattr(tz, "key", None):
            line += f"   [= {fmt_range(sl.start_utc, sl.end_utc, company_tz).split(', ', 2)[-1]}]"
        lines.append(line)
    return "\n".join(lines)


def send_candidate_slot_options(ctx: AppContext, s: Session, req: SchedulingRequest, slot_ids: list[str], *,
                                intro: str, revised: bool) -> CandidateSlotOffer:
    """Offer ONLY admin-approved, still-valid slots. Persists the exact slot ids and the expiry."""
    st = ctx.settings
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    job = s.get(JobOpening, app.job_id)
    slots = [s.get(AdminAvailabilitySlot, i) for i in slot_ids]
    for sl in slots:
        if sl is None or sl.scheduling_request_id != req.id or sl.status not in ("APPROVED", "OFFERED") \
                or not sl.approved_by:
            raise SchedulingError("refusing to offer a slot that is not admin-approved for this request")
    slots.sort(key=lambda x: x.start_utc)
    for old in s.scalars(select(CandidateSlotOffer).where(CandidateSlotOffer.scheduling_request_id == req.id,
                                                          CandidateSlotOffer.status == "ACTIVE")):
        old.status = "SUPERSEDED"
        cancel_reminders(s, target_id=old.id)
    now = utcnow()
    expires = now + timedelta(hours=24)
    disp_tz = resolve_tz(req.candidate_timezone) or round_tz(rnd)
    offer = CandidateSlotOffer(id=new_id("OFR"), scheduling_request_id=req.id, application_id=app.id,
                               options=[{"n": i + 1, "slot_id": sl.id} for i, sl in enumerate(slots)],
                               display_timezone=getattr(disp_tz, "key", rnd.timezone), expires_at=expires)
    s.add(offer)
    s.flush()
    for sl in slots:
        sl.status = "OFFERED"
    cand = candidate_name(s, app)
    exp_local = utc_to_local(expires, disp_tz)
    offer_token = sign_offer_token(st.approval_secret, offer.id, expires)
    candidate_sched_url = f"{st.app_base_url.rstrip('/')}/scheduling/candidate?token={offer_token}"
    options_list = [
        {
            "n": i + 1,
            "slot_id": sl.id,
            "label": fmt_range(sl.start_utc, sl.end_utc, disp_tz),
        }
        for i, sl in enumerate(slots)
    ]
    enqueue_email(s, ctx, template_key="sched_candidate_offer", to_addr=app.reply_to_addr,
                  category="CANDIDATE_SCHEDULING", application=app, idempotency_key=f"offer:{offer.id}",
                  scheduling_request_id=req.id, on_sent_action=f"MARK_OFFER_SENT:{offer.id}", variables={
                      "candidate_name": cand, "intro": intro, "job_title": job.title, "round_name": rnd.name,
                      "interview_type": rnd.interview_type.lower(), "duration": rnd.duration_minutes,
                      "display_tz": getattr(disp_tz, "key", rnd.timezone),
                      "options": offer_lines(s, [sl.id for sl in slots], disp_tz, round_tz(rnd)),
                      "options_list": options_list,
                      "candidate_sched_url": candidate_sched_url,
                      "expires_at": f"{exp_local:%a %d %b %Y %H:%M} {exp_local.tzname()}", "offer_ref": offer.id})
    for i, h in enumerate(st.candidate_reminder_hours or [], start=1):
        due = now + timedelta(hours=h)
        if due <= expires:
            schedule_scheduling_reminder(s, app_id=app.id, req_id=req.id, target_id=offer.id,
                                         recipient_type="CANDIDATE", recipient=app.reply_to_addr, sequence=i,
                                         due_at=due)
    sent_state = Q.REVISED_SLOTS_SENT if revised else Q.CANDIDATE_SLOTS_SENT
    if SchedState(req.status) != Q.ADMIN_SLOTS_APPROVED:
        sched_transition(s, req, Q.ADMIN_SLOTS_APPROVED, reason="admin-approved slots ready")
    walk(s, req, sent_state, Q.AWAITING_CANDIDATE_RESPONSE, reason=f"{len(slots)} approved slot(s) offered")
    sched_event(s, app.id, "CANDIDATE_SLOTS_OFFERED", req=req,
                payload={"offer": offer.id, "slots": [sl.id for sl in slots], "expires_at": str(expires)})
    live("Interview Slots Sent" if not revised else "Revised Slots Sent",
         f"{len(slots)} admin-approved option(s) sent to candidate", app=app, cand=cand, level="SUCCESS")
    return offer


def candidate_message(ctx: AppContext, s: Session, app: Application, message: str, key: str, *,
                      req: SchedulingRequest | None = None, offer: CandidateSlotOffer | None = None) -> None:
    rnd = s.get(InterviewRound, req.interview_round_id) if req else None
    block = ""
    if offer is not None and offer.status == "ACTIVE" and rnd is not None:
        tz = resolve_tz(offer.display_timezone) or round_tz(rnd)
        block = ("Current interview time options (" + offer.display_timezone + "):\n" +
                 offer_lines(s, [o["slot_id"] for o in offer.options], tz, round_tz(rnd)) +
                 f"\n\nReply with the option number to accept. Offer reference: {offer.id}\n\n")
    job = s.get(JobOpening, app.job_id)
    enqueue_email(s, ctx, template_key="sched_candidate_message", to_addr=app.reply_to_addr,
                  category="CANDIDATE_SCHEDULING", application=app, idempotency_key=key,
                  scheduling_request_id=req.id if req else None,
                  variables={"candidate_name": candidate_name(s, app), "message": message, "options_block": block,
                             "job_title": job.title if job else "the role"})


def admin_notice(ctx: AppContext, s: Session, app: Application, title: str, body: str, key: str,
                 recipients: list[str] | None = None) -> None:
    """Notify the recruitment owner (coordinator/hiring manager/operator) - only authorized addresses."""
    st = ctx.settings
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    targets = recipients or []
    if not targets:
        rnd = s.scalar(select(InterviewRound).where(InterviewRound.application_id == app.id)
                       .order_by(InterviewRound.round_order))
        if rnd and rnd.coordinator:
            targets.append(rnd.coordinator)
        if st.hiring_manager_email and st.hiring_manager_email in st.scheduling_admins:
            targets.append(st.hiring_manager_email)
    targets = [t for t in dict.fromkeys(targets) if t in st.scheduling_admins]
    if not targets:
        operator_alert(s, ctx, title, f"{app.id}: {body}", key=f"schednotice:{key}")
        return
    for t in targets:
        enqueue_email(s, ctx, template_key="sched_admin_notice", to_addr=t, category="SCHEDULING_ADMIN",
                      application=app, idempotency_key=f"notice:{key}:{t}", variables={
                          "title": title, "body": body, "candidate_name": candidate_name(s, app),
                          "application_ref": app.id, "job_title": job.title if job else "-"})


def admin_result(ctx: AppContext, s: Session, app: Application, req: SchedulingRequest, to: str, result: str,
                 detail: str, key: str) -> None:
    if to not in ctx.settings.scheduling_admins:
        return
    job = s.get(JobOpening, app.job_id)
    enqueue_email(s, ctx, template_key="sched_admin_result", to_addr=to, category="SCHEDULING_ADMIN",
                  application=app, idempotency_key=key, scheduling_request_id=req.id,
                  variables={"candidate_name": candidate_name(s, app), "job_title": job.title,
                             "application_ref": app.id, "request_ref": req.id, "result": result, "detail": detail})


# ============================================================================== closing / escalation
def close_scheduling_request(ctx: AppContext, s: Session, req: SchedulingRequest, *, target: SchedState,
                             reason: str, actor: str = "agent") -> None:
    cur = SchedState(req.status)
    if cur != target and not sched_allowed(cur, target):
        log.info("Request %s already %s; not moved to %s", req.id, cur.value, target.value)
        return
    for off in s.scalars(select(CandidateSlotOffer).where(CandidateSlotOffer.scheduling_request_id == req.id,
                                                          CandidateSlotOffer.status == "ACTIVE")):
        off.status = "WITHDRAWN" if target == Q.CANDIDATE_WITHDRAWN else "SUPERSEDED"
    s.execute(update(AdminAvailabilitySlot).where(AdminAvailabilitySlot.scheduling_request_id == req.id,
                                                  AdminAvailabilitySlot.status.in_(["APPROVED", "OFFERED", "PROPOSED"]))
              .values(status="RELEASED"))
    s.execute(update(AdminAvailabilityRequest).where(AdminAvailabilityRequest.scheduling_request_id == req.id,
                                                     AdminAvailabilityRequest.status == "PENDING")
              .values(status="SUPERSEDED"))
    cancel_reminders(s, req_id=req.id)
    from app.scheduling.default_slots import release_reservations
    release_reservations(s, req_id=req.id, reason=f"request closed: {reason}", statuses=("HELD",),
                         unbooked_confirmed=True)
    req.close_reason = reason
    if SchedState(req.status) != target:
        sched_transition(s, req, target, reason=reason, actor=actor)


def escalate_scheduling_request(ctx: AppContext, s: Session, req: SchedulingRequest, reason: str, *,
                                title: str = "Scheduling escalated") -> None:
    """Pause the request and hand it to an authorized human. Never rejects the candidate."""
    app = s.get(Application, req.application_id)
    cur = SchedState(req.status)
    if cur not in (Q.SCHEDULING_ON_HOLD,) and sched_allowed(cur, Q.NO_RESPONSE_ESCALATED) and "respon" in reason.lower():
        sched_transition(s, req, Q.NO_RESPONSE_ESCALATED, reason=reason)
    req.hold_reason = reason
    close_scheduling_request(ctx, s, req, target=Q.SCHEDULING_ON_HOLD, reason=reason)
    rnd = s.get(InterviewRound, req.interview_round_id)
    if rnd.status != "SCHEDULED":
        rnd.status = "ON_HOLD"
    if scheduled_interview(s, rnd.id) is None:
        app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason=reason)
    else:
        app_to(s, app, AppState.INTERVIEW_SCHEDULED, reason="existing booking kept; " + reason)
    admin_notice(ctx, s, app, title, f"{reason}\n\nTo restart scheduling reply: COMMAND: RESUME_SCHEDULING {app.id}",
                 key=f"esc:{req.id}:{req.version}")
    live("Scheduling Escalated", reason, app=app, cand=candidate_name(s, app), level="WARNING")
