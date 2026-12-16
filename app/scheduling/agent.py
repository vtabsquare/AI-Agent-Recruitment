"""Scheduling Agent - task handlers, inbound routing, booking, maintenance and admin commands."""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.agents.communication import ON_SENT_HOOKS, enqueue_email, operator_alert
from app.context import AppContext
from app.db.models import (
    AdminAvailabilityRequest, AdminAvailabilitySlot, AgentTask, Application, CalendarEvent, CandidateSlotOffer,
    EmailMessage, EmailOutbox, Interview, InterviewAttendee, InterviewRound, JobOpening, MeetingLink,
    SchedulingReminder, SchedulingRequest, new_id, utcnow,
)
from app.domain.states import (
    ADMIN_WAIT_STATES, BOOKING_STATES, CANDIDATE_WAIT_STATES, SCHED_TERMINAL, SCHEDULING_APP_STATES, AppState,
    SchedState,
)
from app.integrations.calendar import CalendarAuthError, CalendarError, CalendarTimeout, CalendarUnavailable
from app.logging_setup import get_logger, log_context
from app.scheduling import core
from app.scheduling.core import (
    SchedulingError, active_offer, active_request, admin_notice, admin_result, app_to, approve_admin_slots,
    candidate_message, candidate_name, cancel_reminders, close_scheduling_request, create_scheduling_request,
    ensure_round, escalate_scheduling_request, live, offer_lines, request_admin_availability, round_tz,
    sched_event, sched_transition, schedule_scheduling_reminder, scheduled_interview, send_candidate_slot_options,
    validate_admin_slots, walk,
)
from app.scheduling.parsing import (
    OFFER_REF_RE, SCHED_TOKEN_RE, CandidateKind, LLMSchedulingReply, OfferOption, ParsedSlot, classify_candidate_reply,
    extract_preference, extract_sched_tokens, parse_admin_reply, token_hash, verify_sched_token,
)
from app.scheduling.timeutil import fmt_range, resolve_tz, utc_to_local, weekday_key
from app.services.approvals import sender_authenticated, split_reply
from app.services.workflow import enqueue_task, record_event

log = get_logger("scheduling")
Q = SchedState
SCHED_COMMANDS = {"RESUME_SCHEDULING", "CLOSE_SCHEDULING", "CANCEL_INTERVIEW", "NEXT_ROUND", "SET_PANEL"}


class CalendarRetry(Exception):
    """Raised to let the task queue retry a booking step later (calendar temporarily unavailable)."""


# ============================================================================== start
def handle_start_scheduling(ctx: AppContext, s: Session, task: AgentTask) -> None:
    app = s.get(Application, task.payload["application_id"])
    if app is None or not ctx.settings.scheduling_enabled:
        return
    with log_context(application_id=app.id):
        start_scheduling(ctx, s, app, round_key=task.payload.get("round_key"), reason=task.payload.get("reason", ""))


def start_scheduling(ctx: AppContext, s: Session, app: Application, *, round_key: str | None = None,
                     reason: str = "", kind: str = "INITIAL") -> SchedulingRequest | None:
    """Entry conditions (spec 8): shortlisted, job active, interviewer assigned, round configured,
    candidate contact verified, no active request for the round."""
    from app.agents.communication import is_application_post_interview
    if is_application_post_interview(app):
        log.info("Scheduling not started: application %s is already past interview stage", app.id)
        return None
    allowed_app = {AppState.SHORTLISTED_AWAITING_SCHEDULING, AppState.SCHEDULING_ON_HOLD, AppState.INTERVIEW_SCHEDULED,
                   AppState.SCHEDULING_IN_PROGRESS}
    if AppState(app.state) not in allowed_app:
        log.info("Scheduling not started: application is %s", app.state)
        return None
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    cand = candidate_name(s, app)
    if job is None or job.status != "ACTIVE":
        app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="job is not active - scheduling needs recruitment owner")
        admin_notice(ctx, s, app, "Scheduling on hold: job not active",
                     f"Job {app.job_id} is {job.status if job else 'missing'}; scheduling was not started.",
                     key=f"jobinactive:{app.id}")
        return None
    if not app.reply_to_addr:
        app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="candidate contact not verified")
        return None
    cfgs = core._round_configs(ctx, job)
    if round_key:
        cfgs = [c for c in cfgs if c["key"] == round_key]
    else:  # first round that is not scheduled/closed yet
        done = {r.round_key for r in s.scalars(select(InterviewRound).where(
            InterviewRound.application_id == app.id, InterviewRound.status.in_(["SCHEDULED", "CLOSED"])))}
        cfgs = [c for c in cfgs if c["key"] not in done][:1]
    if not cfgs:
        log.info("No further interview round configured for %s", app.id)
        return None
    cfg = cfgs[0]
    if not cfg["coordinator"]:
        app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="no authorized interviewer/admin assigned")
        operator_alert(s, ctx, "Scheduling blocked: no interviewer assigned",
                       f"{app.id} ({job.title}): round '{cfg['name']}' has no interviewer listed in "
                       "SCHEDULING_ADMIN_ALLOWLIST / APPROVER_ALLOWLIST.", key=f"noadmin:{app.id}:{cfg['key']}")
        return None
    rnd = ensure_round(ctx, s, app, job, cfg)
    if core.active_request(s, app.id, rnd.id):
        log.info("Active scheduling request already exists for %s/%s - not duplicated", app.id, rnd.round_key)
        return None
    req = create_scheduling_request(ctx, s, app, rnd, kind=kind, reason=reason or f"{rnd.name} scheduling started")
    request_admin_availability(ctx, s, req, heading="Interview availability needed")
    live("Interview Scheduling Initiated", f"{rnd.name} for {job.title}", app=app, cand=cand)
    return req


# ============================================================================== inbound routing
def _doc_attached(atts) -> bool:
    return any(a.original_filename.lower().endswith((".pdf", ".doc", ".docx")) for a in atts)


def route_inbound(ctx: AppContext, s: Session, em: EmailMessage, atts) -> bool:
    """Return True when the email belongs to the Scheduling Agent (and has been handled)."""
    st = ctx.settings
    if not st.scheduling_enabled:
        return False
    body = em.body_text or ""
    new_text, _ = split_reply(body)
    if "SCHED-TOKEN:" in body:
        handle_admin_reply(ctx, s, em)
        return True
    if em.from_addr in st.scheduling_admins:
        cmds = re.findall(r"(?im)^\s*COMMAND\s*:\s*([A-Z_]+)\b(.*)$", new_text)
        if cmds and any(c[0].upper() in SCHED_COMMANDS for c in cmds):
            self_admin_reply = (em.from_addr == st.mailbox and em.from_addr in st.scheduling_admins and not em.auth_results)
            if st.require_sender_auth and not self_admin_reply and not sender_authenticated(em.auth_results, em.from_addr):
                em.processing_status = "REJECTED_INSTRUCTION"
                operator_alert(s, ctx, "Unauthenticated scheduling command",
                               f"Command from {em.from_addr} failed DKIM/SPF/DMARC and was ignored.",
                               key=f"unauthcmd:{em.id}")
                return True
            for i, (cmd, rest) in enumerate(cmds):
                handle_admin_command(ctx, s, em, cmd.upper(), rest.split(), index=i)
            em.processing_status = "PROCESSED"
            return True
        return False
    # ---- candidate side
    apps = s.scalars(select(Application).where(Application.reply_to_addr == em.from_addr,
                                               Application.state.in_([x.value for x in SCHEDULING_APP_STATES]))).all()
    if not apps:
        return False
    ref = OFFER_REF_RE.search(body)
    target = None
    if ref:
        off = s.get(CandidateSlotOffer, ref.group(1))
        target = next((a for a in apps if off and a.id == off.application_id), None)
    if target is None:
        linked = s.scalar(select(EmailMessage.application_id).where(
            EmailMessage.thread_id == em.thread_id, EmailMessage.application_id.is_not(None), EmailMessage.id != em.id))
        target = next((a for a in apps if a.id == linked), None)
    if target is None:
        if _doc_attached(atts):
            return False  # probably a new application for another role -> Phase 1 intake
        if len(apps) == 1:
            target = apps[0]
        else:
            return False
    if AppState(target.state) == AppState.SHORTLISTED_AWAITING_SCHEDULING and not core.active_request(s, target.id):
        return False  # scheduling not started yet; Phase 1 reply handling applies
    from app.agents.communication import is_application_post_interview
    if is_application_post_interview(target):
        log.info("Scheduling inbound ignored for post-interview application %s", target.id)
        return False
    em.application_id = target.id
    em.candidate_id = target.candidate_id
    em.intent = "INTERVIEW_SCHEDULING_REPLY"
    with log_context(application_id=target.id):
        handle_candidate_reply(ctx, s, em, target)
    if em.processing_status == "NEW":
        em.processing_status = "PROCESSED"
    return True


# ============================================================================== admin replies
def _reject_admin(ctx, s, em, reason: str, app: Application | None = None, req=None, reply: bool = True) -> None:
    log.warning("Scheduling admin reply REJECTED: %s", reason)
    em.processing_status = "REJECTED_INSTRUCTION"
    record_event(s, "SCHEDULING_INSTRUCTION_REJECTED", application_id=app.id if app else None, actor=em.from_addr,
                 source_message_id=em.provider_message_id, payload={"reason": reason})
    if app is not None:
        sched_event(s, app.id, "ADMIN_REPLY_REJECTED", req=req, actor=em.from_addr, payload={"reason": reason})
    if reply and app is not None and req is not None:
        admin_result(ctx, s, app, req, em.from_addr, "NOT ACCEPTED", reason, key=f"sres:{em.id}")


