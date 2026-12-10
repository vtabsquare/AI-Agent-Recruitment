"""Automated daily interview slots (Interview Workflow Improvements - Phase 1).

Every selectable working day offers fixed default slots (by default Morning 11:00-13:00 and Afternoon
15:30-17:00 in the round's timezone). The recruiter only picks a DATE; the system shows which slots are still
free across ALL applications and sends them with one click (``send_default_slots``).

Booking (Review Update Part 1 / Section 1 - ``SCHEDULING_AUTO_CONFIRM=true``, the default):

   Candidate "Yes, I'm available" + preferred slot -> ``candidate_accepts_slot`` atomically locks the slot and
   immediately runs ``confirm_interview`` (reservation CONFIRMED, Interview + InterviewSession + VTab links,
   confirmation emails to candidate AND recruiter). No recruiter click is needed. If the automatic booking
   cannot complete (e.g. a calendar outage) the slot stays HELD and the recruiter is asked to confirm it manually.

Optional manual mode (``SCHEDULING_AUTO_CONFIRM=false``) is two-step:

1. Candidate "Yes, I'm available" + preferred slot  -> the slot is HELD (``candidate_selects_slot``); nothing
   is booked yet and the recruiter is notified (email + dashboard).
2. Recruiter "Confirm Interview"                       -> the hold becomes CONFIRMED and the existing booking
   pipeline (``agent._book``: Interview + live InterviewSession + confirmation emails) runs
   (``confirm_interview``). "Decline" releases the hold and lets the recruiter send a fresh date.

Double-booking is prevented in the database: ``interview_slot_reservations`` has a partial UNIQUE index on
(resource_key, start_utc) for HELD/CONFIRMED rows, and a hold is inserted with one atomic
``INSERT ... SELECT ... WHERE NOT EXISTS (overlap)`` statement (serialised with an advisory transaction lock
on PostgreSQL, ``SELECT ... FOR UPDATE`` re-checks on confirmation).

The existing SchedState machine and CHECK constraints are reused unchanged: a held selection is the
``CANDIDATE_ACCEPTED`` state; booking starts only when the recruiter confirms.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from sqlalchemy import DateTime, String, and_, bindparam, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents.communication import enqueue_email
from app.context import AppContext
from app.db.models import (
    AdminAvailabilityRequest, AdminAvailabilitySlot, Application, CandidateSlotOffer, Interview, InterviewRound,
    InterviewSlotReservation, JobOpening, SchedulingRequest, new_id, utcnow,
)
from app.domain.states import ADMIN_WAIT_STATES, CANDIDATE_WAIT_STATES, SCHED_TERMINAL, AppState, SchedState
from app.logging_setup import get_logger
from app.scheduling import core
from app.scheduling.core import (
    SchedulingError, active_offer, active_request, app_to, cancel_reminders, candidate_message, candidate_name,
    live, round_tz, sched_event, sched_transition, send_candidate_slot_options, walk,
)
from app.scheduling.parsing import sign_sched_token, token_hash
from app.scheduling.timeutil import fmt_range, local_to_utc, utc_to_local, weekday_key

log = get_logger("scheduling.slots")
Q = SchedState
ACTIVE_RES = ("HELD", "CONFIRMED")
SELECTION_PURPOSE = "CANDIDATE_SELECTION"
NO_SLOTS_TODAY = "No interview slots are available for today. Please select tomorrow's available slots."


class SlotUnavailable(SchedulingError):
    """The requested slot was taken (held/confirmed) by another application in the meantime."""


# ============================================================================== slot definitions
@dataclass(frozen=True)
class SlotDef:
    key: str
    label: str
    start: time
    end: time

    @property
    def minutes(self) -> int:
        return (self.end.hour * 60 + self.end.minute) - (self.start.hour * 60 + self.start.minute)


def _t(v: str) -> time:
    hh, mm = v.strip().split(":")
    return time(int(hh), int(mm))


def _fmt12(t: time) -> str:
    return datetime.combine(date(2000, 1, 1), t).strftime("%I:%M %p").lstrip("0")


def slot_defs(settings) -> list[SlotDef]:
    """Parse ``DEFAULT_INTERVIEW_SLOTS`` ("KEY|Label|HH:MM|HH:MM"); invalid entries are skipped."""
    out: list[SlotDef] = []
    for raw in settings.default_interview_slots or []:
        parts = [p.strip() for p in str(raw).split("|")]
        try:
            if len(parts) == 4:
                d = SlotDef(parts[0].upper(), parts[1], _t(parts[2]), _t(parts[3]))
            elif len(parts) == 3 and "-" in parts[2]:
                a, b = parts[2].split("-", 1)
                d = SlotDef(parts[0].upper(), parts[1], _t(a), _t(b))
            else:
                continue
        except (ValueError, IndexError):
            log.warning("Ignoring invalid DEFAULT_INTERVIEW_SLOTS entry %r", raw)
            continue
        if d.minutes > 0 and all(x.key != d.key for x in out):
            out.append(d)
    return out


def slot_label(d: SlotDef) -> str:
    return f"{d.label} ({_fmt12(d.start)} – {_fmt12(d.end)})"


def resource_key(ctx: AppContext, rnd: InterviewRound) -> str:
    """Which interviews compete for the same slot: everyone (global) or the round coordinator only."""
    if (ctx.settings.slot_booking_scope or "global") == "interviewer" and rnd.coordinator:
        return rnd.coordinator.strip().lower()
    return "global"


def local_today(rnd: InterviewRound, now: datetime | None = None) -> date:
    return utc_to_local(now or utcnow(), round_tz(rnd)).date()


def _parse_day(value: str | date) -> date:
    if isinstance(value, date):
        return value
    try:
        return datetime.strptime(str(value).strip(), "%Y-%m-%d").date()
    except ValueError as e:
        raise SchedulingError(f"invalid date '{value}' (expected YYYY-MM-DD)") from e


# ============================================================================== availability
def _blocking_reservations(s: Session, res_key: str, start: datetime, end: datetime,
                           exclude_request_id: str | None = None) -> list[InterviewSlotReservation]:
    q = select(InterviewSlotReservation).where(
        InterviewSlotReservation.resource_key == res_key,
        InterviewSlotReservation.status.in_(ACTIVE_RES),
        InterviewSlotReservation.start_utc < end, InterviewSlotReservation.end_utc > start)
    if exclude_request_id:
        q = q.where(InterviewSlotReservation.scheduling_request_id != exclude_request_id)
    return list(s.scalars(q).all())


def _blocking_interviews(ctx: AppContext, s: Session, rnd: InterviewRound, start: datetime, end: datetime,
                         exclude_app_id: str | None = None) -> list[Interview]:
    """Confirmed interviews (from any booking path) overlapping the window within the same resource scope."""
    q = select(Interview).where(Interview.status.in_(["SCHEDULED", "BOOKING"]),
                                Interview.start_utc < end, Interview.end_utc > start)
    if exclude_app_id:
        q = q.where(Interview.application_id != exclude_app_id)
    rows = list(s.scalars(q).all())
    if resource_key(ctx, rnd) == "global":
        return rows
    me = resource_key(ctx, rnd)
    out = []
    for iv in rows:
        other = s.get(InterviewRound, iv.interview_round_id)
        if other is not None and (other.coordinator or "").strip().lower() == me:
            out.append(iv)
    return out


def day_slots(ctx: AppContext, s: Session, rnd: InterviewRound, day: str | date, *,
              now: datetime | None = None, for_application_id: str | None = None) -> list[dict]:
    """The default slots of one date with live availability (across all applications)."""
    st = ctx.settings
    d = _parse_day(day)
    tz = round_tz(rnd)
    now = now or utcnow()
    res_key = resource_key(ctx, rnd)
    non_working = (d.isoformat() in (st.holidays or [])) or (weekday_key(d) not in (st.working_days or []))
    out = []
    for sd in slot_defs(st):
        start_utc = local_to_utc(datetime.combine(d, sd.start), tz)
        end_utc = local_to_utc(datetime.combine(d, sd.end), tz)
        status, reason = "AVAILABLE", ""
        if non_working:
            status, reason = "UNAVAILABLE", ("Company holiday" if d.isoformat() in (st.holidays or [])
                                             else f"{d:%A} is not a working day")
        elif start_utc < now + timedelta(minutes=st.default_slot_min_notice_minutes):
            status, reason = "PAST", "This time has already passed"
        else:
            held = _blocking_reservations(s, res_key, start_utc, end_utc)
            mine = [r for r in held if for_application_id and r.application_id == for_application_id]
            if held and not mine:
                status, reason = ("BOOKED" if any(r.status == "CONFIRMED" for r in held) else "HELD",
                                  "Already booked" if any(r.status == "CONFIRMED" for r in held)
                                  else "Reserved by another candidate (awaiting confirmation)")
            elif mine:
                status, reason = "HELD_BY_THIS_CANDIDATE", "Selected by this candidate"
            elif _blocking_interviews(ctx, s, rnd, start_utc, end_utc, exclude_app_id=for_application_id):
                status, reason = "BOOKED", "Already booked"
        out.append({
            "key": sd.key, "label": sd.label, "display": slot_label(sd),
            "start_local": sd.start.strftime("%H:%M"), "end_local": sd.end.strftime("%H:%M"),
            "start_utc": start_utc, "end_utc": end_utc, "duration_minutes": sd.minutes,
            "when": fmt_range(start_utc, end_utc, tz), "available": status == "AVAILABLE",
            "status": status, "reason": reason,
        })
    return out


def next_available_dates(ctx: AppContext, s: Session, rnd: InterviewRound, after: str | date, *,
                         limit: int = 3, now: datetime | None = None,
                         for_application_id: str | None = None) -> list[dict]:
    d = _parse_day(after)
    out: list[dict] = []
    for i in range(1, max(1, ctx.settings.default_slot_search_days) + 1):
        cand = d + timedelta(days=i)
        free = [x for x in day_slots(ctx, s, rnd, cand, now=now, for_application_id=for_application_id)
                if x["available"]]
        if free:
            out.append({"date": cand.isoformat(), "display": f"{cand:%a, %d %b %Y}",
                        "slots": [x["display"] for x in free]})
            if len(out) >= limit:
                break
    return out


def availability(ctx: AppContext, s: Session, rnd: InterviewRound, day: str | date | None = None, *,
                 now: datetime | None = None, for_application_id: str | None = None) -> dict:
    """Payload for the recruiter calendar UI: slots of the date + a message + next available dates."""
    today = local_today(rnd, now)
    d = _parse_day(day) if day else today
    slots = day_slots(ctx, s, rnd, d, now=now, for_application_id=for_application_id)
    any_free = any(x["available"] for x in slots)
    message = ""
    nxt: list[dict] = []
    if not any_free:
        message = (NO_SLOTS_TODAY if d == today else
                   f"No interview slots are available on {d:%a, %d %b %Y}. Please select the next available date.")
        nxt = next_available_dates(ctx, s, rnd, d, now=now, for_application_id=for_application_id)
    return {
        "date": d.isoformat(), "date_display": f"{d:%A, %d %b %Y}", "is_today": d == today,
        "min_date": today.isoformat(), "timezone": rnd.timezone,
        "slots": [{k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in x.items()} for x in slots],
        "any_available": any_free, "message": message, "next_available": nxt,
    }


# ============================================================================== reservations (DB lock)
def _pg_lock(s: Session, res_key: str) -> None:
    if s.get_bind().dialect.name == "postgresql":
        s.execute(text("SELECT pg_advisory_xact_lock(hashtext(:k))"), {"k": f"vtab-slot:{res_key}"})


def hold_slot(ctx: AppContext, s: Session, req: SchedulingRequest, slot: AdminAvailabilitySlot, *,
              actor: str) -> InterviewSlotReservation:
    """Atomically place a HELD reservation; raise SlotUnavailable when any active reservation overlaps."""
    rnd = s.get(InterviewRound, req.interview_round_id)
    res_key = resource_key(ctx, rnd)
    tz = round_tz(rnd)
    local_start = utc_to_local(slot.start_utc, tz)
    key = "CUSTOM"
    for sd in slot_defs(ctx.settings):
        if (slot.source_text or "").startswith(f"DEFAULT:{sd.key}:"):
            key = sd.key
    # the same request may re-select: release its own previous hold first
    release_reservations(s, req_id=req.id, reason="re-selected by candidate", statuses=("HELD",))
    _pg_lock(s, res_key)
    if _blocking_interviews(ctx, s, rnd, slot.start_utc, slot.end_utc, exclude_app_id=req.application_id):
        raise SlotUnavailable("that interview slot has already been booked")
    rid = new_id("RSV")
    now = utcnow()
    params = {"id": rid, "rk": res_key, "sd": local_start.date().isoformat(), "sk": key,
              "st": slot.start_utc, "en": slot.end_utc, "tz": rnd.timezone, "app": req.application_id,
              "req": req.id, "slot": slot.id, "by": (actor or "")[:320], "now": now}
    sql = text(
        "INSERT INTO interview_slot_reservations (id, resource_key, slot_date, slot_key, start_utc, end_utc, "
        "timezone, application_id, scheduling_request_id, admin_slot_id, status, held_by, created_at, updated_at) "
        "SELECT :id, :rk, :sd, :sk, :st, :en, :tz, :app, :req, :slot, 'HELD', :by, :now, :now "
        "WHERE NOT EXISTS (SELECT 1 FROM interview_slot_reservations r WHERE r.resource_key = :rk "
        "AND r.status IN ('HELD','CONFIRMED') AND r.start_utc < :en AND r.end_utc > :st)"
    ).bindparams(
        bindparam("id", type_=String(64)),
        bindparam("rk", type_=String(320)),
        bindparam("sd", type_=String(10)),
        bindparam("sk", type_=String(32)),
        bindparam("st", type_=DateTime()),
        bindparam("en", type_=DateTime()),
        bindparam("tz", type_=String(64)),
        bindparam("app", type_=String(64)),
        bindparam("req", type_=String(64)),
        bindparam("slot", type_=String(64)),
        bindparam("by", type_=String(320)),
        bindparam("now", type_=DateTime()),
    )  # explicit types prevent PostgreSQL AmbiguousParameter (text vs varchar) on reused :rk / :st / :en
    try:
        if s.get_bind().dialect.name == "postgresql":
            with s.begin_nested():  # savepoint: a lost race must not poison the caller's transaction
                inserted = s.execute(sql, params).rowcount
        else:  # SQLite serialises writers, so the single INSERT ... WHERE NOT EXISTS statement is atomic
            inserted = s.execute(sql, params).rowcount
    except IntegrityError as e:  # partial unique index: a concurrent hold won the race
        raise SlotUnavailable("that interview slot was just taken by another candidate") from e
    if inserted != 1:
        raise SlotUnavailable("that interview slot is no longer available")
    s.flush()
    return s.get(InterviewSlotReservation, rid)


def release_reservations(s: Session, *, req_id: str | None = None, interview_id: str | None = None,
                         reason: str, statuses: tuple[str, ...] = ACTIVE_RES, unbooked_confirmed: bool = False) -> int:
    """Release reservations; ``unbooked_confirmed`` also frees CONFIRMED rows whose booking never completed."""
    status_cond = InterviewSlotReservation.status.in_(statuses)
    if unbooked_confirmed:
        status_cond = status_cond | and_(InterviewSlotReservation.status == "CONFIRMED",
                                         InterviewSlotReservation.interview_id.is_(None))
    conds = [status_cond]
    if req_id:
        conds.append(InterviewSlotReservation.scheduling_request_id == req_id)
    if interview_id:
        conds.append(InterviewSlotReservation.interview_id == interview_id)
    if len(conds) == 1:
        return 0
    return s.execute(update(InterviewSlotReservation).where(and_(*conds))
                     .values(status="RELEASED", released_reason=reason[:500], updated_at=utcnow())).rowcount


def held_reservation(s: Session, req_id: str) -> InterviewSlotReservation | None:
    return s.scalar(select(InterviewSlotReservation).where(
        InterviewSlotReservation.scheduling_request_id == req_id,
        InterviewSlotReservation.status.in_(ACTIVE_RES)).order_by(InterviewSlotReservation.created_at.desc()))


# ============================================================================== recruiter: send slots
def ensure_request(ctx: AppContext, s: Session, app: Application) -> SchedulingRequest:
    """Active scheduling request of the application; a new one (no admin email) when none is open."""
    req = active_request(s, app.id)
    if req is not None:
        return req
    job = s.get(JobOpening, app.job_id) if app.job_id else None
    if job is None:
        raise SchedulingError("application has no job opening")
    if app.state not in (AppState.SHORTLISTED_AWAITING_SCHEDULING.value, AppState.SCHEDULING_IN_PROGRESS.value,
                         AppState.SCHEDULING_ON_HOLD.value, AppState.INTERVIEW_SCHEDULED.value):
        raise SchedulingError(f"application is {app.state}; interview slots can only be sent to shortlisted candidates")
    rnd = s.scalar(select(InterviewRound).where(InterviewRound.application_id == app.id,
                                                InterviewRound.status.in_(["PENDING", "SCHEDULING", "ON_HOLD"]))
                   .order_by(InterviewRound.round_order))
    if rnd is None:
        cfgs = core._round_configs(ctx, job)
        done = {r.round_key for r in s.scalars(select(InterviewRound).where(
            InterviewRound.application_id == app.id, InterviewRound.status.in_(["SCHEDULED", "CLOSED"])))}
        cfgs = [c for c in cfgs if c["key"] not in done][:1]
        if not cfgs or not cfgs[0]["coordinator"]:
            raise SchedulingError("no interview round / authorized interviewer is configured for this job")
        rnd = core.ensure_round(ctx, s, app, job, cfgs[0])
    prior = s.scalar(select(SchedulingRequest.id).where(SchedulingRequest.interview_round_id == rnd.id).limit(1))
    req = core.create_scheduling_request(ctx, s, app, rnd, kind="REBOOK" if prior else "INITIAL",
                                         reason="recruiter sent default interview slots")
    walk(s, req, Q.ADMIN_AVAILABILITY_REQUESTED, reason="recruiter picking a date in the dashboard")
    return req


def _to_admin_received(s: Session, req: SchedulingRequest, reason: str) -> None:
    cur = SchedState(req.status)
    if cur == Q.SCHEDULING_REQUEST_CREATED:
        walk(s, req, Q.ADMIN_AVAILABILITY_REQUESTED, reason=reason)
    elif cur == Q.RESCHEDULE_PREFERENCE_CAPTURED:
        walk(s, req, Q.RESCHEDULE_ADMIN_AVAILABILITY_REQUESTED, Q.AWAITING_ADMIN_AVAILABILITY, reason=reason)
    elif cur in (Q.SCHEDULING_ON_HOLD, Q.NO_RESPONSE_ESCALATED):
        walk(s, req, Q.ADMIN_AVAILABILITY_REQUESTED, reason=reason)
    if SchedState(req.status) in ADMIN_WAIT_STATES and SchedState(req.status) != Q.ADMIN_AVAILABILITY_RECEIVED:
        sched_transition(s, req, Q.ADMIN_AVAILABILITY_RECEIVED, reason=reason)


def send_default_slots(ctx: AppContext, s: Session, req: SchedulingRequest, day: str | date, keys: list[str] | None,
                       *, actor: str, aar: AdminAvailabilityRequest | None = None) -> CandidateSlotOffer:
    """One-click "Send Interview Slots": offer the still-available default slots of ``day`` to the candidate."""
    status = SchedState(req.status)
    if status in SCHED_TERMINAL or status not in (ADMIN_WAIT_STATES | CANDIDATE_WAIT_STATES |
                                                   {Q.SCHEDULING_REQUEST_CREATED, Q.ADMIN_SLOTS_APPROVED,
                                                    Q.SCHEDULING_ON_HOLD, Q.NO_RESPONSE_ESCALATED}):
        raise SchedulingError(f"slots cannot be sent while the scheduling request is {req.status}")
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    d = _parse_day(day)
    slots = day_slots(ctx, s, rnd, d, for_application_id=app.id)
    wanted = [k.strip().upper() for k in (keys or []) if k and k.strip()]
    chosen = [x for x in slots if x["available"] and (not wanted or x["key"] in wanted)]
    missing = [k for k in wanted if k not in {x["key"] for x in chosen}]
    if missing:
        bad = {x["key"]: x["reason"] for x in slots}
        raise SlotUnavailable("; ".join(f"{k}: {bad.get(k, 'unknown slot')}" for k in missing))
    if not chosen:
        raise SlotUnavailable(NO_SLOTS_TODAY if d == local_today(rnd) else
                              f"No interview slots are available on {d:%a, %d %b %Y}.")
    # responding on behalf of every open availability request (email link or dashboard)
    open_aars = [aar] if aar is not None else list(s.scalars(select(AdminAvailabilityRequest).where(
        AdminAvailabilityRequest.scheduling_request_id == req.id,
        AdminAvailabilityRequest.status.in_(["PENDING", "CLARIFICATION_REQUESTED"]))).all())
    for a in open_aars:
        a.status, a.responded_at = "RESPONDED", utcnow()
        a.response_summary = f"default slots {d.isoformat()}: {', '.join(x['key'] for x in chosen)}"
        cancel_reminders(s, target_id=a.id)
    # a fresh date replaces the current offer: release its slots so they are not double-offered
    prev = active_offer(s, req)
    if prev is not None:
        for o in prev.options:
            sl = s.get(AdminAvailabilitySlot, o["slot_id"])
            if sl is not None and sl.status in ("OFFERED", "APPROVED"):
                sl.status = "RELEASED"
    _to_admin_received(s, req, f"recruiter picked {d.isoformat()} ({len(chosen)} default slot(s))")
    approver = (actor if actor in ctx.settings.scheduling_admins else (rnd.coordinator or actor)) or "recruiter"
    admin_request_id = open_aars[0].id if open_aars else "DASHBOARD"
    ids = []
    for x in chosen:
        row = AdminAvailabilitySlot(id=new_id("SLT"), scheduling_request_id=req.id, admin_request_id=admin_request_id,
                                    application_id=app.id, start_utc=x["start_utc"], end_utc=x["end_utc"],
                                    timezone=rnd.timezone, source_text=f"DEFAULT:{x['key']}:{d.isoformat()}",
                                    status="APPROVED", approved_by=approver, approved_at=utcnow())
        s.add(row)
        ids.append(row.id)
    s.flush()
    revised = req.kind != "INITIAL" or prev is not None
    intro = (f"Please confirm whether you are available for an interview on {d:%A, %d %B %Y}. "
             "Open the scheduling link and choose \"Yes, I'm Available\" with your preferred slot, "
             "or \"No, I'm Not Available\".")
    offer = send_candidate_slot_options(ctx, s, req, ids, intro=intro, revised=revised)
    sched_event(s, app.id, "DEFAULT_SLOTS_SENT", req=req, actor=actor,
                payload={"date": d.isoformat(), "slots": [x["key"] for x in chosen], "offer": offer.id})
    return offer


# ============================================================================== candidate: yes / no
def candidate_selects_slot(ctx: AppContext, s: Session, req: SchedulingRequest, offer: CandidateSlotOffer,
                           slot: AdminAvailabilitySlot, *, actor: str, via: str = "web",
                           notify: bool = True) -> InterviewSlotReservation:
    """Candidate said "Yes, I'm available": HOLD the slot. With ``notify`` the recruiter is asked to confirm
    (manual mode); the auto-confirm path passes ``notify=False`` and books right away."""
    app = s.get(Application, req.application_id)
    claimed = s.execute(update(AdminAvailabilitySlot).where(
        AdminAvailabilitySlot.id == slot.id, AdminAvailabilitySlot.status.in_(["OFFERED", "APPROVED"]),
        AdminAvailabilitySlot.approved_by.is_not(None)).values(status="BOOKING")).rowcount
    if claimed != 1:
        raise SlotUnavailable("that interview slot is no longer available")
    try:
        res = hold_slot(ctx, s, req, slot, actor=actor)
    except SlotUnavailable:
        slot.status = "UNAVAILABLE"
        sched_event(s, app.id, "SLOT_HOLD_CONFLICT", req=req, actor=actor, payload={"slot": slot.id})
        raise
    offer.status, offer.selected_slot_id = "ACCEPTED", slot.id
    offer.response_kind, offer.responded_at = "ACCEPT_SLOT", utcnow()
    for o in offer.options:
        if o["slot_id"] != slot.id:
            other = s.get(AdminAvailabilitySlot, o["slot_id"])
            if other is not None and other.status == "OFFERED":
                other.status = "RELEASED"
    cancel_reminders(s, req_id=req.id)
    sched_transition(s, req, Q.CANDIDATE_ACCEPTED, reason=f"candidate available for preferred slot ({via}); "
                     + ("awaiting recruiter confirmation" if notify else "auto-confirming"), actor=actor, payload={"slot": slot.id, "offer": offer.id,
                                                                              "reservation": res.id})
    sched_event(s, app.id, "CANDIDATE_SLOT_HELD", req=req, actor=actor,
                payload={"slot": slot.id, "reservation": res.id, "via": via})
    if notify:
        notify_recruiter_selection(ctx, s, req, slot, res)
        live("Candidate Available", f"preferred slot {fmt_range(slot.start_utc, slot.end_utc, round_tz(s.get(InterviewRound, req.interview_round_id)))}"
             " held - awaiting recruiter confirmation", app=app, cand=candidate_name(s, app), level="SUCCESS")
    return res


@dataclass
class AcceptOutcome:
    """Result of a candidate "Yes": ``interview`` is set when the booking was confirmed automatically."""
    reservation_id: str
    interview: Interview | None
    auto_confirmed: bool
    fallback_reason: str = ""


def candidate_accepts_slot(ctx: AppContext, s: Session, req: SchedulingRequest, offer: CandidateSlotOffer,
                           slot: AdminAvailabilitySlot, *, actor: str, via: str = "web") -> AcceptOutcome:
    """Candidate "Yes" (web or email). Auto-confirm mode locks + books immediately; manual mode only holds.

    Raises ``SlotUnavailable`` when the slot was taken by another candidate (nothing is changed then).
    """
    auto = bool(getattr(ctx.settings, "scheduling_auto_confirm", True))
    res = candidate_selects_slot(ctx, s, req, offer, slot, actor=actor, via=via, notify=not auto)
    if not auto:
        return AcceptOutcome(res.id, None, False)
    res_id, req_id, slot_id, app_id = res.id, req.id, slot.id, req.application_id
    sched_event(s, app_id, "CANDIDATE_SLOT_AUTO_CONFIRMING", req=req, actor=actor,
                payload={"slot": slot_id, "reservation": res_id, "via": via})
    try:
        iv = confirm_interview(ctx, s, req, actor=f"auto-confirm:{actor or 'candidate'}")
    except SchedulingError as exc:
        # The hold is preserved by confirm_interview(); hand the slot to the recruiter for a manual confirm.
        log.warning("Auto-confirm failed for %s, falling back to recruiter confirmation: %s", req_id, exc)
        req = s.get(SchedulingRequest, req_id)
        res = s.get(InterviewSlotReservation, res_id)
        slot = s.get(AdminAvailabilitySlot, slot_id)
        app = s.get(Application, app_id)
        sched_event(s, app_id, "AUTO_CONFIRM_FALLBACK", req=req, payload={"reservation": res_id,
                                                                          "error": str(exc)[:300]})
        if res is not None and res.status == "HELD":
            notify_recruiter_selection(ctx, s, req, slot, res)
        live("Auto-Confirm Pending", f"slot held; recruiter confirmation needed ({str(exc)[:80]})", app=app,
             cand=candidate_name(s, app), level="WARNING")
        return AcceptOutcome(res_id, None, False, fallback_reason=str(exc))
    return AcceptOutcome(res_id, iv, True)


def notify_recruiter_selection(ctx: AppContext, s: Session, req: SchedulingRequest, slot: AdminAvailabilitySlot,
                               res: InterviewSlotReservation) -> str | None:
    """Email the round coordinator a signed Confirm / Decline link for the candidate's preferred slot."""
    st = ctx.settings
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    job = s.get(JobOpening, app.job_id)
    admin = (rnd.coordinator or req.assigned_admin or "").lower()
    if admin not in st.scheduling_admins:
        log.warning("No authorized coordinator to confirm %s; dashboard confirmation only", req.id)
        return None
    for old in s.scalars(select(AdminAvailabilityRequest).where(
            AdminAvailabilityRequest.scheduling_request_id == req.id,
            AdminAvailabilityRequest.purpose == SELECTION_PURPOSE,
            AdminAvailabilityRequest.status == "PENDING")):
        old.status = "SUPERSEDED"
    aar_id = new_id("AAR")
    expires = max(slot.start_utc, utcnow() + timedelta(hours=24))
    token = sign_sched_token(st.approval_secret, aar_id, expires)
    s.add(AdminAvailabilityRequest(id=aar_id, scheduling_request_id=req.id, application_id=app.id,
                                   admin_email=admin, token_hash=token_hash(token), purpose=SELECTION_PURPOSE,
                                   expires_at=expires))
    s.flush()
    base = st.app_base_url.rstrip("/")
    enqueue_email(s, ctx, template_key="sched_admin_candidate_selected", to_addr=admin, category="SCHEDULING_ADMIN",
                  idempotency_key=f"selected:{res.id}", application=app, scheduling_request_id=req.id, variables={
                      "candidate_name": candidate_name(s, app), "candidate_email": app.reply_to_addr or "",
                      "job_title": job.title if job else "-", "round_name": rnd.name,
                      "when": fmt_range(slot.start_utc, slot.end_utc, round_tz(rnd)),
                      "confirm_url": f"{base}/scheduling/admin/confirm?token={token}",
                      "dashboard_url": f"{base}/dashboard/{app.id}#interview-scheduling",
                      "application_ref": app.id, "request_ref": req.id, "token": token})
    return token


