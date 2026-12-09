"""Interview Workflow Improvements - Phase 1: automated daily slots, cross-application locking and the
candidate Yes/No + recruiter "Confirm Interview" flow."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.db.models import (
    AdminAvailabilitySlot, CandidateSlotOffer, Interview, InterviewRound, InterviewSlotReservation, SchedulingRequest,
    new_id,
)
from app.domain.states import SchedState
from app.scheduling import default_slots as ds
from app.web import create_app

ADMIN = "vitabsquare@gmail.com"


def _weekday(days_ahead: int) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


@pytest.fixture
def h(make_harness):
    return make_harness(recruitment_mailbox=ADMIN, approver_allowlist=[ADMIN], scheduling_admin_allowlist=[ADMIN],
                        scheduling_enabled=True, scheduling_recruiter_confirmation=True)


def _apply(h, email: str, name: str):
    h.apply(sender=email, sender_name=name, subject="Application - Data Analyst", body="Applying for Data Analyst.")
    h.run()
    return h.app()


def _admin_token(h, app_id: str) -> str:
    mails = [m for m in h.outbox("sched_admin_availability", to=ADMIN) if m.application_id == app_id]
    m = re.search(r"/scheduling/admin\?token=([^\"&\s<]+)", mails[-1].body_html)
    return m.group(1)


def _offer_token(h, to: str) -> str:
    m = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)", h.outbox("sched_candidate_offer", to=to)[-1].body_html)
    return m.group(1)


def _client(h) -> TestClient:
    return TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))


def _send(client, token, day, keys=("MORNING", "AFTERNOON")):
    return client.post("/scheduling/admin", data={"token": token, "mode": "default_slots", "slot_date": day,
                                                  "slot_keys": list(keys)})


def _req(h, app_id) -> SchedulingRequest:
    with h.ctx.db.session() as s:
        return s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app_id)
                         .order_by(SchedulingRequest.created_at.desc())).first()


def _reservations(h):
    with h.ctx.db.session() as s:
        return s.scalars(select(InterviewSlotReservation).order_by(InterviewSlotReservation.created_at)).all()


# ----------------------------------------------------------------------------------------------- unit level
def test_default_slot_definitions_and_today_message(h):
    defs = ds.slot_defs(h.settings)
    assert [(d.key, d.start.strftime("%H:%M"), d.end.strftime("%H:%M")) for d in defs] == [
        ("MORNING", "11:00", "13:00"), ("AFTERNOON", "15:30", "17:00")]
    app = _apply(h, "a1@example.org", "Asha One")
    # deterministic "today": Monday 2030-01-07 08:00 IST
    now = datetime(2030, 1, 7, 2, 30)
    with h.ctx.db.session() as s:
        rnd = s.scalar(select(InterviewRound).where(InterviewRound.application_id == app.id))
        av = ds.availability(h.ctx, s, rnd, None, now=now)
        assert av["date"] == "2030-01-07" and av["is_today"] and av["any_available"]
        assert [x["key"] for x in av["slots"] if x["available"]] == ["MORNING", "AFTERNOON"]
        # book both slots of "today" for other applications -> spec message + next available dates
        for sl in ds.day_slots(h.ctx, s, rnd, "2030-01-07", now=now):
            s.add(InterviewSlotReservation(id=new_id("RSV"), resource_key="global", slot_date="2030-01-07",
                                           slot_key=sl["key"], start_utc=sl["start_utc"], end_utc=sl["end_utc"],
                                           timezone="Asia/Kolkata", application_id="APP-OTHER",
                                           scheduling_request_id="SRQ-OTHER", status="CONFIRMED"))
        s.flush()
        av = ds.availability(h.ctx, s, rnd, None, now=now)
        assert not av["any_available"]
        assert av["message"] == ("No interview slots are available for today. "
                                 "Please select tomorrow's available slots.")
        assert av["next_available"][0]["date"] == "2030-01-08"
        # weekend is never selectable
        sat = ds.day_slots(h.ctx, s, rnd, "2030-01-12", now=now)
        assert all(not x["available"] for x in sat)


def test_database_unique_index_blocks_double_booking(h):
    with h.ctx.db.session() as s:
        start = datetime(2030, 1, 8, 5, 30)
        for i in range(2):
            s.add(InterviewSlotReservation(id=f"RSV-T-{i}", resource_key="global", slot_date="2030-01-08",
                                           slot_key="MORNING", start_utc=start, end_utc=start + timedelta(hours=2),
                                           timezone="Asia/Kolkata", application_id=f"APP-{i}",
                                           scheduling_request_id=f"SRQ-{i}", status="HELD"))
        with pytest.raises(IntegrityError):
            s.flush()
        s.rollback()
    # a RELEASED row does not block a new active hold of the same slot
    with h.ctx.db.session() as s:
        start = datetime(2030, 1, 8, 5, 30)
        s.add(InterviewSlotReservation(id="RSV-R-0", resource_key="global", slot_date="2030-01-08", slot_key="MORNING",
                                       start_utc=start, end_utc=start + timedelta(hours=2), timezone="Asia/Kolkata",
                                       application_id="APP-0", scheduling_request_id="SRQ-0", status="RELEASED"))
        s.add(InterviewSlotReservation(id="RSV-R-1", resource_key="global", slot_date="2030-01-08", slot_key="MORNING",
                                       start_utc=start, end_utc=start + timedelta(hours=2), timezone="Asia/Kolkata",
                                       application_id="APP-1", scheduling_request_id="SRQ-1", status="HELD"))
        s.flush()


# ----------------------------------------------------------------------------------------------- end-to-end
def test_slots_yes_flow_hold_then_recruiter_confirm_and_cross_candidate_locking(h):
    client = _client(h)
    day = _weekday(3)
    app_a = _apply(h, "cand.a@example.org", "Asha Kumar")
    tok_a = _admin_token(h, app_a.id)

    page = client.get(f"/scheduling/admin?token={tok_a}")
    assert page.status_code == 200
    assert "Send Interview Slots" in page.text and 'type="date"' in page.text
    assert "Morning (11:00 AM – 1:00 PM)" in page.text and "Afternoon (3:30 PM – 5:00 PM)" in page.text
    js = client.get(f"/scheduling/admin/slots?token={tok_a}&date={day}").json()
    assert [x["key"] for x in js["slots"] if x["available"]] == ["MORNING", "AFTERNOON"]
    assert client.get(f"/scheduling/admin/slots?token=bad&date={day}").status_code == 403

    r = _send(client, tok_a, day)
    assert r.status_code == 200 and "have been sent to" in r.text
    assert _req(h, app_a.id).status == SchedState.AWAITING_CANDIDATE_RESPONSE.value

    # Candidate A: Yes, I'm available -> Morning (HELD, not booked)
    ctok_a = _offer_token(h, "cand.a@example.org")
    cp = client.get(f"/scheduling/candidate?token={ctok_a}")
    assert "Yes, I&#39;m Available" in cp.text or "Yes, I'm Available" in cp.text
    assert "Not Available" in cp.text and "Morning Slot" in cp.text
    r = client.post("/scheduling/candidate", data={"token": ctok_a, "selection": "option_1"})
    assert r.status_code == 200 and "sent to the recruiter" in r.text
    assert _req(h, app_a.id).status == SchedState.CANDIDATE_ACCEPTED.value
    with h.ctx.db.session() as s:
        assert s.scalar(select(Interview).where(Interview.application_id == app_a.id)) is None
    res = _reservations(h)
    assert [(x.status, x.slot_key, x.application_id) for x in res] == [("HELD", "MORNING", app_a.id)]
    sel_mail = h.outbox("sched_admin_candidate_selected", to=ADMIN)
    assert len(sel_mail) == 1 and "Confirm" in sel_mail[0].body_html

    # Candidate B sees only the Afternoon slot for that date
    app_b = _apply(h, "cand.b@example.org", "Bala Murali")
    tok_b = _admin_token(h, app_b.id)
    js_b = client.get(f"/scheduling/admin/slots?token={tok_b}&date={day}").json()
    assert {x["key"]: x["available"] for x in js_b["slots"]} == {"MORNING": False, "AFTERNOON": True}
    bad = _send(client, tok_b, day, keys=("MORNING",))
    assert bad.status_code == 400

    # Recruiter confirms via the emailed link -> Interview + confirmation emails
    conf_tok = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)", sel_mail[0].body_html).group(1)
    cpage = client.get(f"/scheduling/admin/confirm?token={conf_tok}")
    assert cpage.status_code == 200 and "Confirm Interview" in cpage.text
    done = client.post("/scheduling/admin/confirm", data={"token": conf_tok, "action": "confirm"})
    assert done.status_code == 200 and "Interview confirmed" in done.text
    with h.ctx.db.session() as s:
        iv = s.scalar(select(Interview).where(Interview.application_id == app_a.id))
        assert iv is not None and iv.status == "SCHEDULED"
        rsv = s.scalar(select(InterviewSlotReservation).where(InterviewSlotReservation.application_id == app_a.id))
        assert rsv.status == "CONFIRMED" and rsv.interview_id == iv.id
    assert h.outbox("sched_candidate_confirmation", to="cand.a@example.org")
    assert h.outbox("sched_interviewer_confirmation", to=ADMIN)
    # replay is refused
    assert client.post("/scheduling/admin/confirm", data={"token": conf_tok, "action": "confirm"}).status_code == 409

    js_b = client.get(f"/scheduling/admin/slots?token={tok_b}&date={day}").json()
    morning = next(x for x in js_b["slots"] if x["key"] == "MORNING")
    assert morning["status"] == "BOOKED" and not morning["available"]

    # B books the afternoon; then the whole date is full and the next date is suggested
    assert _send(client, tok_b, day, keys=("AFTERNOON",)).status_code == 200
    ctok_b = _offer_token(h, "cand.b@example.org")
    assert "sent to the recruiter" in client.post("/scheduling/candidate",
                                                  data={"token": ctok_b, "selection": "option_1"}).text
    app_c = _apply(h, "cand.c@example.org", "Chitra Devi")
    tok_c = _admin_token(h, app_c.id)
    js_c = client.get(f"/scheduling/admin/slots?token={tok_c}&date={day}").json()
    assert not js_c["any_available"] and "No interview slots are available" in js_c["message"]
    assert js_c["next_available"] and js_c["next_available"][0]["date"] > day


def test_hold_conflict_is_rejected_atomically(h):
    client = _client(h)
    day = _weekday(4)
    app_a = _apply(h, "x.a@example.org", "Xavier Ant")
    app_b = _apply(h, "x.b@example.org", "Yamini Bee")
    # both candidates are offered the same Morning slot (sent before either answered)
    assert _send(client, _admin_token(h, app_a.id), day, keys=("MORNING",)).status_code == 200
    assert _send(client, _admin_token(h, app_b.id), day, keys=("MORNING",)).status_code == 200
    ok = client.post("/scheduling/candidate", data={"token": _offer_token(h, "x.a@example.org"),
                                                    "selection": "option_1"})
    assert "sent to the recruiter" in ok.text
    clash = client.post("/scheduling/candidate", data={"token": _offer_token(h, "x.b@example.org"),
                                                       "selection": "option_1"})
    assert clash.status_code == 400 and "just booked for another interview" in clash.text
    assert [x.application_id for x in _reservations(h) if x.status == "HELD"] == [app_a.id]
    # direct service call is refused as well
    with h.ctx.db.session() as s:
        req_b = s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app_b.id)).first()
        slot_b = s.scalars(select(AdminAvailabilitySlot).where(AdminAvailabilitySlot.application_id == app_b.id)).first()
        with pytest.raises(ds.SlotUnavailable):
            ds.hold_slot(h.ctx, s, req_b, slot_b, actor="test")


def test_candidate_no_notifies_recruiter_and_fresh_slots_can_be_sent(h):
    client = _client(h)
    app_a = _apply(h, "n.a@example.org", "Nila Arun")
    assert _send(client, _admin_token(h, app_a.id), _weekday(3)).status_code == 200
    r = client.post("/scheduling/candidate", data={"token": _offer_token(h, "n.a@example.org"), "selection": "none"})
    assert r.status_code == 200 and "recruiter has been notified" in r.text
    with h.ctx.db.session() as s:
        reqs = s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app_a.id)
                         .order_by(SchedulingRequest.created_at)).all()
        assert reqs[0].status == SchedState.CANDIDATE_RESCHEDULE_REQUESTED.value
        assert reqs[-1].status == SchedState.AWAITING_ADMIN_AVAILABILITY.value
    notice = h.outbox("sched_admin_availability", to=ADMIN)[-1]
    assert "NOT available" in notice.subject or "NOT available" in notice.body_text
    # recruiter picks another date from the fresh link
    assert _send(client, _admin_token(h, app_a.id), _weekday(6)).status_code == 200
    assert _req(h, app_a.id).status == SchedState.AWAITING_CANDIDATE_RESPONSE.value
    assert len(h.outbox("sched_candidate_offer", to="n.a@example.org")) == 2


def test_dashboard_send_confirm_and_decline(h):
    client = _client(h)
    app_a = _apply(h, "d.a@example.org", "Divya Anand")
    day = _weekday(5)
    page = client.get(f"/dashboard/{app_a.id}")
    assert "Send Interview Slots" in page.text and 'id="dashSlotDate"' in page.text
    js = client.get(f"/dashboard/{app_a.id}/scheduling/slots?date={day}").json()
    assert js["any_available"]
    r = client.post(f"/dashboard/{app_a.id}/scheduling/send-slots", data={"slot_date": day,
                                                                         "slot_keys": ["AFTERNOON"]},
                    follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    with h.ctx.db.session() as s:
        offer = s.scalars(select(CandidateSlotOffer).where(CandidateSlotOffer.application_id == app_a.id)
                          .order_by(CandidateSlotOffer.created_at.desc())).first()
        assert offer.status == "ACTIVE" and len(offer.options) == 1
    client.post("/scheduling/candidate", data={"token": _offer_token(h, "d.a@example.org"), "selection": "option_1"})
    page = client.get(f"/dashboard/{app_a.id}")
    assert "awaiting your confirmation" in page.text
    req_id = _req(h, app_a.id).id
    r = client.post(f"/dashboard/{app_a.id}/scheduling/confirm",
                    data={"request_id": req_id, "action": "decline", "reason": "Panel unavailable"},
                    follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    assert all(x.status == "RELEASED" for x in _reservations(h))
    new_req = _req(h, app_a.id)
    assert new_req.id != req_id and new_req.kind == "REBOOK"
    assert new_req.status == SchedState.AWAITING_ADMIN_AVAILABILITY.value
    # the released slot is available again; send it once more and confirm from the dashboard
    client.post(f"/dashboard/{app_a.id}/scheduling/send-slots", data={"slot_date": day, "slot_keys": ["AFTERNOON"]})
    client.post("/scheduling/candidate", data={"token": _offer_token(h, "d.a@example.org"), "selection": "option_1"})
    r = client.post(f"/dashboard/{app_a.id}/scheduling/confirm",
                    data={"request_id": _req(h, app_a.id).id, "action": "confirm"}, follow_redirects=False)
    assert "msg=Interview+confirmed" in r.headers["location"]
    with h.ctx.db.session() as s:
        assert s.scalar(select(Interview).where(Interview.application_id == app_a.id,
                                                Interview.status == "SCHEDULED")) is not None


def test_email_reply_acceptance_only_holds_the_slot(h):
    client = _client(h)
    app_a = _apply(h, "e.a@example.org", "Elan Arasu")
    assert _send(client, _admin_token(h, app_a.id), _weekday(3)).status_code == 200
    h.reply_to_last("sched_candidate_offer", to="e.a@example.org", body="2")
    h.run()
    assert _req(h, app_a.id).status == SchedState.CANDIDATE_ACCEPTED.value
    assert [(x.status, x.slot_key) for x in _reservations(h)] == [("HELD", "AFTERNOON")]
    with h.ctx.db.session() as s:
        assert s.scalar(select(Interview).where(Interview.application_id == app_a.id)) is None
    assert h.outbox("sched_admin_candidate_selected", to=ADMIN)


def test_confirm_interview_transitions_immediately_and_preserves_hold_on_retry(h, monkeypatch):
    """Confirm Interview immediately transitions app & req, creates VTab session, sends emails, and preserves hold on error."""
    from app.db.models import Application, InterviewSession
    from app.domain.states import AppState
    from app.scheduling.agent import CalendarRetry

    h.settings.meeting_provider = "jitsi"
    client = _client(h)
    app_a = _apply(h, "c.a@example.org", "Charan Arun")
    day = _weekday(3)
    assert _send(client, _admin_token(h, app_a.id), day, keys=("MORNING",)).status_code == 200
    assert client.post("/scheduling/candidate", data={"token": _offer_token(h, "c.a@example.org"),
                                                      "selection": "option_1"}).status_code == 200
    req_id = _req(h, app_a.id).id

    # 1. Transient CalendarRetry must NOT mark reservation CONFIRMED or lose the hold
    import app.scheduling.agent as sched_agent
    orig_book = sched_agent._book

    def _boom(*a, **kw):
        raise CalendarRetry("simulated temporary calendar outage")

    monkeypatch.setattr(sched_agent, "_book", _boom)
    r_err = client.post(f"/dashboard/{app_a.id}/scheduling/confirm",
                        data={"request_id": req_id, "action": "confirm"}, follow_redirects=False)
    assert r_err.status_code == 303 and "err=" in r_err.headers["location"]
    assert [(x.status, x.interview_id) for x in _reservations(h)] == [("HELD", None)]

    # 2. Retry succeeds: DB, VTab link, emails, and dashboard status all update immediately without background sync
    monkeypatch.setattr(sched_agent, "_book", orig_book)
    r_ok = client.post(f"/dashboard/{app_a.id}/scheduling/confirm",
                       data={"request_id": req_id, "action": "confirm"}, follow_redirects=False)
    assert r_ok.status_code == 303 and "msg=" in r_ok.headers["location"]

    with h.ctx.db.session() as s:
        app_row = s.get(Application, app_a.id)
        assert app_row.state == AppState.INTERVIEW_SCHEDULED.value
        assert _req(h, app_a.id).status == SchedState.INTERVIEW_SCHEDULED.value
        iv = s.scalar(select(Interview).where(Interview.application_id == app_a.id, Interview.status == "SCHEDULED"))
        assert iv is not None and iv.meet_url
        sess = s.scalar(select(InterviewSession).where(InterviewSession.interview_id == iv.id))
        assert sess is not None

    cand_mail = h.outbox("sched_candidate_confirmation_live", to="c.a@example.org")
    rec_mail = h.outbox("sched_interviewer_confirmation_live", to=ADMIN)
    assert cand_mail and cand_mail[-1].status == "SENT"
    assert rec_mail and rec_mail[-1].status == "SENT" and rec_mail[-1].attachment_paths


def test_confirm_interview_proceeds_with_vtab_when_calendar_auth_fails(h, monkeypatch):
    """When MEETING_PROVIDER=jitsi (VTab Meet), expired Google Calendar OAuth must NOT block Confirm Interview."""
    from app.db.models import Application, InterviewSession
    from app.domain.states import AppState
    from app.integrations.calendar import CalendarAuthError

    h.settings.meeting_provider = "jitsi"
    client = _client(h)
    app_a = _apply(h, "calfail@example.org", "Cal Fail")
    day = _weekday(4)
    assert _send(client, _admin_token(h, app_a.id), day, keys=("AFTERNOON",)).status_code == 200
    assert client.post("/scheduling/candidate", data={"token": _offer_token(h, "calfail@example.org"),
                                                      "selection": "option_1"}).status_code == 200

    def _auth_err(*a, **kw):
        raise CalendarAuthError("Token has been expired or revoked.")

    monkeypatch.setattr(h.ctx.calendar, "find_by_key", _auth_err)
    monkeypatch.setattr(h.ctx.calendar, "create_event", _auth_err)

    r_ok = client.post(f"/dashboard/{app_a.id}/scheduling/confirm",
                       data={"request_id": _req(h, app_a.id).id, "action": "confirm"}, follow_redirects=False)
    assert r_ok.status_code == 303 and "msg=" in r_ok.headers["location"]

    with h.ctx.db.session() as s:
        assert s.get(Application, app_a.id).state == AppState.INTERVIEW_SCHEDULED.value
        assert _req(h, app_a.id).status == SchedState.INTERVIEW_SCHEDULED.value
        iv = s.scalar(select(Interview).where(Interview.application_id == app_a.id, Interview.status == "SCHEDULED"))
        assert iv is not None and "/live/" in (iv.meet_url or "")
        assert s.scalar(select(InterviewSession).where(InterviewSession.interview_id == iv.id)) is not None

    assert h.outbox("sched_candidate_confirmation_live", to="calfail@example.org")[-1].status == "SENT"
    assert h.outbox("sched_interviewer_confirmation_live", to=ADMIN)[-1].status == "SENT"