def handle_admin_reply(ctx: AppContext, s: Session, em: EmailMessage) -> None:
    st = ctx.settings
    sender = em.from_addr
    tokens = extract_sched_tokens(em.body_text or "")
    if sender not in st.scheduling_admins:
        _reject_admin(ctx, s, em, "sender is not an authorized scheduling admin", reply=False)
        operator_alert(s, ctx, "Unauthorized scheduling approval attempt",
                       f"{sender} replied with a scheduling token but is not authorized. Nothing was changed.",
                       key=f"unauthsched:{em.id}")
        return
    self_admin_reply = (sender == st.mailbox and sender in st.scheduling_admins and not em.auth_results)
    if st.require_sender_auth and not self_admin_reply and not sender_authenticated(em.auth_results, sender):
        _reject_admin(ctx, s, em, "sender authentication (DKIM/SPF/DMARC) failed", reply=False)
        operator_alert(s, ctx, "Unauthenticated scheduling reply", f"Reply claiming to be {sender} failed checks.",
                       key=f"unauthsched2:{em.id}")
        return
    if len(tokens) != 1:
        _reject_admin(ctx, s, em, "exactly one SCHED-TOKEN is required (reply to one scheduling email)", reply=False)
        return
    aar_id = verify_sched_token(st.approval_secret, tokens[0])
    aar = s.get(AdminAvailabilityRequest, aar_id) if aar_id else None
    if aar is None or aar.token_hash != token_hash(tokens[0]):
        _reject_admin(ctx, s, em, "SCHED-TOKEN invalid or tampered", reply=False)
        return
    req = s.get(SchedulingRequest, aar.scheduling_request_id)
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    em.application_id = app.id
    with log_context(application_id=app.id):
        if sender != aar.admin_email:
            return _reject_admin(ctx, s, em, f"this request was sent to {aar.admin_email}; only that admin may answer",
                                 app, req)
        parsed = parse_admin_reply(em.body_text or "", rnd.duration_minutes)
        if aar.purpose == "CANDIDATE_SELECTION":
            return _admin_selection_reply(ctx, s, em, app, req, aar, parsed)
        if parsed.errors:
            return _reject_admin(ctx, s, em, "; ".join(parsed.errors), app, req)
        # Withdrawal / unavailability may arrive after the candidate offer (token already used for approval).
        if parsed.withdraw or parsed.unavailable is not None:
            if aar.status not in ("PENDING", "RESPONDED"):
                return _reject_admin(ctx, s, em, f"this request is {aar.status}", app, req)
            return _admin_withdraw(ctx, s, em, app, req, rnd, aar, parsed)
        if aar.status != "PENDING":
            return _reject_admin(ctx, s, em, f"this availability request is already {aar.status} (replayed or "
                                 "superseded email) - reply to the latest scheduling email", app, req)
        if utcnow() > aar.expires_at:
            aar.status = "EXPIRED"
            _reject_admin(ctx, s, em, "this availability request has expired - a new one has been sent", app, req)
            if SchedState(req.status) in ADMIN_WAIT_STATES:
                request_admin_availability(ctx, s, req, heading="Availability needed (previous request expired)")
            return
        if SchedState(req.status) not in ADMIN_WAIT_STATES:
            return _reject_admin(ctx, s, em, f"scheduling request is {req.status}; availability not expected now",
                                 app, req)
        job = s.get(JobOpening, app.job_id)
        if job.status != "ACTIVE":
            return _reject_admin(ctx, s, em, f"job {job.id} is {job.status}; scheduling is on hold", app, req)
        aar.response_message_id = em.provider_message_id
        aar.responded_at = utcnow()
        if parsed.reassign:
            return _admin_reassign(ctx, s, em, app, req, rnd, aar, parsed.reassign)
        if parsed.decline is not None:
            return _admin_decline(ctx, s, em, app, req, aar, parsed.decline)
        if parsed.duration and parsed.duration != rnd.duration_minutes:
            old = rnd.duration_minutes
            rnd.duration_minutes = parsed.duration
            sched_event(s, app.id, "INTERVIEW_DURATION_CHANGED", req=req, actor=sender,
                        payload={"from": old, "to": parsed.duration})
            if not parsed.slots:
                admin_result(ctx, s, app, req, sender, "DURATION UPDATED",
                             f"Interview length changed {old} -> {parsed.duration} minutes. Now reply with SLOT lines.",
                             key=f"sres:{em.id}")
                return
        if aar.purpose == "CONFIRM" and parsed.confirm and not parsed.slots:
            return _admin_confirm(ctx, s, em, app, req, aar)
        if parsed.slots:
            return _admin_slots(ctx, s, em, app, req, rnd, aar, parsed.slots, approve_now=True)
        return _admin_free_text(ctx, s, em, app, req, rnd, aar, parsed.free_text)


def _admin_selection_reply(ctx, s, em, app, req, aar, parsed) -> None:
    """Reply to the "candidate selected a slot" email: CONFIRM books it; anything else points to the link."""
    from app.scheduling.default_slots import SchedulingError as _SE, confirm_interview
    if aar.status != "PENDING":
        return _reject_admin(ctx, s, em, f"this confirmation request is already {aar.status}", app, req)
    if not parsed.confirm:
        return _reject_admin(ctx, s, em, "reply CONFIRM to book the candidate's preferred slot, or use the "
                             "Confirm / Decline buttons on the confirmation page", app, req)
    try:
        confirm_interview(ctx, s, req, actor=em.from_addr)
    except _SE as e:
        return _reject_admin(ctx, s, em, str(e), app, req)


def _admin_slots(ctx, s, em, app, req, rnd, aar, slots: list[ParsedSlot], *, approve_now: bool) -> None:
    sender = em.from_addr
    sched_transition(s, req, Q.ADMIN_AVAILABILITY_RECEIVED, reason=f"{len(slots)} slot line(s) from admin", actor=sender)
    validated = validate_admin_slots(ctx, s, req, slots, duration=rnd.duration_minutes)
    rows = approve_admin_slots(s, req, aar, validated, sender, approve_now=approve_now)
    ok = [r for r in rows if r.status in ("APPROVED", "PROPOSED")]
    bad = [r for r in rows if r.status == "INVALID"]
    tz = round_tz(rnd)
    lines = [f"ACCEPTED  {fmt_range(r.start_utc, r.end_utc, tz)}" for r in ok]
    lines += [f"REJECTED  '{r.source_text}' - {r.invalid_reason}" for r in bad]
    sched_event(s, app.id, "ADMIN_SLOTS_VALIDATED", req=req, actor=sender,
                payload={"valid": [r.id for r in ok], "invalid": [(r.source_text, r.invalid_reason) for r in bad]})
    if not ok:
        aar.status = "CLARIFICATION_REQUESTED"
        admin_result(ctx, s, app, req, sender, "NO VALID SLOTS", "\n".join(lines) +
                     "\n\nA new availability request has been sent - please reply to it with valid SLOT lines.",
                     key=f"sres:{em.id}")
        request_admin_availability(ctx, s, req, heading="Exact availability needed (previous slots were invalid)",
                                   extra="Problems with your previous reply:\n" + "\n".join("  " + x for x in lines))
        return
    aar.status = "RESPONDED"
    aar.response_summary = "; ".join(lines)[:2000]
    cancel_reminders(s, target_id=aar.id)
    if not approve_now:
        return
    sched_transition(s, req, Q.ADMIN_SLOTS_APPROVED, reason=f"{len(ok)} slot(s) approved by {sender}", actor=sender)
    sched_event(s, app.id, "ADMIN_SLOTS_APPROVED", req=req, actor=sender, payload={"slots": [r.id for r in ok]})
    admin_result(ctx, s, app, req, sender, f"{len(ok)} SLOT(S) APPROVED", "\n".join(lines) +
                 "\n\nOnly the accepted slots are being offered to the candidate.", key=f"sres:{em.id}")
    revised = req.kind != "INITIAL" or bool(s.scalar(select(CandidateSlotOffer.id).where(
        CandidateSlotOffer.scheduling_request_id == req.id)))
    intro = ("Following your request, our interview panel has approved the following revised times."
             if req.kind == "RESCHEDULE" else
             "Thank you for your interest. Please choose a time for your interview from the options below.")
    send_candidate_slot_options(ctx, s, req, [r.id for r in ok], intro=intro, revised=revised)


def _admin_confirm(ctx, s, em, app, req, aar) -> None:
    proposed = s.scalars(select(AdminAvailabilitySlot).where(AdminAvailabilitySlot.admin_request_id == aar.id,
                                                             AdminAvailabilitySlot.status == "PROPOSED")).all()
    if not proposed:
        return _reject_admin(ctx, s, em, "nothing to confirm", app, req)
    for sl in proposed:
        sl.status, sl.approved_by, sl.approved_at = "APPROVED", em.from_addr, utcnow()
    aar.status = "RESPONDED"
    cancel_reminders(s, target_id=aar.id)
    sched_transition(s, req, Q.ADMIN_SLOTS_APPROVED, reason=f"admin confirmed {len(proposed)} slot(s)", actor=em.from_addr)
    sched_event(s, app.id, "ADMIN_SLOTS_APPROVED", req=req, actor=em.from_addr, payload={"slots": [x.id for x in proposed]})
    admin_result(ctx, s, app, req, em.from_addr, "CONFIRMED", "The confirmed slots are being offered to the candidate.",
                 key=f"sres:{em.id}")
    send_candidate_slot_options(ctx, s, req, [x.id for x in proposed], revised=req.kind != "INITIAL",
                                intro="Please choose a time for your interview from the options below.")


def _admin_free_text(ctx, s, em, app, req, rnd, aar, text: str) -> None:
    """Vague/natural-language availability: Gemini may PROPOSE slots, but the admin must CONFIRM them."""
    if ctx.llm.active and text.strip():
        from pydantic import BaseModel

        class _Slot(BaseModel):
            date: str
            start: str
            end: str | None = None
            timezone: str | None = None

        class _Slots(BaseModel):
            slots: list[_Slot]

        proposal = ctx.llm.generate_structured("availability_v1", text, _Slots)
        if proposal and proposal.slots:
            from app.scheduling.parsing import parse_slot_text
            parsed = [parse_slot_text(f"{x.date} {x.start}{('-' + x.end) if x.end else ''} {x.timezone or ''}",
                                      rnd.duration_minutes) for x in proposal.slots]
            validated = validate_admin_slots(ctx, s, req, parsed, duration=rnd.duration_minutes)
            if any(r is None for _, r in validated):
                sched_transition(s, req, Q.ADMIN_AVAILABILITY_RECEIVED, reason="free-text availability", actor=em.from_addr)
                aar.status = "RESPONDED"
                cancel_reminders(s, target_id=aar.id)
                new_aar = request_admin_availability(ctx, s, req, heading="Please CONFIRM the availability we understood")
                new_aar.purpose = "CONFIRM"
                approve_admin_slots(s, req, new_aar, validated, em.from_addr, approve_now=False)
                target = Q.RESCHEDULE_ADMIN_APPROVAL_PENDING if req.kind == "RESCHEDULE" else Q.ADMIN_APPROVAL_PENDING
                sched_transition(s, req, target, reason="awaiting admin confirmation of parsed slots")
                tz = round_tz(rnd)
                summary = "\n".join(f"  SLOT: {fmt_range(p.start_utc, p.end_utc, tz)}" for p, r in validated if r is None)
                admin_result(ctx, s, app, req, em.from_addr, "PLEASE CONFIRM",
                             f"We understood:\n{summary}\n\nReply CONFIRM to the new scheduling email to approve.",
                             key=f"sres:{em.id}")
                return
    aar.status = "CLARIFICATION_REQUESTED"
    admin_result(ctx, s, app, req, em.from_addr, "EXACT TIMES NEEDED",
                 "We could not read exact interview slots from your reply. Please answer the new scheduling email "
                 "with lines like: SLOT: 2026-12-10 11:00-11:45 IST", key=f"sres:{em.id}")
    request_admin_availability(ctx, s, req, heading="Exact date, time and timezone needed")


def _admin_decline(ctx, s, em, app, req, aar, reason: str) -> None:
    aar.status = "DECLINED"
    cancel_reminders(s, target_id=aar.id)
    sched_transition(s, req, Q.ADMIN_SLOTS_DECLINED, reason=f"admin declined: {reason or 'no reason'}", actor=em.from_addr)
    declines = len(s.scalars(select(AdminAvailabilityRequest.id).where(
        AdminAvailabilityRequest.scheduling_request_id == req.id, AdminAvailabilityRequest.status == "DECLINED")).all())
    rnd = s.get(InterviewRound, req.interview_round_id)
    if declines >= 2:
        alt = _next_alternate(s, req, rnd)
        if alt:
            admin_result(ctx, s, app, req, em.from_addr, "ESCALATED", f"Request handed to alternate admin {alt}.",
                         key=f"sres:{em.id}")
            request_admin_availability(ctx, s, req, admin=alt, heading="Availability needed (escalated after decline)")
            return
        admin_result(ctx, s, app, req, em.from_addr, "ON HOLD", "Scheduling paused for the recruitment owner.",
                     key=f"sres:{em.id}")
        return escalate_scheduling_request(ctx, s, req, "Admin declined the requested dates twice and no alternate "
                                           "interviewer is configured", title="Scheduling on hold: admin declined")
    admin_result(ctx, s, app, req, em.from_addr, "ALTERNATIVES REQUESTED",
                 "Please reply to the new scheduling email with alternative SLOT lines, or REASSIGN: <email>.",
                 key=f"sres:{em.id}")
    request_admin_availability(ctx, s, req, heading="Alternative availability needed (previous dates declined)")