def candidate_not_available(ctx: AppContext, s: Session, req: SchedulingRequest, offer: CandidateSlotOffer, *,
                            actor: str, reason: str = "") -> SchedulingRequest:
    """Candidate said "No, I'm not available": notify the recruiter and open a fresh request for a new date."""
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    note = (reason or "").strip() or "The candidate is not available for the offered interview slots."
    offer.status, offer.response_kind, offer.responded_at = "RESCHEDULE_REQUESTED", "NOT_AVAILABLE", utcnow()
    for o in offer.options:
        sl = s.get(AdminAvailabilitySlot, o["slot_id"])
        if sl is not None and sl.status in ("OFFERED", "APPROVED"):
            sl.status = "RELEASED"
    # free any slot lock still held for this request so other candidates can take it immediately
    release_reservations(s, req_id=req.id, reason="candidate not available", statuses=("HELD",))
    cancel_reminders(s, req_id=req.id)
    sched_transition(s, req, Q.CANDIDATE_RESCHEDULE_REQUESTED, reason="candidate not available for offered slots",
                     actor=actor)
    sched_event(s, app.id, "CANDIDATE_NOT_AVAILABLE", req=req, actor=actor, payload={"reason": note[:500]})
    pref = {"raw": note, "summary": note[:120], "date": "", "time": "", "tz": rnd.timezone}
    new_req = core.create_scheduling_request(ctx, s, app, rnd, kind="RESCHEDULE", parent=req, preference=pref,
                                             reason="candidate not available - recruiter to pick another date")
    core.request_admin_availability(ctx, s, new_req, heading="Candidate is NOT available - please pick another date",
                                    extra=f"Candidate response: \"{note[:400]}\"")
    live("Candidate Not Available", note[:120], app=app, cand=candidate_name(s, app), level="WARNING")
    return new_req


# ============================================================================== recruiter: confirm / decline
def pending_selection(s: Session, app_id: str) -> dict | None:
    """The candidate's preferred slot awaiting the recruiter's confirmation (for the dashboard)."""
    req = s.scalar(select(SchedulingRequest).where(SchedulingRequest.application_id == app_id,
                                                   SchedulingRequest.status == Q.CANDIDATE_ACCEPTED.value)
                   .order_by(SchedulingRequest.created_at.desc()))
    if req is None:
        return None
    res = held_reservation(s, req.id)
    if res is None or res.status != "HELD":
        return None
    rnd = s.get(InterviewRound, req.interview_round_id)
    slot = s.get(AdminAvailabilitySlot, res.admin_slot_id) if res.admin_slot_id else None
    return {"request_id": req.id, "reservation_id": res.id, "slot_key": res.slot_key,
            "when": fmt_range(res.start_utc, res.end_utc, round_tz(rnd)), "slot_id": slot.id if slot else None,
            "held_at": res.created_at}


def _selection_parts(s: Session, req: SchedulingRequest):
    if SchedState(req.status) != Q.CANDIDATE_ACCEPTED:
        raise SchedulingError(f"no candidate selection is awaiting confirmation (request is {req.status})")
    res = held_reservation(s, req.id)
    if res is None or res.status != "HELD":
        raise SchedulingError("the candidate's slot hold is no longer active")
    slot = s.get(AdminAvailabilitySlot, res.admin_slot_id) if res.admin_slot_id else None
    if slot is None:
        raise SchedulingError("the selected slot could not be found")
    return res, slot