def _next_alternate(s, req, rnd) -> str | None:
    tried = {a.admin_email for a in s.scalars(select(AdminAvailabilityRequest).where(
        AdminAvailabilityRequest.scheduling_request_id == req.id))}
    return next((a for a in (rnd.alternate_admins or []) if a not in tried), None)


def _admin_reassign(ctx, s, em, app, req, rnd, aar, new_admin: str) -> None:
    if new_admin not in ctx.settings.scheduling_admins:
        return _reject_admin(ctx, s, em, f"{new_admin} is not an authorized scheduling admin", app, req)
    aar.status = "RESPONDED"
    cancel_reminders(s, target_id=aar.id)
    old = rnd.coordinator
    rnd.coordinator = new_admin
    if new_admin not in rnd.interviewers:
        rnd.interviewers = [i for i in rnd.interviewers if i != old] + [new_admin]
    sched_event(s, app.id, "INTERVIEWER_REASSIGNED", req=req, actor=em.from_addr, payload={"from": old, "to": new_admin})
    admin_result(ctx, s, app, req, em.from_addr, "REASSIGNED", f"Availability is now requested from {new_admin}.",
                 key=f"sres:{em.id}")
    request_admin_availability(ctx, s, req, admin=new_admin, heading=f"Interview reassigned to you by {em.from_addr}")


def _admin_withdraw(ctx, s, em, app, req, rnd, aar, parsed) -> None:
    """Admin withdraws approval / becomes unavailable (before or after the candidate offer)."""
    sender = em.from_addr
    q = select(AdminAvailabilitySlot).where(AdminAvailabilitySlot.scheduling_request_id == req.id,
                                            AdminAvailabilitySlot.status.in_(["APPROVED", "OFFERED", "PROPOSED"]))
    slots = s.scalars(q).all()
    if parsed.unavailable is None and parsed.withdraw != ["ALL"]:
        slots = [x for x in slots if x.id in parsed.withdraw]
    if parsed.unavailable is None and not slots:
        return _reject_admin(ctx, s, em, "no matching unbooked slots to withdraw (booked interviews need "
                             "COMMAND: CANCEL_INTERVIEW)", app, req)
    for x in slots:
        x.status = "WITHDRAWN"
        x.invalid_reason = f"withdrawn by {sender}"
    sched_event(s, app.id, "ADMIN_APPROVAL_WITHDRAWN", req=req, actor=sender,
                payload={"slots": [x.id for x in slots], "unavailable": parsed.unavailable})
    offer = active_offer(s, req)
    remaining = []
    if offer:
        remaining = [o["slot_id"] for o in offer.options
                     if s.get(AdminAvailabilitySlot, o["slot_id"]).status == "OFFERED"]
    if offer and remaining and parsed.unavailable is None:
        sched_transition(s, req, Q.ADMIN_SLOTS_APPROVED, reason="some offered slots withdrawn; re-offering the rest",
                         actor=sender)
        send_candidate_slot_options(ctx, s, req, remaining, revised=True,
                                    intro="Some of the previously offered times are no longer available. "
                                          "Please choose from the remaining options.")
        admin_result(ctx, s, app, req, sender, "SLOTS WITHDRAWN", "Candidate re-offered the remaining approved slots.",
                     key=f"sres:{em.id}")
        return
    if offer:
        offer.status = "SUPERSEDED"
        cancel_reminders(s, target_id=offer.id)
        candidate_message(ctx, s, app, "The interview times we offered are no longer available. We are arranging new "
                          "times with the interview panel and will email you shortly.", key=f"withdrawn:{offer.id}",
                          req=req)
    aar.status = "UNAVAILABLE" if parsed.unavailable is not None else "RESPONDED"
    cancel_reminders(s, target_id=aar.id)
    if parsed.unavailable is not None:
        if SchedState(req.status) in ADMIN_WAIT_STATES:
            sched_transition(s, req, Q.ADMIN_UNAVAILABLE, reason=f"admin unavailable: {parsed.unavailable}", actor=sender)
        alt = _next_alternate(s, req, rnd)
        if alt:
            admin_result(ctx, s, app, req, sender, "ESCALATED", f"Request handed to alternate admin {alt}.",
                         key=f"sres:{em.id}")
            request_admin_availability(ctx, s, req, admin=alt, heading=f"Availability needed ({sender} unavailable)")
            return
        admin_result(ctx, s, app, req, sender, "ON HOLD", "No alternate interviewer configured; recruitment owner "
                     "notified.", key=f"sres:{em.id}")
        return escalate_scheduling_request(ctx, s, req, f"Interviewer {sender} is unavailable and no alternate is "
                                           "configured", title="Scheduling on hold: interviewer unavailable")
    admin_result(ctx, s, app, req, sender, "SLOTS WITHDRAWN", "A new availability request has been sent to you.",
                 key=f"sres:{em.id}")
    request_admin_availability(ctx, s, req, heading="New availability needed (previous approval withdrawn)")


# ============================================================================== candidate replies
def _options(s: Session, offer: CandidateSlotOffer, tz) -> list[OfferOption]:
    out = []
    for o in offer.options:
        sl = s.get(AdminAvailabilitySlot, o["slot_id"])
        loc = utc_to_local(sl.start_utc, tz)
        out.append(OfferOption(n=o["n"], slot_id=sl.id, local_date=loc.date(), weekday=weekday_key(loc.date()),
                               local_start=f"{loc:%H:%M}"))
    return out


def parse_candidate_scheduling_response(ctx: AppContext, s: Session, em: EmailMessage,
                                        offer: CandidateSlotOffer | None, tz):
    opts = _options(s, offer, tz) if offer else []
    d = classify_candidate_reply(em.body_text or "", opts)
    if d.kind == CandidateKind.AMBIGUOUS_RESPONSE and ctx.llm.active:
        new_text, _ = split_reply(em.body_text or "")
        listing = "\n".join(f"Option {o.n}: {o.weekday} {o.local_date} {o.local_start}" for o in opts)
        prop = ctx.llm.generate_structured("scheduling_reply_v1", f"OFFERED OPTIONS:\n{listing}\n\nREPLY:\n{new_text}",
                                           LLMSchedulingReply)
        if prop and prop.confidence >= 0.85:
            if prop.kind == CandidateKind.ACCEPT_SLOT and prop.option_number in {o.n for o in opts}:
                d.kind, d.option, d.reason = CandidateKind.ACCEPT_SLOT, prop.option_number, "gemini (validated option)"
            elif prop.kind == CandidateKind.RESCHEDULE_REQUEST and prop.preferred_times_text:
                d.kind, d.preference = CandidateKind.RESCHEDULE_REQUEST, extract_preference(prop.preferred_times_text)
                d.subtype = "VAGUE" if d.preference.vague else None
                d.reason = "gemini (preference re-parsed deterministically)"
            elif prop.kind in (CandidateKind.ASK_QUESTION, CandidateKind.REJECT_ALL_SLOTS,
                               CandidateKind.WITHDRAW_APPLICATION):
                d.kind, d.reason = prop.kind, "gemini"
    return d


def handle_candidate_reply(ctx: AppContext, s: Session, em: EmailMessage, app: Application) -> None:
    req = active_request(s, app.id)
    rnd = s.get(InterviewRound, req.interview_round_id) if req else None
    offer = active_offer(s, req) if req else None
    tz = (resolve_tz(offer.display_timezone) if offer else None) or (round_tz(rnd) if rnd else
                                                                      resolve_tz(ctx.settings.scheduling_timezone))
    d = parse_candidate_scheduling_response(ctx, s, em, offer, tz)
    cand = candidate_name(s, app)
    sched_event(s, app.id, "CANDIDATE_REPLY_CLASSIFIED", req=req, actor=em.from_addr,
                payload={"kind": d.kind.value, "option": d.option, "subtype": d.subtype, "reason": d.reason,
                         "offer_ref": d.offer_ref, "preference": d.preference.to_dict() if d.preference else None})
    live("Candidate Reply", f"{d.kind.value}{' option ' + str(d.option) if d.option else ''}", app=app, cand=cand)
    key = f"creply:{em.id}"

    if d.kind == CandidateKind.WITHDRAW_APPLICATION:
        from app.agents.pipeline import handle_withdrawal
        handle_withdrawal(ctx, s, em, app, [])
        return

    # Stale reply to an older offer email (39) - never act on outdated options.
    if d.offer_ref and (offer is None or d.offer_ref != offer.id) and d.kind == CandidateKind.ACCEPT_SLOT:
        old = s.get(CandidateSlotOffer, d.offer_ref)
        if not (old and old.status == "ACCEPTED" and old.selected_slot_id):
            msg = ("Your reply refers to interview options that are no longer current."
                   + (" Please choose from the latest options below." if offer else
                      " We are arranging new times and will email you shortly."))
            candidate_message(ctx, s, app, msg, key=key, req=req, offer=offer)
            sched_event(s, app.id, "STALE_CANDIDATE_REPLY", req=req, payload={"offer_ref": d.offer_ref})
            return

    if req is None:  # no active request: booked, on hold or closed
        return _reply_without_active_request(ctx, s, em, app, d, key)

    status = SchedState(req.status)
    if status in BOOKING_STATES:
        if d.kind == CandidateKind.ACCEPT_SLOT:
            sched_event(s, app.id, "DUPLICATE_ACCEPTANCE_IGNORED", req=req, payload={"option": d.option})
            return  # quick repeated acceptance (23): booking already in progress
        candidate_message(ctx, s, app, "We are confirming your interview booking now and will email you the "
                          "details shortly. If you still need a change, reply after you receive the confirmation.",
                          key=key, req=req)
        return

    if status in ADMIN_WAIT_STATES:
        if d.preference and not d.preference.vague and d.kind in (CandidateKind.RESCHEDULE_REQUEST,
                                                                    CandidateKind.AMBIGUOUS_RESPONSE,
                                                                    CandidateKind.ACCEPT_SLOT):
            # (38) candidate changes preference while admin approval is pending -> update + re-ask admin
            req.candidate_preference = d.preference.to_dict()
            sched_event(s, app.id, "CANDIDATE_PREFERENCE_UPDATED", req=req, payload=req.candidate_preference)
            request_admin_availability(ctx, s, req, heading="Updated candidate preference - availability needed")
            candidate_message(ctx, s, app, f"Thank you - we have passed your updated preference "
                              f"({d.preference.summary()}) to the interview panel and will email you approved times.",
                              key=key, req=req)
            return
        if d.kind == CandidateKind.REJECT_ALL_SLOTS:
            return _candidate_rejects(ctx, s, em, app, req, None)
        _forward_question(ctx, s, em, app, req, d)
        candidate_message(ctx, s, app, "Thank you for your message. We are currently arranging interview times with "
                          "our panel and will email you the available options shortly.", key=key, req=req)
        return

    if offer is None:
        candidate_message(ctx, s, app, "Thank you. Our team will contact you about the interview shortly.",
                          key=key, req=req)
        return

    if utcnow() > offer.expires_at and d.kind in (CandidateKind.ACCEPT_SLOT, CandidateKind.RESCHEDULE_REQUEST):
        return _offer_expired(ctx, s, app, req, offer, key, accepted=d.kind == CandidateKind.ACCEPT_SLOT)

    if d.kind == CandidateKind.ACCEPT_SLOT:
        return _candidate_accepts(ctx, s, em, app, req, offer, d.option, key)
    if d.kind == CandidateKind.RESCHEDULE_REQUEST:
        if d.subtype == "VAGUE" or d.preference is None or d.preference.vague:
            candidate_message(ctx, s, app, "We are happy to look for another time. Please reply with the specific "
                              "date(s) or weekday(s), the time(s) that suit you and your timezone (for example: "
                              "\"Thursday 10 Dec after 2pm IST\").", key=key, req=req, offer=offer)
            return
        return capture_candidate_preference(ctx, s, em, app, req, offer, d.preference)
    if d.kind == CandidateKind.REJECT_ALL_SLOTS:
        return _candidate_rejects(ctx, s, em, app, req, offer)
    if d.kind == CandidateKind.REQUEST_CLARIFICATION and d.subtype == "TIMEZONE" and d.preference and d.preference.timezone:
        req.candidate_timezone = d.preference.timezone
        sched_event(s, app.id, "CANDIDATE_TIMEZONE_SET", req=req, payload={"tz": req.candidate_timezone})
        slot_ids = [o["slot_id"] for o in offer.options]
        sched_transition(s, req, Q.ADMIN_SLOTS_APPROVED, reason="re-sending same approved slots in candidate timezone")
        send_candidate_slot_options(ctx, s, req, slot_ids, revised=True,
                                    intro=f"Here are the same interview options shown in your timezone "
                                          f"({req.candidate_timezone}).")
        return
    if d.kind == CandidateKind.ASK_QUESTION:
        _forward_question(ctx, s, em, app, req, d)
        if d.subtype in ("ACCOMMODATION", "INTERVIEWER_CHANGE"):
            msg = ("Thank you for letting us know. We have passed your request to our recruitment team, who will "
                   "contact you. The interview options below remain available in the meantime.")
        else:
            rnd = s.get(InterviewRound, req.interview_round_id)
            msg = (f"Thank you for your question. This is a {rnd.duration_minutes}-minute {rnd.name} "
                   f"({rnd.interview_type.lower()}, held on Google Meet). We have forwarded your question to our "
                   "recruitment team. To book, reply with the option number.")
        candidate_message(ctx, s, app, msg, key=key, req=req, offer=offer)
        return
    if d.kind == CandidateKind.REQUEST_CLARIFICATION and d.subtype == "INVALID_OPTION":
        candidate_message(ctx, s, app, f"Option {d.option} is not one of the current interview options. Please reply "
                          "with one of the option numbers below.", key=key, req=req, offer=offer)
        return
    candidate_message(ctx, s, app, "Thank you for your reply. To make sure we book the right time, please reply with "
                      "just the option number you would like (for example \"2\"), or tell us the specific dates and "
                      "times that suit you.", key=key, req=req, offer=offer)