def confirm_interview(ctx: AppContext, s: Session, req: SchedulingRequest, *, actor: str) -> Interview | None:
    """Recruiter "Confirm Interview": reserve permanently, create Interview + InterviewSession, send emails."""
    from app.scheduling.agent import CalendarRetry, _book
    from app.services.workflow import ConcurrentModification

    # Idempotency guard: if already confirmed & booked, return existing Interview without duplicating emails.
    if SchedState(req.status) in (Q.INVITATION_PENDING, Q.INTERVIEW_SCHEDULED):
        existing_iv = s.scalar(select(Interview).where(Interview.scheduling_request_id == req.id,
                                                        Interview.status == "SCHEDULED"))
        if existing_iv is not None:
            return existing_iv

    res, slot = _selection_parts(s, req)
    rnd = s.get(InterviewRound, req.interview_round_id)
    _pg_lock(s, res.resource_key)
    clash = s.scalar(select(InterviewSlotReservation).where(
        InterviewSlotReservation.resource_key == res.resource_key, InterviewSlotReservation.id != res.id,
        InterviewSlotReservation.status == "CONFIRMED", InterviewSlotReservation.start_utc < res.end_utc,
        InterviewSlotReservation.end_utc > res.start_utc).with_for_update())
    if clash is not None or _blocking_interviews(ctx, s, rnd, res.start_utc, res.end_utc,
                                                 exclude_app_id=req.application_id):
        raise SlotUnavailable("this slot has been booked for another interview; please decline and pick another date")
    res.status, res.confirmed_by, res.confirmed_at = "CONFIRMED", (actor or "")[:320], utcnow()
    for a in s.scalars(select(AdminAvailabilityRequest).where(
            AdminAvailabilityRequest.scheduling_request_id == req.id,
            AdminAvailabilityRequest.purpose == SELECTION_PURPOSE, AdminAvailabilityRequest.status == "PENDING")):
        a.status, a.responded_at, a.response_summary = "RESPONDED", utcnow(), "interview confirmed"
    sched_event(s, req.application_id, "RECRUITER_CONFIRMED_INTERVIEW", req=req, actor=actor,
                payload={"reservation": res.id, "slot": slot.id})
    s.flush()
    try:
        _book(ctx, s, req, slot)
    except CalendarRetry as exc:
        log.warning("Calendar retry during confirm_interview for %s: %s", req.id, exc)
        _restore_hold(s, res.id, req.id)
        raise SchedulingError(
            "Calendar service is temporarily unavailable; the slot hold is preserved so you can retry."
        ) from exc
    except ConcurrentModification as exc:
        _restore_hold(s, res.id, req.id)
        raise SchedulingError("Another booking is already in progress for this interview round.") from exc
    except Exception as exc:
        log.exception("Unexpected error during confirm_interview for %s: %s", req.id, exc)
        _restore_hold(s, res.id, req.id)
        raise SchedulingError(f"Could not complete interview confirmation: {exc}") from exc

    iv = s.scalar(select(Interview).where(Interview.scheduling_request_id == req.id,
                                          Interview.slot_id == slot.id))
    if iv is None:
        _restore_hold(s, res.id, req.id)
        raise SchedulingError(
            f"Interview booking could not be finalized (request status: {req.status}); please check calendar settings and retry."
        )
    res.interview_id = iv.id
    return iv