def _forward_question(ctx, s, em, app, req, d) -> None:
    new_text, _ = split_reply(em.body_text or "")
    title = {"ACCOMMODATION": "Candidate requested an accommodation",
             "INTERVIEWER_CHANGE": "Candidate requested a different interviewer"}.get(d.subtype or "",
                                                                                    "Candidate question about interview")
    admin_notice(ctx, s, app, title, f"The candidate wrote:\n\n{new_text.strip()[:1500]}\n\n(Request {req.id if req else '-'})",
                 key=f"q:{em.id}")


def _reply_without_active_request(ctx, s, em, app, d, key) -> None:
    rnd = s.scalar(select(InterviewRound).where(InterviewRound.application_id == app.id,
                                                InterviewRound.status == "SCHEDULED").order_by(InterviewRound.round_order.desc()))
    booked = scheduled_interview(s, rnd.id) if rnd else None
    if booked and d.kind == CandidateKind.RESCHEDULE_REQUEST:
        if d.preference is None or d.preference.vague:
            candidate_message(ctx, s, app, "We can look at moving your interview. Please reply with the specific "
                              "date(s), time(s) and timezone that would suit you.", key=key)
            return
        prev_req = s.get(SchedulingRequest, booked.scheduling_request_id)
        return create_reschedule_attempt(ctx, s, app, rnd, prev_req, d.preference, reason="candidate asked to "
                                         "reschedule a booked interview", key=key)
    if booked and d.kind == CandidateKind.ACCEPT_SLOT:
        return  # repeated "accept" after booking: already confirmed
    if booked:
        _forward_question(ctx, s, em, app, None, d)
        candidate_message(ctx, s, app, "Thank you for your message - we have passed it to our recruitment team. Your "
                          "interview remains booked as confirmed.", key=key)
        return
    # (76) stale reply after closure / on hold
    sched_event(s, app.id, "STALE_REPLY_AFTER_CLOSURE", payload={"kind": d.kind.value})
    _forward_question(ctx, s, em, app, None, d)
    candidate_message(ctx, s, app, "Thank you for your message. Our recruitment team will contact you about the next "
                      "steps.", key=key)


def _candidate_accepts(ctx, s, em, app, req, offer, n, key) -> None:
    opt = next((o for o in offer.options if o["n"] == n), None)
    if opt is None:
        candidate_message(ctx, s, app, f"Option {n} is not one of the current options.", key=key, req=req, offer=offer)
        return
    slot_id = opt["slot_id"]
    if ctx.settings.scheduling_recruiter_confirmation:
        from app.scheduling.default_slots import SlotUnavailable, candidate_accepts_slot
        try:
            outcome = candidate_accepts_slot(ctx, s, req, offer, s.get(AdminAvailabilitySlot, slot_id),
                                             actor=em.from_addr, via="email")
        except SlotUnavailable:
            candidate_message(ctx, s, app, "Sorry, that time is no longer available. Please choose another option.",
                              key=key, req=req, offer=offer)
            return
        offer = s.get(CandidateSlotOffer, offer.id)
        if offer is not None:
            offer.response_message_id = em.provider_message_id
        if outcome.auto_confirmed:
            return  # the final confirmation email (date/time + meeting link) has already been queued by _book()
        candidate_message(ctx, s, app, "Thank you for confirming your availability. Our recruiter will review your "
                          "preferred slot and you will receive the final interview confirmation shortly.",
                          key=key, req=s.get(SchedulingRequest, req.id))
        return
    claimed = s.execute(update(AdminAvailabilitySlot).where(AdminAvailabilitySlot.id == slot_id,
                                                            AdminAvailabilitySlot.status == "OFFERED",
                                                            AdminAvailabilitySlot.approved_by.is_not(None))
                        .values(status="BOOKING")).rowcount
    if claimed != 1:
        sched_event(s, app.id, "SLOT_CLAIM_FAILED", req=req, payload={"slot": slot_id})
        candidate_message(ctx, s, app, "Sorry, that time is no longer available. Please choose another option.",
                          key=key, req=req, offer=offer)
        return
    offer.status, offer.selected_slot_id = "ACCEPTED", slot_id
    offer.response_kind, offer.response_message_id, offer.responded_at = "ACCEPT_SLOT", em.provider_message_id, utcnow()
    for o in offer.options:
        if o["slot_id"] != slot_id:
            sl = s.get(AdminAvailabilitySlot, o["slot_id"])
            if sl.status == "OFFERED":
                sl.status = "RELEASED"
    cancel_reminders(s, req_id=req.id)
    sched_transition(s, req, Q.CANDIDATE_ACCEPTED, reason=f"candidate accepted option {n}", actor=em.from_addr,
                     payload={"slot": slot_id, "offer": offer.id})
    sched_event(s, app.id, "CANDIDATE_ACCEPTED", req=req, actor=em.from_addr, payload={"slot": slot_id})
    enqueue_task(s, "BOOK_INTERVIEW", {"request_id": req.id, "slot_id": slot_id},
                 idempotency_key=f"book:{req.id}:{slot_id}", application_id=app.id, max_attempts=8)


def _candidate_rejects(ctx, s, em, app, req, offer) -> None:
    new_text, _ = split_reply(em.body_text or "")
    rnd0 = s.get(InterviewRound, req.interview_round_id)
    if (ctx.settings.scheduling_recruiter_confirmation and offer is not None
            and SchedState(req.status) in CANDIDATE_WAIT_STATES and not scheduled_interview(s, rnd0.id)):
        # Review Update Part 1 / Section 1: "No" keeps the scheduling loop alive instead of parking it ON_HOLD -
        # release the offered/held slots, alert the recruiter and open a fresh request for another date.
        from app.scheduling.default_slots import candidate_not_available
        candidate_not_available(ctx, s, req, offer, actor=em.from_addr, reason=new_text.strip()[:800])
        candidate_message(ctx, s, app, "Thank you for letting us know. Our recruitment team has been notified and "
                          "will send you new interview slots shortly.", key=f"rejectack:{req.id}", req=req)
        return
    if offer:
        offer.status, offer.response_kind, offer.responded_at = "REJECTED", "REJECT_ALL_SLOTS", utcnow()
    close_scheduling_request(ctx, s, req, target=Q.CANDIDATE_REJECTED, reason="candidate rejected all slots",
                             actor=em.from_addr)
    rnd = s.get(InterviewRound, req.interview_round_id)
    if scheduled_interview(s, rnd.id):
        app_to(s, app, AppState.INTERVIEW_SCHEDULED, reason="candidate kept the existing booking")
    else:
        rnd.status = "ON_HOLD"
        app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="candidate declined the interview slots")
    admin_notice(ctx, s, app, "Candidate declined the interview slots",
                 f"The candidate declined all offered times. Reason given:\n\n{new_text.strip()[:800] or '(none)'}\n\n"
                 "The application has NOT been rejected. Decide next steps (e.g. COMMAND: RESUME_SCHEDULING "
                 f"{app.id}).", key=f"reject:{req.id}")
    candidate_message(ctx, s, app, "Thank you for letting us know. We have informed our recruitment team, who will "
                      "be in touch regarding next steps.", key=f"rejectack:{req.id}", req=req)


def _offer_expired(ctx, s, app, req, offer, key, accepted: bool) -> None:
    offer.status = "EXPIRED"
    for o in offer.options:
        sl = s.get(AdminAvailabilitySlot, o["slot_id"])
        if sl.status == "OFFERED":
            sl.status = "EXPIRED"
    cancel_reminders(s, target_id=offer.id)
    sched_event(s, app.id, "ACCEPTANCE_AFTER_EXPIRY" if accepted else "OFFER_EXPIRED", req=req,
                payload={"offer": offer.id})
    candidate_message(ctx, s, app, "Thank you for your reply. Unfortunately those interview times have expired. We are "
                      "confirming new times with the interview panel and will email you shortly.", key=key, req=req)
    request_admin_availability(ctx, s, req, heading="New availability needed (candidate replied after offer expired)")


def capture_candidate_preference(ctx, s, em, app, req, offer, pref) -> None:
    """Reschedule request: close this attempt and create a NEW attempt that asks the admin AGAIN."""
    if offer:
        offer.status, offer.response_kind, offer.responded_at = "RESCHEDULE_REQUESTED", "RESCHEDULE_REQUEST", utcnow()
        offer.response_message_id = em.provider_message_id
    rnd = s.get(InterviewRound, req.interview_round_id)
    close_scheduling_request(ctx, s, req, target=Q.CANDIDATE_RESCHEDULE_REQUESTED,
                             reason="candidate requested different times", actor=em.from_addr)
    create_reschedule_attempt(ctx, s, app, rnd, req, pref, reason="candidate requested different times",
                              key=f"creply:{em.id}")


def create_reschedule_attempt(ctx, s, app, rnd, parent, pref, *, reason: str, key: str) -> None:
    st = ctx.settings
    n_resched = len(s.scalars(select(SchedulingRequest.id).where(SchedulingRequest.interview_round_id == rnd.id,
                                                                SchedulingRequest.kind == "RESCHEDULE")).all())
    if n_resched >= st.max_reschedule_attempts:
        sched_event(s, app.id, "MAX_RESCHEDULE_ATTEMPTS_REACHED", req=parent, payload={"count": n_resched})
        holder = create_scheduling_request(ctx, s, app, rnd, kind="RESCHEDULE", parent=parent,
                                           preference=pref.to_dict(), reason="max reschedule attempts reached")
        escalate_scheduling_request(ctx, s, holder, f"Maximum reschedule attempts ({st.max_reschedule_attempts}) "
                                    f"reached. Latest candidate preference: {pref.summary()}",
                                    title="Scheduling paused: too many reschedules")
        candidate_message(ctx, s, app, "Thank you. We have passed your preferred times to our recruitment team, who "
                          "will contact you personally to arrange the interview.", key=key, req=holder)
        return
    new_req = create_scheduling_request(ctx, s, app, rnd, kind="RESCHEDULE", parent=parent, preference=pref.to_dict(),
                                        reason=reason, candidate_tz=pref.timezone)
    request_admin_availability(ctx, s, new_req, heading="Reschedule requested by candidate - availability needed")
    candidate_message(ctx, s, app, f"Thank you. We have asked our interview panel for availability matching your "
                      f"preference ({pref.summary()}). We will email you the approved options shortly.",
                      key=key, req=new_req)
    live("Reschedule Requested", f"attempt {new_req.attempt_number}: {pref.summary()}", app=app,
         cand=candidate_name(s, app), level="WARNING")


# ============================================================================== booking
def revalidate_calendar_slot(ctx: AppContext, rnd: InterviewRound, slot: AdminAvailabilitySlot,
                             ignore_event: tuple | None = None) -> str | None:
    """Return a conflict description or None. Raises Calendar* errors to the caller."""
    buf = timedelta(minutes=rnd.buffer_minutes)
    busy = ctx.calendar.busy(rnd.interviewers or [rnd.coordinator], slot.start_utc - buf, slot.end_utc + buf)
    for email, blocks in (busy or {}).items():
        for bs, be in blocks:
            if ignore_event and bs == ignore_event[0] and be == ignore_event[1]:
                continue
            if bs < slot.end_utc + buf and be > slot.start_utc - buf:
                return f"{email} is now busy at that time"
    return None


def handle_book_interview(ctx: AppContext, s: Session, task: AgentTask) -> None:
    req = s.get(SchedulingRequest, task.payload["request_id"])
    slot = s.get(AdminAvailabilitySlot, task.payload["slot_id"])
    if req is None or slot is None:
        return
    with log_context(application_id=req.application_id):
        _book(ctx, s, req, slot)


def _book(ctx: AppContext, s: Session, req: SchedulingRequest, slot: AdminAvailabilitySlot) -> None:
    st = SchedState(req.status)
    if st not in (Q.CANDIDATE_ACCEPTED, Q.BOOKING_IN_PROGRESS, Q.BOOKING_RETRY_PENDING, Q.MEET_LINK_PENDING):
        log.info("Booking skipped: request %s is %s", req.id, req.status)
        return
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    job = s.get(JobOpening, app.job_id)
    cand = candidate_name(s, app)
    if app.state not in (AppState.SCHEDULING_IN_PROGRESS.value, AppState.INTERVIEW_SCHEDULED.value) or \
            job.status != "ACTIVE":
        slot.status = "RELEASED"
        return escalate_scheduling_request(ctx, s, req, f"booking stopped: application {app.state}, job {job.status}")
    lock = s.execute(update(InterviewRound).where(InterviewRound.id == rnd.id,
                                                  (InterviewRound.booking_lock.is_(None)) |
                                                  (InterviewRound.booking_lock == req.id))
                     .values(booking_lock=req.id)).rowcount
    if lock != 1:
        from app.services.workflow import ConcurrentModification
        raise ConcurrentModification(f"another booking is in progress for round {rnd.id}")
    if st != Q.BOOKING_IN_PROGRESS:
        sched_transition(s, req, Q.BOOKING_IN_PROGRESS, reason="booking the accepted slot")
    prev = scheduled_interview(s, rnd.id)
    if prev and prev.slot_id == slot.id:
        prev = None
    key = f"vtab-{rnd.id}-{slot.id}".lower()
    iv = s.scalar(select(Interview).where(Interview.booking_key == key))
    if iv is None:
        iv = Interview(id=new_id("INT"), application_id=app.id, interview_round_id=rnd.id, scheduling_request_id=req.id,
                       slot_id=slot.id, booking_key=key, start_utc=slot.start_utc, end_utc=slot.end_utc,
                       timezone=rnd.timezone, interview_type=rnd.interview_type,
                       previous_interview_id=prev.id if prev else None)
        s.add(iv)
        s.flush()
        seen: set[str] = set()
        for email, role in [(app.reply_to_addr, "CANDIDATE")] + [(e, "INTERVIEWER") for e in rnd.interviewers]:
            if email not in seen:
                seen.add(email)
                s.add(InterviewAttendee(interview_id=iv.id, email=email, role=role))
        s.add(CalendarEvent(interview_id=iv.id, provider=ctx.calendar.name, idempotency_key=key))
        s.add(MeetingLink(interview_id=iv.id))
        s.flush()
    cal = s.scalar(select(CalendarEvent).where(CalendarEvent.interview_id == iv.id))
    mlink = s.scalar(select(MeetingLink).where(MeetingLink.interview_id == iv.id))
    s.commit()  # persist booking intent BEFORE any external side effect

    expected = sorted({app.reply_to_addr} | set(rnd.interviewers))
    live_jitsi = ctx.settings.meeting_provider == "jitsi"
    try:
        # (20) idempotent: an event from an earlier attempt (e.g. a timeout with unknown outcome) is reused
        ev = None
        if cal.provider_event_id:
            ev = ctx.calendar.get_event(cal.provider_event_id)
            if ev and ev["status"] == "cancelled":
                ev, cal.provider_event_id = None, None
        if ev is None:
            ev = ctx.calendar.find_by_key(key)
            if ev:
                sched_event(s, app.id, "CALENDAR_EVENT_RECONCILED", req=req, payload={"event": ev["id"]})
        if ev is None:
            # (13.3) re-check every interviewer's calendar immediately before booking
            conflict = revalidate_calendar_slot(ctx, rnd, slot,
                                                ignore_event=(prev.start_utc, prev.end_utc) if prev else None)
            if conflict:
                return _slot_conflict(ctx, s, app, req, rnd, slot, iv, cal, conflict)
        if ev is None and prev and prev.calendar_event_id:
            ev = reschedule_calendar_event(ctx, s, prev, slot, rnd)
        if ev is None:
            cal.attempts += 1
            ev = create_calendar_event(ctx, s, app, rnd, iv, job, key, expected)
        cal.provider_event_id, cal.html_link, cal.status = ev["id"], ev.get("html_link"), "CREATED"
        iv.calendar_event_id = ev["id"]
        s.commit()  # persist provider event id as soon as known
        # (13.7/13.8) Meet link (legacy Google Meet provider only; the live Jitsi room is provisioned below)
        if not live_jitsi and not ev.get("meet_url"):
            if SchedState(req.status) != Q.MEET_LINK_PENDING:
                sched_transition(s, req, Q.MEET_LINK_PENDING, reason="event created; generating Meet link")
            mlink.attempts += 1
            s.commit()
            ev = generate_google_meet_link(ctx, cal.provider_event_id, key)
        ev = ctx.calendar.get_event(cal.provider_event_id) or ev
        if ev["status"] == "cancelled":
            raise CalendarUnavailable("event disappeared during booking")
        if not live_jitsi and not (ev.get("meet_url") or "").startswith("https://meet.google.com/"):
            raise CalendarUnavailable("Meet link missing or invalid after creation")
        if ev["attendees"] != expected:  # (48) wrong attendee -> enforce the validated list
            sched_event(s, app.id, "ATTENDEES_CORRECTED", req=req, payload={"had": ev["attendees"], "set": expected})
            ev = ctx.calendar.set_attendees(cal.provider_event_id, expected)
    except CalendarAuthError as e:
        if not live_jitsi:
            return _calendar_auth_problem(ctx, s, app, req, slot, str(e))
        log.warning("Google Calendar auth unavailable (%s) for live VTab booking %s - continuing without calendar event",
                    e, iv.id)
        ctx.calendar_auth_ok = False
        cal.status, cal.last_error = "FAILED", f"CalendarAuthError: {e}"[:500]
        ev = None
    except (CalendarUnavailable, CalendarTimeout, CalendarError) as e:
        cal.last_error = f"{type(e).__name__}: {e}"[:500]
        if live_jitsi:
            log.warning("Google Calendar error (%s) for live VTab booking %s - continuing without calendar event",
                        e, iv.id)
            cal.status = "FAILED"
            ev = None
        else:
            if "Meet" in str(e) or SchedState(req.status) == Q.MEET_LINK_PENDING:
                mlink.status, mlink.last_error = "FAILED" if mlink.attempts >= 3 else "PENDING", str(e)[:300]
                if mlink.attempts >= 3:
                    s.commit()
                    return escalate_meet_failure(ctx, s, app, req, iv, str(e))
            if SchedState(req.status) in (Q.BOOKING_IN_PROGRESS, Q.MEET_LINK_PENDING):
                sched_transition(s, req, Q.BOOKING_RETRY_PENDING, reason=f"calendar step failed: {type(e).__name__}")
            s.commit()
            raise CalendarRetry(str(e)) from e

    # ---- verified: persist + invite
    meeting_url = ev.get("meet_url") if ev else None
    if live_jitsi:
        # customised Jitsi room + live session; meet_url carries the CANDIDATE link only
        from app.interview.live_interview import provision_live_interview
        iv.status, iv.start_utc, iv.end_utc = "SCHEDULED", slot.start_utc, slot.end_utc
        s.flush()
        try:
            meeting_url = provision_live_interview(ctx, s, iv)
        except Exception as e:  # never lose a verified booking: fall back to the calendar's own link if any
            log.error("Live Jitsi provisioning failed for %s: %s", iv.id, e)
            if not (ev and ev.get("meet_url")):
                raise
            meeting_url = ev["meet_url"]
    mlink.url, mlink.status, mlink.verified_at, mlink.provider_event_id = (
        meeting_url, "READY", utcnow(), (ev["id"] if ev else None)
    )
    iv.meet_url, iv.status, iv.confirmed_at = meeting_url, "SCHEDULED", utcnow()
    iv.start_utc, iv.end_utc = slot.start_utc, slot.end_utc
    cal.last_synced_at = utcnow()
    slot.status = "BOOKED"
    rnd.status, rnd.booking_lock = "SCHEDULED", None
    from app.scheduling.default_slots import held_reservation, release_reservations
    if prev:
        prev.status, prev.cancel_reason = "RESCHEDULED", f"moved to {iv.id}"
        cancel_reminders(s, interview_id=prev.id)
        release_reservations(s, interview_id=prev.id, reason=f"rescheduled to {iv.id}")
    res = held_reservation(s, req.id)
    if res is not None:
        res.interview_id, res.status = iv.id, "CONFIRMED"
        res.confirmed_at = res.confirmed_at or utcnow()
    if SchedState(req.status) != Q.INVITATION_PENDING:
        walk(s, req, *([Q.BOOKING_IN_PROGRESS] if SchedState(req.status) == Q.BOOKING_RETRY_PENDING else []),
             Q.INVITATION_PENDING, reason="calendar event + Meet link verified")
    if app.state != AppState.INTERVIEW_SCHEDULED.value:
        app_to(s, app, AppState.INTERVIEW_SCHEDULED, reason=f"interview {iv.id} confirmed",
               event_type="INTERVIEW_SCHEDULED")
    sched_event(s, app.id, "INTERVIEW_BOOKED", req=req, payload={"interview": iv.id, "event": iv.calendar_event_id,
                                                                 "meet": iv.meet_url, "rescheduled_from": prev.id if prev else None})
    send_interview_confirmation(ctx, s, app, rnd, iv, job, rescheduled=prev is not None)
    for h in ctx.settings.interview_reminder_hours_before:
        due = iv.start_utc - timedelta(hours=h)
        if due > utcnow():
            for email in expected:
                schedule_scheduling_reminder(s, app_id=app.id, req_id=req.id, target_id=iv.id,
                                             recipient_type="INTERVIEW", recipient=email,
                                             sequence=int(h * 10), due_at=due, interview_id=iv.id)
    live("Interview Booked", f"{fmt_range(iv.start_utc, iv.end_utc, round_tz(rnd))} - "
         + ("VTab interview room ready" if live_jitsi else "Meet link verified"),
         app=app, cand=cand, level="SUCCESS")