def _restore_hold(s: Session, res_id: str, req_id: str) -> None:
    """Keep the slot HELD and request PENDING when booking fails partway after _book()'s early commit."""
    s.execute(update(InterviewSlotReservation).where(
        InterviewSlotReservation.id == res_id, InterviewSlotReservation.interview_id.is_(None),
    ).values(status="HELD", confirmed_by=None, confirmed_at=None, updated_at=utcnow()))
    s.execute(update(AdminAvailabilityRequest).where(
        AdminAvailabilityRequest.scheduling_request_id == req_id,
        AdminAvailabilityRequest.purpose == SELECTION_PURPOSE,
        AdminAvailabilityRequest.status == "RESPONDED",
    ).values(status="PENDING", responded_at=None, response_summary=None))
    s.commit()


def decline_selection(ctx: AppContext, s: Session, req: SchedulingRequest, *, actor: str,
                      reason: str = "") -> SchedulingRequest:
    """Recruiter declines the candidate's preferred slot: release the hold and ask for a fresh date."""
    res, slot = _selection_parts(s, req)
    app = s.get(Application, req.application_id)
    rnd = s.get(InterviewRound, req.interview_round_id)
    note = (reason or "").strip() or "The recruiter will share new interview slots."
    res.status, res.released_reason = "RELEASED", f"declined by recruiter: {note}"[:500]
    slot.status = "RELEASED"
    for a in s.scalars(select(AdminAvailabilityRequest).where(
            AdminAvailabilityRequest.scheduling_request_id == req.id,
            AdminAvailabilityRequest.purpose == SELECTION_PURPOSE, AdminAvailabilityRequest.status == "PENDING")):
        a.status, a.responded_at, a.response_summary = "DECLINED", utcnow(), note[:500]
    core.close_scheduling_request(ctx, s, req, target=Q.SCHEDULING_CLOSED, reason=f"recruiter declined: {note}",
                                  actor=actor)
    new_req = core.create_scheduling_request(ctx, s, app, rnd, kind="REBOOK", parent=req,
                                             reason="recruiter declined the candidate's slot - pick another date")
    walk(s, new_req, Q.ADMIN_AVAILABILITY_REQUESTED, Q.AWAITING_ADMIN_AVAILABILITY,
         reason="recruiter to pick another date")
    candidate_message(ctx, s, app, "Thank you for confirming your availability. Unfortunately the selected interview "
                      f"slot can no longer be held. {note} You will receive new interview slots shortly.",
                      key=f"declined:{res.id}", req=new_req)
    sched_event(s, app.id, "RECRUITER_DECLINED_SELECTION", req=new_req, actor=actor,
                payload={"reservation": res.id, "reason": note[:300]})
    live("Recruiter Declined Slot", note[:120], app=app, cand=candidate_name(s, app), level="WARNING")
    return new_req