def create_calendar_event(ctx, s, app, rnd, iv, job, key, attendees) -> dict:
    cand = candidate_name(s, app)
    return ctx.calendar.create_event(
        key=key, summary=f"{rnd.name}: {cand} - {job.title} ({ctx.settings.company_name})",
        description=f"Interview for {job.title}.\nApplication: {app.id}\nInterview: {iv.id}\n"
                    f"Scheduled by the {ctx.settings.company_name} recruitment agent.",
        start=iv.start_utc, end=iv.end_utc, timezone_name=rnd.timezone, attendees=attendees)


def generate_google_meet_link(ctx: AppContext, calendar_event_id: str, key: str) -> dict:
    return ctx.calendar.ensure_meet(calendar_event_id, key)


def reschedule_calendar_event(ctx, s, prev: Interview, slot, rnd) -> dict:
    ev = ctx.calendar.get_event(prev.calendar_event_id)
    if not ev or ev["status"] == "cancelled":
        return None
    sched_event(s, prev.application_id, "CALENDAR_EVENT_RESCHEDULED", payload={"event": prev.calendar_event_id,
                                                                               "to": str(slot.start_utc)})
    return ctx.calendar.update_time(prev.calendar_event_id, slot.start_utc, slot.end_utc, rnd.timezone)


def cancel_calendar_event(ctx: AppContext, s: Session, iv: Interview, reason: str) -> None:
    if iv.calendar_event_id:
        ctx.calendar.cancel_event(iv.calendar_event_id)
        cal = s.scalar(select(CalendarEvent).where(CalendarEvent.interview_id == iv.id))
        if cal:
            cal.status = "CANCELLED"
    iv.status, iv.cancelled_at, iv.cancel_reason = "CANCELLED", utcnow(), reason
    cancel_reminders(s, interview_id=iv.id)
    from app.scheduling.default_slots import release_reservations
    release_reservations(s, interview_id=iv.id, reason=f"interview cancelled: {reason}")
    sched_event(s, iv.application_id, "INTERVIEW_CANCELLED", payload={"interview": iv.id, "reason": reason})


def send_interview_confirmation(ctx, s, app, rnd, iv, job, *, rescheduled: bool) -> None:
    tz_c = resolve_tz(s.get(SchedulingRequest, iv.scheduling_request_id).candidate_timezone) or round_tz(rnd)
    word = "rescheduled" if rescheduled else "confirmed"
    when_c = fmt_range(iv.start_utc, iv.end_utc, tz_c)
    loc = utc_to_local(iv.start_utc, tz_c)
    base = {"job_title": job.title, "round_name": rnd.name, "duration": rnd.duration_minutes,
            "interview_type": rnd.interview_type.lower(), "meet_url": iv.meet_url, "interview_ref": iv.id,
            "confirm_word": word, "confirm_title": word.capitalize(),
            "when_short": f"{loc:%d %b %H:%M} {loc.tzname()}"}
    live_sfx = "_live" if _live_recruiter_url(ctx, s, iv) else ""
    enqueue_email(s, ctx, template_key="sched_candidate_confirmation" + live_sfx, to_addr=app.reply_to_addr,
                  category="CANDIDATE_SCHEDULING", application=app, idempotency_key=f"confirm:{iv.id}:candidate",
                  on_sent_action=f"SCHED_CONFIRMED:{iv.id}", scheduling_request_id=iv.scheduling_request_id,
                  variables={**base, "candidate_name": candidate_name(s, app), "when": when_c})
    when_i = fmt_range(iv.start_utc, iv.end_utc, round_tz(rnd))
    rec_recipients: list[str] = []
    seen_rec: set[str] = {(app.reply_to_addr or "").strip().lower()}
    raw_rec = list(rnd.interviewers or [])
    if live_sfx:
        if rnd.coordinator:
            raw_rec.append(rnd.coordinator)
        raw_rec.extend(ctx.settings.scheduling_admins or [])
    for e in raw_rec:
        em = (e or "").strip()
        if em and "@" in em and em.lower() not in seen_rec:
            seen_rec.add(em.lower())
            rec_recipients.append(em)
    # Phase 2: candidate profile brief + the application's own original resume for the recruiter(s)
    from app.scheduling.candidate_brief import brief_text, get_candidate_brief, primary_resume_attachment
    brief = get_candidate_brief(ctx, s, app) if rec_recipients else None  # cached for the dashboard card
    resume = primary_resume_attachment(ctx, s, app) if rec_recipients else None
    tz_i = round_tz(rnd)
    for email in rec_recipients:
        rec_url = _live_recruiter_url(ctx, s, iv, email)  # recruiter link never goes to the candidate
        enqueue_email(s, ctx, template_key="sched_interviewer_confirmation" + live_sfx, to_addr=email,
                      category="INTERVIEWER",
                      application=app, idempotency_key=f"confirm:{iv.id}:{email}",
                      scheduling_request_id=iv.scheduling_request_id,
                      attachments=[resume] if resume else None,
                      variables={**base, "candidate_name": candidate_name(s, app), "application_ref": app.id,
                                 "when": when_i, "interviewers": ", ".join(rec_recipients),
                                 "timezone": getattr(tz_i, "key", str(tz_i)), "candidate_email": brief["email"],
                                 "profile_block": brief_text(brief), "profile": brief,
                                 "resume_note": (f"Attached: {resume['filename']} (original resume)" if resume
                                                 else "Resume file not available for attachment."),
                                 **({"meet_url": rec_url} if rec_url else {})})


def _live_recruiter_url(ctx: AppContext, s: Session, iv: Interview, email: str | None = None) -> str | None:
    """Recruiter link of the live Jitsi interview (None when the interview uses the legacy Google Meet flow)."""
    if ctx.settings.meeting_provider != "jitsi":
        return None
    from app.interview.live_interview import recruiter_url_for_interview
    return recruiter_url_for_interview(ctx, s, iv, email)


def _on_confirmation_sent(s: Session, ctx: AppContext, outbox: EmailOutbox) -> None:
    iv = s.get(Interview, outbox.on_sent_action.split(":", 1)[1])
    if iv is None:
        return
    req = s.get(SchedulingRequest, iv.scheduling_request_id)
    app = s.get(Application, iv.application_id)
    att = s.scalar(select(InterviewAttendee).where(InterviewAttendee.interview_id == iv.id,
                                                   InterviewAttendee.role == "CANDIDATE"))
    if att:
        att.invitation_status = "SENT"
    if req and SchedState(req.status) == Q.INVITATION_PENDING:
        sched_transition(s, req, Q.INTERVIEW_SCHEDULED, reason="confirmation delivered to candidate")
    if app and app.state != AppState.INTERVIEW_SCHEDULED.value:
        app_to(s, app, AppState.INTERVIEW_SCHEDULED, reason=f"interview {iv.id} confirmed",
               event_type="INTERVIEW_SCHEDULED")
    live("Interview Scheduled", f"Confirmation + Meet link delivered ({iv.id})", app=app,
         cand=candidate_name(s, app), level="SUCCESS", status="Interview Scheduled")


ON_SENT_HOOKS["SCHED_CONFIRMED"] = _on_confirmation_sent


def _on_offer_sent(s: Session, ctx: AppContext, outbox_row: EmailOutbox) -> None:
    offer_id = outbox_row.on_sent_action.split(":", 1)[1]
    offer = s.get(CandidateSlotOffer, offer_id)
    if offer and offer.status == "ACTIVE":
        issued_at = outbox_row.sent_at or utcnow()
        offer.expires_at = issued_at + timedelta(hours=24)


ON_SENT_HOOKS["MARK_OFFER_SENT"] = _on_offer_sent


def _after_shortlist(s: Session, ctx: AppContext, app: Application) -> None:
    if ctx.settings.scheduling_enabled:
        enqueue_task(s, "START_SCHEDULING", {"application_id": app.id, "reason": "shortlisted"},
                     idempotency_key=f"start:{app.id}:initial", application_id=app.id)


ON_SENT_HOOKS["AFTER_SHORTLIST"] = _after_shortlist


def _slot_conflict(ctx, s, app, req, rnd, slot, iv, cal, conflict: str) -> None:
    slot.status, slot.invalid_reason = "UNAVAILABLE", conflict
    iv.status, iv.cancel_reason = "FAILED", f"slot conflict: {conflict}"
    cal.status = "FAILED"
    rnd.booking_lock = None
    sched_event(s, app.id, "SLOT_CONFLICT_AT_BOOKING", req=req, payload={"slot": slot.id, "conflict": conflict})
    candidate_message(ctx, s, app, "We are sorry - the interview time you selected has just become unavailable. We "
                      "are arranging new times with the interview panel and will email you shortly.",
                      key=f"conflict:{slot.id}", req=req)
    request_admin_availability(ctx, s, req, heading="Selected slot became unavailable - new availability needed",
                               extra=f"The candidate accepted {fmt_range(slot.start_utc, slot.end_utc, round_tz(rnd))} "
                                     f"but it is no longer free ({conflict}).")
    live("Slot Conflict", conflict, app=app, cand=candidate_name(s, app), level="WARNING")


def _calendar_auth_problem(ctx, s, app, req, slot, err: str) -> None:
    ctx.calendar_auth_ok = False
    if SchedState(req.status) in (Q.BOOKING_IN_PROGRESS, Q.MEET_LINK_PENDING):
        sched_transition(s, req, Q.BOOKING_RETRY_PENDING, reason="calendar authorization required")
    operator_alert(s, ctx, "Google Calendar authorization required",
                   f"Booking for {app.id} is paused: {err}\nFix: python run.py --auth-calendar (booking resumes "
                   "automatically).", key=f"calauth:{utcnow():%Y%m%d%H}")
    n = len(s.scalars(select(AgentTask.id).where(AgentTask.idempotency_key.like(f"book:{req.id}:{slot.id}%"))).all())
    enqueue_task(s, "BOOK_INTERVIEW", {"request_id": req.id, "slot_id": slot.id},
                 idempotency_key=f"book:{req.id}:{slot.id}:auth{n}", application_id=app.id, delay_seconds=300,
                 max_attempts=8)


def escalate_meet_failure(ctx, s, app, req, iv, err) -> None:
    sched_event(s, app.id, "MEET_LINK_FAILED", req=req, payload={"interview": iv.id, "error": err[:300]})
    admin_notice(ctx, s, app, "Google Meet link could not be generated",
                 f"The calendar event for interview {iv.id} exists but no Meet link could be created after 3 attempts "
                 f"({err[:200]}). Add a Meet link to the event manually; the candidate has NOT been confirmed yet. "
                 f"Retry with: COMMAND: RESUME_SCHEDULING {app.id}", key=f"meet:{iv.id}")


# ============================================================================== withdrawal / commands
def on_application_withdrawn(ctx: AppContext, s: Session, app: Application, actor: str) -> None:
    """Called by Phase 1 withdrawal handling: stop scheduling, cancel future bookings, notify admin."""
    reqs = s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app.id)).all()
    touched = False
    for req in reqs:
        if SchedState(req.status) not in SCHED_TERMINAL or SchedState(req.status) == Q.INTERVIEW_SCHEDULED:
            close_scheduling_request(ctx, s, req, target=Q.CANDIDATE_WITHDRAWN, reason="candidate withdrew", actor=actor)
            touched = True
    cancel_reminders(s, app_id=app.id)
    future = s.scalars(select(Interview).where(Interview.application_id == app.id, Interview.status == "SCHEDULED",
                                               Interview.start_utc > utcnow())).all()
    for iv in future:
        if ctx.settings.cancel_events_on_withdrawal:
            enqueue_task(s, "CANCEL_INTERVIEW", {"interview_id": iv.id, "reason": "candidate withdrew"},
                         idempotency_key=f"cancel:{iv.id}", application_id=app.id)
        touched = True
    for r in s.scalars(select(InterviewRound).where(InterviewRound.application_id == app.id)):
        r.status = "CLOSED"
    if touched:
        admin_notice(ctx, s, app, "Candidate withdrew", "The candidate withdrew their application. Scheduling has "
                     "stopped" + (" and the booked interview is being cancelled." if future else "."),
                     key=f"withdraw:{app.id}")


def handle_cancel_interview(ctx: AppContext, s: Session, task: AgentTask) -> None:
    iv = s.get(Interview, task.payload["interview_id"])
    if iv is None or iv.status == "CANCELLED":
        return
    try:
        cancel_calendar_event(ctx, s, iv, task.payload.get("reason", "cancelled"))
    except CalendarAuthError as e:
        ctx.calendar_auth_ok = False
        raise CalendarRetry(str(e)) from e
    except (CalendarUnavailable, CalendarTimeout) as e:
        raise CalendarRetry(str(e)) from e


def handle_admin_command(ctx: AppContext, s: Session, em: EmailMessage, cmd: str, args: list[str],
                         index: int = 0) -> tuple[str, str]:
    app = s.get(Application, args[0]) if args else None
    result, detail = "REJECTED", ""
    try:
        if app is None:
            detail = "unknown or missing application id"
        elif cmd == "RESUME_SCHEDULING":
            req = s.scalar(select(SchedulingRequest).where(SchedulingRequest.application_id == app.id)
                           .order_by(SchedulingRequest.created_at.desc()))
            if req and SchedState(req.status) in (Q.SCHEDULING_ON_HOLD, Q.NO_RESPONSE_ESCALATED,
                                                  Q.BOOKING_RETRY_PENDING, Q.MEET_LINK_PENDING):
                app_to(s, app, AppState.SCHEDULING_IN_PROGRESS, reason="resumed by admin", actor=em.from_addr)
                if SchedState(req.status) in (Q.BOOKING_RETRY_PENDING, Q.MEET_LINK_PENDING):
                    off = s.scalar(select(CandidateSlotOffer).where(CandidateSlotOffer.scheduling_request_id == req.id,
                                                                    CandidateSlotOffer.status == "ACCEPTED"))
                    enqueue_task(s, "BOOK_INTERVIEW", {"request_id": req.id, "slot_id": off.selected_slot_id},
                                 idempotency_key=f"book:{req.id}:{off.selected_slot_id}:resume{em.id}",
                                 application_id=app.id)
                else:
                    request_admin_availability(ctx, s, req, heading="Scheduling resumed - availability needed")
                result, detail = "ACCEPTED", "scheduling resumed"
            else:
                app_to(s, app, AppState.SCHEDULING_IN_PROGRESS, reason="resumed by admin", actor=em.from_addr)
                new = start_scheduling(ctx, s, app, kind="REBOOK", reason=f"resumed by {em.from_addr}")
                result, detail = ("ACCEPTED", f"new scheduling request {new.id}") if new else ("REJECTED",
                                                                                              "nothing to resume")
        elif cmd == "CLOSE_SCHEDULING":
            req = active_request(s, app.id)
            if not req:
                detail = "no active scheduling request"
            else:
                close_scheduling_request(ctx, s, req, target=Q.SCHEDULING_CLOSED, reason=f"closed by {em.from_addr}",
                                         actor=em.from_addr)
                if not scheduled_interview(s, req.interview_round_id):
                    app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="scheduling closed by admin", actor=em.from_addr)
                result, detail = "ACCEPTED", f"{req.id} closed (candidate not rejected)"
        elif cmd == "CANCEL_INTERVIEW":
            ivs = s.scalars(select(Interview).where(Interview.application_id == app.id,
                                                    Interview.status == "SCHEDULED")).all()
            if not ivs:
                detail = "no scheduled interview"
            else:
                for iv in ivs:
                    enqueue_task(s, "CANCEL_INTERVIEW", {"interview_id": iv.id, "reason": f"cancelled by {em.from_addr}"},
                                 idempotency_key=f"cancel:{iv.id}", application_id=app.id)
                    r = s.get(InterviewRound, iv.interview_round_id)
                    r.status = "ON_HOLD"
                app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="interview cancelled by admin", actor=em.from_addr)
                result, detail = "ACCEPTED", f"{len(ivs)} interview(s) being cancelled"
        elif cmd == "NEXT_ROUND":
            if app.state != AppState.INTERVIEW_SCHEDULED.value:
                detail = f"application is {app.state}, expected INTERVIEW_SCHEDULED"
            else:
                new = start_scheduling(ctx, s, app, reason=f"next round requested by {em.from_addr}")
                result, detail = ("ACCEPTED", f"next round request {new.id}") if new else ("REJECTED",
                                                                                          "no further round configured")
        elif cmd == "SET_PANEL" and len(args) >= 2:
            emails = [e.strip().lower() for e in " ".join(args[1:]).replace(";", ",").split(",") if "@" in e]
            rnd = s.scalar(select(InterviewRound).where(InterviewRound.application_id == app.id)
                           .order_by(InterviewRound.round_order.desc()))
            if not rnd or not emails or not any(e in ctx.settings.scheduling_admins for e in emails):
                detail = "need a round and at least one authorized scheduling admin in the panel"
            else:
                old = rnd.interviewers
                rnd.interviewers = emails
                if rnd.coordinator not in emails:
                    rnd.coordinator = next(e for e in emails if e in ctx.settings.scheduling_admins)
                sched_event(s, app.id, "PANEL_CHANGED", round_id=rnd.id, actor=em.from_addr,
                            payload={"from": old, "to": emails})
                iv = scheduled_interview(s, rnd.id)
                if iv and iv.calendar_event_id:
                    ctx.calendar.set_attendees(iv.calendar_event_id, sorted({app.reply_to_addr} | set(emails)))
                    job = s.get(JobOpening, app.job_id)
                    for e in set(emails) - set(old):
                        rec_url = _live_recruiter_url(ctx, s, iv, e)
                        enqueue_email(s, ctx, template_key="sched_interviewer_confirmation" + ("_live" if rec_url else ""),
                                      to_addr=e,
                                      category="INTERVIEWER", application=app, idempotency_key=f"panel:{iv.id}:{e}",
                                      variables={"candidate_name": candidate_name(s, app), "application_ref": app.id,
                                                 "job_title": job.title, "round_name": rnd.name,
                                                 "interview_type": rnd.interview_type.lower(),
                                                 "duration": rnd.duration_minutes, "meet_url": rec_url or iv.meet_url,
                                                 "interview_ref": iv.id, "confirm_word": "updated (you were added)",
                                                 "when_short": f"{utc_to_local(iv.start_utc, round_tz(rnd)):%d %b %H:%M}",
                                                 "when": fmt_range(iv.start_utc, iv.end_utc, round_tz(rnd)),
                                                 "interviewers": ", ".join(emails)})
                result, detail = "ACCEPTED", f"panel set to {', '.join(emails)}"
        else:
            detail = f"unknown scheduling command {cmd}"
    except (SchedulingError, CalendarError) as e:
        detail = f"{type(e).__name__}: {e}"
    log.info("Scheduling command %s %s -> %s (%s)", cmd, args[:1], result, detail)
    if app is not None:
        sched_event(s, app.id, "ADMIN_COMMAND", actor=em.from_addr, payload={"cmd": cmd, "result": result,
                                                                             "detail": detail})
    enqueue_email(s, ctx, template_key="admin_command_result", to_addr=em.from_addr, category="ADMIN_REPLY",
                  idempotency_key=f"schedcmd:{em.id}:{index}", reply_to=em, use_application_thread=True,
                  variables={"command": f"{cmd} {' '.join(args)}", "result": result, "detail": detail})
    return result, detail


def purge_application_scheduling(ctx: AppContext, s: Session, app_id: str) -> None:
    """Dashboard record deletion: cancel future bookings (best effort) and delete scheduling rows.
    scheduling_events are kept as the immutable audit trail."""
    from sqlalchemy import delete as sql_delete
    from app.db.models import InterviewSlotReservation, SchedulingAttempt

    s.execute(sql_delete(InterviewSlotReservation).where(InterviewSlotReservation.application_id == app_id))
    ivs = s.scalars(select(Interview).where(Interview.application_id == app_id)).all()
    if ivs:
        for iv in ivs:
            if iv.status == "SCHEDULED" and iv.calendar_event_id and iv.start_utc > utcnow() and ctx.calendar:
                try:
                    ctx.calendar.cancel_event(iv.calendar_event_id)
                except Exception as e:  # never block a deletion on the calendar
                    log.warning("Could not cancel calendar event %s during deletion: %s", iv.calendar_event_id, e)
        iv_ids = [iv.id for iv in ivs]
        for model in (InterviewAttendee, CalendarEvent, MeetingLink):
            s.execute(sql_delete(model).where(model.interview_id.in_(iv_ids)))
        s.execute(sql_delete(Interview).where(Interview.id.in_(iv_ids)))
    for model in (SchedulingReminder, CandidateSlotOffer, AdminAvailabilitySlot,
                  AdminAvailabilityRequest, SchedulingAttempt, SchedulingRequest, InterviewRound):
        s.execute(sql_delete(model).where(model.application_id == app_id))


# ============================================================================== maintenance
def maintenance(ctx: AppContext) -> None:
    if not ctx.settings.scheduling_enabled:
        return
    with ctx.db.session() as s:
        _kickoff_shortlisted(ctx, s)
    with ctx.db.session() as s:
        _due_reminders(ctx, s)
    with ctx.db.session() as s:
        _expired_offers(ctx, s)
    with ctx.db.session() as s:
        _paused_jobs(ctx, s)
    try:
        with ctx.db.session() as s:
            _calendar_sync(ctx, s)
    except (CalendarError, OSError) as e:
        log.warning("Calendar sync skipped: %s", e)


def _kickoff_shortlisted(ctx, s) -> None:
    apps = s.scalars(select(Application).where(
        Application.state == AppState.SHORTLISTED_AWAITING_SCHEDULING.value)).all()
    for app in apps:
        if not s.scalar(select(SchedulingRequest.id).where(SchedulingRequest.application_id == app.id)):
            enqueue_task(s, "START_SCHEDULING", {"application_id": app.id, "reason": "shortlisted"},
                         idempotency_key=f"start:{app.id}:initial", application_id=app.id)


def _due_reminders(ctx, s) -> None:
    due = s.scalars(select(SchedulingReminder).where(SchedulingReminder.status == "PENDING",
                                                     SchedulingReminder.due_at <= utcnow())
                    .order_by(SchedulingReminder.due_at).limit(50)).all()
    for rem in due:
        # atomic claim: a reminder runs at most once even if maintenance runs twice (72)
        if s.execute(update(SchedulingReminder).where(SchedulingReminder.id == rem.id,
                                                      SchedulingReminder.status == "PENDING")
                     .values(status="SENT", sent_at=utcnow())).rowcount != 1:
            continue
        app = s.get(Application, rem.application_id)
        req = s.get(SchedulingRequest, rem.scheduling_request_id) if rem.scheduling_request_id else None
        from app.agents.communication import is_application_post_interview
        if app is None or is_application_post_interview(app):
            rem.status = "SKIPPED"
            continue
        with log_context(application_id=app.id):
            if rem.recipient_type in ("ADMIN", "ADMIN_ESCALATE"):
                aar = s.get(AdminAvailabilityRequest, rem.target_id)
                if not aar or aar.status != "PENDING" or not req or SchedState(req.status) not in ADMIN_WAIT_STATES:
                    rem.status = "SKIPPED"
                    continue
                rnd = s.get(InterviewRound, req.interview_round_id)
                if rem.recipient_type == "ADMIN":
                    aar.reminder_count += 1
                    job = s.get(JobOpening, app.job_id)
                    alt = _next_alternate(s, req, rnd)
                    enqueue_email(s, ctx, template_key="sched_admin_reminder", to_addr=aar.admin_email,
                                  category="SCHEDULING_ADMIN", application=app, idempotency_key=f"rem:{rem.id}",
                                  scheduling_request_id=req.id, variables={
                                      "reminder_no": rem.sequence, "candidate_name": candidate_name(s, app),
                                      "job_title": job.title, "round_name": rnd.name, "request_ref": req.id,
                                      "escalation_target": alt or "the hiring manager"})
                    if SchedState(req.status) == Q.AWAITING_ADMIN_AVAILABILITY:
                        sched_transition(s, req, Q.ADMIN_REMINDER_PENDING, reason=f"admin reminder {rem.sequence} sent")
                else:
                    aar.status = "ESCALATED"
                    alt = _next_alternate(s, req, rnd)
                    if alt:
                        sched_event(s, app.id, "ADMIN_NO_RESPONSE_ESCALATED", req=req,
                                    payload={"from": aar.admin_email, "to": alt})
                        request_admin_availability(ctx, s, req, admin=alt,
                                                   heading=f"Escalated: {aar.admin_email} did not respond")
                    else:
                        escalate_scheduling_request(ctx, s, req, f"Admin {aar.admin_email} did not respond to "
                                                    "availability requests and reminders",
                                                    title="Scheduling on hold: no admin response")
            elif rem.recipient_type == "CANDIDATE":
                off = s.get(CandidateSlotOffer, rem.target_id)
                if not off or off.status != "ACTIVE" or off.expires_at <= utcnow():
                    rem.status = "SKIPPED"
                    continue
                off.reminder_count += 1
                rnd = s.get(InterviewRound, req.interview_round_id)
                job = s.get(JobOpening, app.job_id)
                tz = resolve_tz(off.display_timezone) or round_tz(rnd)
                exp = utc_to_local(off.expires_at, tz)
                enqueue_email(s, ctx, template_key="sched_candidate_reminder", to_addr=app.reply_to_addr,
                              category="CANDIDATE_SCHEDULING", application=app, idempotency_key=f"rem:{rem.id}",
                              scheduling_request_id=req.id, variables={
                                  "candidate_name": candidate_name(s, app), "job_title": job.title,
                                  "round_name": rnd.name, "display_tz": off.display_timezone,
                                  "options": offer_lines(s, [o["slot_id"] for o in off.options], tz, round_tz(rnd)),
                                  "expires_at": f"{exp:%a %d %b %Y %H:%M} {exp.tzname()}", "offer_ref": off.id})
            elif rem.recipient_type == "INTERVIEW":
                from app.agents.communication import is_application_onboarded
                iv = s.get(Interview, rem.target_id)
                if not iv or iv.status != "SCHEDULED" or iv.start_utc <= utcnow() or is_application_onboarded(app):
                    rem.status = "SKIPPED"
                    continue
                rnd = s.get(InterviewRound, iv.interview_round_id)
                job = s.get(JobOpening, app.job_id)
                is_cand = rem.recipient == app.reply_to_addr
                req0 = s.get(SchedulingRequest, iv.scheduling_request_id)
                tz = (resolve_tz(req0.candidate_timezone) if is_cand and req0 else None) or round_tz(rnd)
                loc = utc_to_local(iv.start_utc, tz)
                live_url = _live_recruiter_url(ctx, s, iv, rem.recipient) if not is_cand else None
                is_live = bool(live_url) or (is_cand and _live_recruiter_url(ctx, s, iv) is not None)
                enqueue_email(s, ctx, template_key="sched_interview_reminder" + ("_live" if is_live else ""),
                              to_addr=rem.recipient,
                              category="CANDIDATE_SCHEDULING" if is_cand else "INTERVIEWER",
                              application=app, idempotency_key=f"rem:{rem.id}", variables={
                                  "job_title": job.title, "round_name": rnd.name,
                                  "who": "candidate: you" if is_cand else f"candidate: {candidate_name(s, app)}",
                                  "when": fmt_range(iv.start_utc, iv.end_utc, tz), "meet_url": live_url or iv.meet_url,
                                  "interview_ref": iv.id, "when_short": f"{loc:%d %b %H:%M} {loc.tzname()}"})


def _expired_offers(ctx, s) -> None:
    for off in s.scalars(select(CandidateSlotOffer).where(CandidateSlotOffer.status == "ACTIVE",
                                                          CandidateSlotOffer.expires_at <= utcnow())).all():
        req = s.get(SchedulingRequest, off.scheduling_request_id)
        app = s.get(Application, off.application_id)
        with log_context(application_id=app.id):
            off.status = "EXPIRED"
            for o in off.options:
                sl = s.get(AdminAvailabilitySlot, o["slot_id"])
                if sl.status == "OFFERED":
                    sl.status = "EXPIRED"
            sched_event(s, app.id, "CANDIDATE_NO_RESPONSE", req=req, payload={"offer": off.id,
                                                                             "reminders": off.reminder_count})
            if ctx.settings.candidate_no_response_policy == "close":
                close_scheduling_request(ctx, s, req, target=Q.SCHEDULING_CLOSED,
                                         reason="candidate did not respond (policy: close)")
                if not scheduled_interview(s, req.interview_round_id):
                    app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="candidate did not respond")
                admin_notice(ctx, s, app, "Candidate did not respond", "No reply to interview options after reminders; "
                             "scheduling closed by policy (application NOT rejected).", key=f"nr:{off.id}")
            else:
                escalate_scheduling_request(ctx, s, req, "Candidate did not respond to interview options after "
                                            f"{off.reminder_count} reminder(s)", title="Candidate did not respond")
            candidate_message(ctx, s, app, "We did not receive your choice of interview time, so the offered times have "
                              "expired. Our recruitment team will contact you about next steps.",
                              key=f"expired:{off.id}", req=req)


def _paused_jobs(ctx, s) -> None:
    for req in s.scalars(select(SchedulingRequest).where(
            SchedulingRequest.status.in_([x.value for x in ADMIN_WAIT_STATES | CANDIDATE_WAIT_STATES]))).all():
        app = s.get(Application, req.application_id)
        job = s.get(JobOpening, app.job_id) if app.job_id else None
        if job and job.status != "ACTIVE":
            with log_context(application_id=app.id):
                off = active_offer(s, req)
                if off:
                    candidate_message(ctx, s, app, "We need to pause interview scheduling for this role for now. Our "
                                      "recruitment team will contact you.", key=f"paused:{req.id}", req=req)
                escalate_scheduling_request(ctx, s, req, f"Job {job.id} is {job.status}; scheduling paused",
                                            title="Scheduling paused: job on hold")


def _calendar_sync(ctx, s) -> None:
    if ctx.calendar is None:
        return
    cutoff = utcnow() - timedelta(minutes=30)
    for iv in s.scalars(select(Interview).where(Interview.status == "SCHEDULED", Interview.start_utc > utcnow(),
                                                Interview.calendar_event_id.is_not(None))).all():
        cal = s.scalar(select(CalendarEvent).where(CalendarEvent.interview_id == iv.id))
        if cal and cal.last_synced_at and cal.last_synced_at > cutoff:
            continue
        ev = ctx.calendar.get_event(iv.calendar_event_id)
        if cal:
            cal.last_synced_at = utcnow()
        app = s.get(Application, iv.application_id)
        rnd = s.get(InterviewRound, iv.interview_round_id)
        with log_context(application_id=app.id):
            if ev is None or ev["status"] == "cancelled":
                iv.status, iv.cancelled_at, iv.cancel_reason = "CANCELLED", utcnow(), "calendar event deleted externally"
                if cal:
                    cal.status = "MISSING"
                cancel_reminders(s, interview_id=iv.id)
                rnd.status = "ON_HOLD"
                sched_event(s, app.id, "CALENDAR_EVENT_CANCELLED_EXTERNALLY", payload={"interview": iv.id})
                app_to(s, app, AppState.SCHEDULING_ON_HOLD, reason="calendar event was deleted outside the agent")
                admin_notice(ctx, s, app, "Interview event deleted in Google Calendar",
                             f"The calendar event for interview {iv.id} was deleted/cancelled outside the agent. "
                             f"To rebook reply: COMMAND: RESUME_SCHEDULING {app.id}", key=f"evdel:{iv.id}")
                continue
            if ev["start"] and (ev["start"] != iv.start_utc or ev["end"] != iv.end_utc):
                sched_event(s, app.id, "CALENDAR_EVENT_MODIFIED_EXTERNALLY",
                            payload={"interview": iv.id, "from": str(iv.start_utc), "to": str(ev["start"])})
                admin_notice(ctx, s, app, "Interview time changed in Google Calendar",
                             f"Interview {iv.id} moved in the calendar from {iv.start_utc} UTC to {ev['start']} UTC "
                             "outside the agent. Attendees were notified by Google; the record has been updated.",
                             key=f"evmod:{iv.id}:{ev['start']}")
                iv.start_utc, iv.end_utc = ev["start"], ev["end"]
            expected = sorted({app.reply_to_addr} | set(rnd.interviewers))
            if ev["attendees"] != expected:
                sched_event(s, app.id, "ATTENDEES_CORRECTED", payload={"had": ev["attendees"], "set": expected})
                ctx.calendar.set_attendees(iv.calendar_event_id, expected)
