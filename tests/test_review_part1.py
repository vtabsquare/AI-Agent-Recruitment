"""Review Update Part 1 (Sections 1-3): auto-confirmed scheduling, story-based candidate summary and the single-page
recruiter question UI with 5 sections - plus the optional manual modes that must keep working (Sections 6A/6B)."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.db.models import (
    Application, Interview, InterviewSession, InterviewSlotReservation, SchedulingRequest, SessionQuestionSet,
)
from app.domain.states import SchedState
from app.interview.ai_question_gen import CATEGORIES, CATEGORY_LABELS, LLMQuestion, section_of
from app.interview.live_events import EVENT_AUDIENCE
from app.interview.live_interview import LiveInterviewService
from app.scheduling.candidate_brief import PRIORITY_SECTIONS, build_candidate_brief, get_candidate_brief
from app.web import create_app

ADMIN = "vitabsquare@gmail.com"


def _weekday(days_ahead: int) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


@pytest.fixture
def h(make_harness):
    # product defaults: candidate "Yes" auto-confirms (no recruiter click), live VTab interview, AI/resume questions
    return make_harness(recruitment_mailbox="careers@vtab-test.example", approver_allowlist=[ADMIN],
                        scheduling_admin_allowlist=[ADMIN], scheduling_enabled=True,
                        scheduling_recruiter_confirmation=True, scheduling_auto_confirm=True,
                        meeting_provider="jitsi", interview_question_source="ai_resume", ai_question_count=18)


def _client(h) -> TestClient:
    return TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))


def _apply(h, email: str, name: str):
    h.apply(resume_text=simtools.DEMO_RESUME.replace("Priya Raman", name), sender=email, sender_name=name,
            subject="Application - Data Analyst", body="Applying for Data Analyst.")
    h.run()
    with h.ctx.db.session() as s:
        return s.scalars(select(Application).where(Application.reply_to_addr == email)).first()


def _admin_token(h, app_id: str) -> str:
    mails = [m for m in h.outbox("sched_admin_availability", to=ADMIN) if m.application_id == app_id]
    return re.search(r"/scheduling/admin\?token=([^\"&\s<]+)", mails[-1].body_html).group(1)


def _offer_token(h, to: str) -> str:
    m = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)", h.outbox("sched_candidate_offer", to=to)[-1].body_html)
    return m.group(1)


def _send(client, token, day, keys=("MORNING", "AFTERNOON")):
    return client.post("/scheduling/admin", data={"token": token, "mode": "default_slots", "slot_date": day,
                                                  "slot_keys": list(keys)})


def _reqs(h, app_id):
    with h.ctx.db.session() as s:
        return s.scalars(select(SchedulingRequest).where(SchedulingRequest.application_id == app_id)
                         .order_by(SchedulingRequest.created_at)).all()


def _reservations(h, app_id=None):
    with h.ctx.db.session() as s:
        q = select(InterviewSlotReservation).order_by(InterviewSlotReservation.created_at)
        if app_id:
            q = q.where(InterviewSlotReservation.application_id == app_id)
        return s.scalars(q).all()


def _book(h, email="kavya.iyer@example.org", name="Kavya Iyer", day_offset=3, keys=("MORNING",)):
    client = _client(h)
    app = _apply(h, email, name)
    assert _send(client, _admin_token(h, app.id), _weekday(day_offset), keys=keys).status_code == 200
    r = client.post("/scheduling/candidate", data={"token": _offer_token(h, email), "selection": "option_1"})
    return client, app, r


# ================================================================================ Section 1: auto-confirmation
def test_candidate_yes_locks_confirms_and_emails_both_without_recruiter_click(h):
    client, app, r = _book(h)
    assert r.status_code == 200
    assert "Your interview is confirmed" in r.text and "Confirmed" in r.text
    assert "awaiting recruiter confirmation" not in r.text
    assert "/interview/live/" in r.text or "/live/" in r.text  # meeting link shown immediately
    # reservation CONFIRMED + Interview SCHEDULED + live session created
    with h.ctx.db.session() as s:
        iv = s.scalar(select(Interview).where(Interview.application_id == app.id))
        assert iv is not None and iv.status == "SCHEDULED" and iv.meet_url
        assert s.scalar(select(InterviewSession).where(InterviewSession.interview_id == iv.id)) is not None
        assert s.get(Application, app.id).state == "INTERVIEW_SCHEDULED"
    assert [(x.status, x.interview_id is not None) for x in _reservations(h, app.id)] == [("CONFIRMED", True)]
    assert _reqs(h, app.id)[-1].status in (SchedState.INVITATION_PENDING.value, SchedState.INTERVIEW_SCHEDULED.value)
    # final confirmation to BOTH sides; no "please confirm" request to the recruiter
    assert h.outbox("sched_candidate_confirmation_live", to="kavya.iyer@example.org")
    rec = h.outbox("sched_interviewer_confirmation_live", to=ADMIN)
    assert rec and rec[-1].attachment_paths and "Profile Summary" in rec[-1].body_html
    assert not h.outbox("sched_admin_candidate_selected", to=ADMIN)
    # the slot is BOOKED for every other candidate
    other = _apply(h, "other.cand@example.org", "Other Cand")
    js = client.get(f"/scheduling/admin/slots?token={_admin_token(h, other.id)}&date={_weekday(3)}").json()
    morning = next(x for x in js["slots"] if x["key"] == "MORNING")
    assert morning["status"] == "BOOKED" and not morning["available"]
    assert _send(client, _admin_token(h, other.id), _weekday(3), keys=("MORNING",)).status_code == 400


def test_second_candidate_cannot_double_book_the_auto_confirmed_slot(h):
    client = _client(h)
    a = _apply(h, "first.c@example.org", "First C")
    b = _apply(h, "second.c@example.org", "Second C")
    day = _weekday(4)
    assert _send(client, _admin_token(h, a.id), day, keys=("AFTERNOON",)).status_code == 200
    assert _send(client, _admin_token(h, b.id), day, keys=("AFTERNOON",)).status_code == 200
    ok = client.post("/scheduling/candidate", data={"token": _offer_token(h, "first.c@example.org"),
                                                    "selection": "option_1"})
    assert "Your interview is confirmed" in ok.text
    clash = client.post("/scheduling/candidate", data={"token": _offer_token(h, "second.c@example.org"),
                                                       "selection": "option_1"})
    assert clash.status_code == 400 and "just booked for another interview" in clash.text
    with h.ctx.db.session() as s:
        assert s.scalar(select(Interview).where(Interview.application_id == b.id)) is None
    assert [x.application_id for x in _reservations(h) if x.status in ("HELD", "CONFIRMED")] == [a.id]


def test_auto_confirm_falls_back_to_manual_confirmation_when_booking_cannot_finish(h, monkeypatch):
    import app.scheduling.agent as sched_agent
    from app.scheduling.agent import CalendarRetry

    def _boom(*a, **kw):
        raise CalendarRetry("simulated temporary calendar outage")

    monkeypatch.setattr(sched_agent, "_book", _boom)
    client, app, r = _book(h, "fb.cand@example.org", "Fall Back")
    assert r.status_code == 200 and "sent to the recruiter" in r.text
    assert [x.status for x in _reservations(h, app.id)] == ["HELD"]  # slot stays locked for this candidate
    assert h.outbox("sched_admin_candidate_selected", to=ADMIN)       # recruiter asked to confirm manually
    monkeypatch.undo()
    req_id = _reqs(h, app.id)[-1].id
    done = client.post(f"/dashboard/{app.id}/scheduling/confirm", data={"request_id": req_id, "action": "confirm"},
                       follow_redirects=False)
    assert done.status_code == 303 and "msg=" in done.headers["location"]
    assert [x.status for x in _reservations(h, app.id)] == ["CONFIRMED"]


def test_candidate_no_releases_slots_notifies_recruiter_and_restarts_loop(h):
    client = _client(h)
    app = _apply(h, "no.cand@example.org", "Nora Cand")
    day = _weekday(3)
    assert _send(client, _admin_token(h, app.id), day).status_code == 200
    r = client.post("/scheduling/candidate", data={"token": _offer_token(h, "no.cand@example.org"),
                                                   "selection": "none", "none_reason": "Travelling that day"})
    assert r.status_code == 200 and "recruiter has been notified" in r.text
    reqs = _reqs(h, app.id)
    assert reqs[0].status == SchedState.CANDIDATE_RESCHEDULE_REQUESTED.value
    assert reqs[-1].status == SchedState.AWAITING_ADMIN_AVAILABILITY.value  # not a dead-end ON_HOLD
    with h.ctx.db.session() as s:
        assert s.get(Application, app.id).state != "SCHEDULING_ON_HOLD"
    notice = h.outbox("sched_admin_availability", to=ADMIN)[-1]
    assert "Travelling that day" in (notice.body_text + notice.body_html)
    assert not [x for x in _reservations(h, app.id) if x.status in ("HELD", "CONFIRMED")]
    # the same slots are free again for anyone, and the recruiter can send fresh slots straight away
    other = _apply(h, "free.check@example.org", "Free Check")
    js = client.get(f"/scheduling/admin/slots?token={_admin_token(h, other.id)}&date={day}").json()
    assert all(x["available"] for x in js["slots"])
    assert _send(client, _admin_token(h, app.id), _weekday(6)).status_code == 200
    ok = client.post("/scheduling/candidate", data={"token": _offer_token(h, "no.cand@example.org"),
                                                    "selection": "option_1"})
    assert "Your interview is confirmed" in ok.text


def test_email_reply_yes_auto_confirms_and_email_decline_keeps_loop_open(h):
    client = _client(h)
    a = _apply(h, "mail.yes@example.org", "Mail Yes")
    assert _send(client, _admin_token(h, a.id), _weekday(3)).status_code == 200
    h.reply_to_last("sched_candidate_offer", to="mail.yes@example.org", body="2")
    h.run()
    assert [x.status for x in _reservations(h, a.id)] == ["CONFIRMED"]
    assert h.outbox("sched_candidate_confirmation_live", to="mail.yes@example.org")

    b = _apply(h, "mail.no@example.org", "Mail No")
    assert _send(client, _admin_token(h, b.id), _weekday(5)).status_code == 200
    h.reply_to_last("sched_candidate_offer", to="mail.no@example.org", body="DECLINE - none of these times work")
    h.run()
    reqs = _reqs(h, b.id)
    assert reqs[-1].status == SchedState.AWAITING_ADMIN_AVAILABILITY.value
    with h.ctx.db.session() as s:
        assert s.get(Application, b.id).state != "SCHEDULING_ON_HOLD"


def test_manual_mode_still_requires_recruiter_confirm(h):
    h.settings.scheduling_auto_confirm = False  # optional manual management (Section 6A)
    client, app, r = _book(h, "manual.c@example.org", "Manual Cand")
    assert "sent to the recruiter" in r.text
    assert [x.status for x in _reservations(h, app.id)] == ["HELD"]
    with h.ctx.db.session() as s:
        assert s.scalar(select(Interview).where(Interview.application_id == app.id)) is None
    page = client.get(f"/dashboard/{app.id}")
    assert "awaiting your confirmation" in page.text and "Confirm Interview" in page.text


# ================================================================================ Section 2: story summary
def test_story_summary_prioritises_skills_and_omits_education(h):
    _, app, _ = _book(h, "story.cand@example.org", "Story Cand")
    with h.ctx.db.session() as s:
        b = build_candidate_brief(h.ctx, s, s.get(Application, app.id))
    story = b["story"]
    assert story.startswith("Story is a Data Analyst") and "SQL" in story and "Acme Retail Analytics" in story
    assert story.index("technical stack") < story.index("At Acme")        # skills lead, then experience
    for word in ("B.Sc", "Madras", "University", "Education"):
        assert word not in story and word not in b["headline"]
    assert [x["key"] for x in b["story_sections"]] == [k for k, _, _ in PRIORITY_SECTIONS]
    assert b["story_sections"][0]["priority"] == "Very High"
    assert not any("education" in x["label"].lower() for x in b["story_sections"])
    assert "SQL" in b["role_relevance"] and len(story.split()) <= 160
    assert b["education"]  # still available as a de-emphasised reference field


def test_summary_card_on_dashboard_and_confirm_page_and_is_cached(h):
    h.settings.scheduling_auto_confirm = False
    client, app, _ = _book(h, "card.cand@example.org", "Card Cand")
    page = client.get(f"/dashboard/{app.id}")
    assert 'id="candidate-summary"' in page.text and "Candidate Summary" in page.text
    assert "Technical Skills" in page.text and "Very High" in page.text
    card = page.text.split('id="candidate-summary"', 1)[1].split('id="pending-confirmation"', 1)[0]
    assert "B.Sc" not in card
    conf = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)",
                     h.outbox("sched_admin_candidate_selected", to=ADMIN)[-1].body_html).group(1)
    cp = client.get(f"/scheduling/admin/confirm?token={conf}")
    assert 'id="candidate-summary"' in cp.text and "Role relevance" in cp.text
    done = client.post("/scheduling/admin/confirm", data={"token": conf, "action": "confirm"})
    assert done.status_code == 200 and 'id="candidate-summary"' in done.text and "Confirmed Interview" in done.text
    with h.ctx.db.session() as s:
        a = s.get(Application, app.id)
        assert "candidate_brief_v2" in (a.profile_snapshot or {})
        assert get_candidate_brief(h.ctx, s, a)["story"] == a.profile_snapshot["candidate_brief_v2"]["brief"]["story"]


# ================================================================================ Section 3: question UI
def _session(h):
    client, app, _ = _book(h, "q.cand@example.org", "Quinn Cand")
    with h.ctx.db.session() as s:
        sess = s.scalar(select(InterviewSession).where(InterviewSession.application_id == app.id))
        return client, sess.id


def _tokens(h, sid):
    from app.interview.live_interview import candidate_url, recruiter_url
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        rec = recruiter_url(h.ctx, s, sess, email=ADMIN)
        cand = candidate_url(h.ctx, s, sess)
    return (re.search(r"token=([^&\s]+)", rec).group(1), re.search(r"token=([^&\s]+)", cand).group(1))


def test_five_sections_all_levels_and_project_questions_ask_five_parts(h):
    _, sid = _session(h)
    with h.ctx.db.session() as s:
        st = LiveInterviewService(h.ctx).live_state(s, s.get(InterviewSession, sid), role="recruiter")
    qs = st["questions"]
    assert 15 <= len(qs) <= 20
    assert {q["section"] for q in qs} == set(CATEGORIES)
    for sec in CATEGORIES:
        if sec != "CODING":
            assert {q["difficulty"] for q in qs if q["section"] == sec} == {"BASIC", "INTERMEDIATE", "ADVANCED"}, sec
    proj = [q for q in qs if q["section"] == "EXPERIENCE_PROJECT"]
    assert proj and all(all(x in q["prompt"] for x in ("(1)", "(2)", "(3)", "(4)", "(5)", "outcome")) for q in proj)
    scen = [q for q in qs if q["section"] == "SCENARIO"]
    assert len(scen) >= 3 and all(len(q["prompt"].split()) >= 15 for q in scen)  # realistic context, not one-liners
    for q in qs:
        if q["question_mode"] != "CODING" and q["source_type"] != "CANDIDATE_BANK":
            assert "Step 1:" in q["reference_answer"] and "Why this is correct" in q["reference_answer"]


def test_expected_answers_never_reach_the_candidate(h):
    client, sid = _session(h)
    rec_tok, cand_tok = _tokens(h, sid)
    rec_state = client.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()
    q = next(x for x in rec_state["questions"] if x["question_mode"] == "VERBAL")
    secret = q["reference_answer"].splitlines()[0]
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        svc = LiveInterviewService(h.ctx)
        svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
        svc.record_presence(s, sess, role="candidate", state="joined", actor="candidate")
        launched = svc.launch_question(s, sess, q["question_id"], actor=ADMIN)
    assert "reference_answer" not in launched and "expected_key_points" not in launched
    cstate = client.get(f"/api/interviews/{sid}/live/state?token={cand_tok}").json()
    blob = json.dumps(cstate)
    assert cstate["active_question"]["question_id"] == q["question_id"]
    assert "questions" not in cstate and secret not in blob and "reference_answer" not in blob
    page = client.get(f"/interview/live/candidate?token={cand_tok}").text
    assert secret not in page
    assert EVENT_AUDIENCE["QUESTION_ADDED"] == {"recruiter"}


def test_recruiter_screen_is_single_page_with_collapsed_answers_and_explicit_launch(h):
    client, sid = _session(h)
    rec_tok, _ = _tokens(h, sid)
    page = client.get(f"/interview/recruiter/{sid}?token={rec_tok}").text
    for label in ("Technical Questions", "Scenario-Based Questions",
                  "Previous Work Experience / Project-Based Questions", "Coding Questions", "Problem-Solving Questions"):
        assert label in page
    assert "▼ View Expected Answer" in page and "Launch Question" in page and "Launch Selected Question" in page
    assert '<details class="ref" open' not in page and 'id="prevBtn"' not in page and 'id="nextBtn"' not in page
    assert 'data-sel=' in page and 'type="checkbox"' in page
    # the checkbox handler only updates the local selection - it never calls the launch API
    handler = page.split('$("qList").addEventListener("change"', 1)[1].split("});", 1)[0]
    assert "launch" not in handler.lower()


def test_recruiter_can_add_custom_question_candidate_cannot(h):
    client, sid = _session(h)
    rec_tok, cand_tok = _tokens(h, sid)
    body = {"text": "How did you validate the numbers in your Power BI sales dashboard before release?",
            "section": "EXPERIENCE_PROJECT", "difficulty": "ADVANCED",
            "expected_answer": "Reconcile totals with the source\nSpot-check regions\nPeer review"}
    assert client.post(f"/api/interviews/{sid}/live/questions/custom?token={cand_tok}", json=body).status_code == 403
    r = client.post(f"/api/interviews/{sid}/live/questions/custom?token={rec_tok}", json=body)
    assert r.status_code == 200, r.text
    q = r.json()["question"]
    assert q["section"] == "EXPERIENCE_PROJECT" and q["difficulty"] == "ADVANCED"
    assert q["expected_key_points"] == ["Reconcile totals with the source", "Spot-check regions", "Peer review"]
    st = client.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()
    assert st["questions"][-1]["question_id"] == q["question_id"]
    assert client.post(f"/api/interviews/{sid}/live/questions/custom?token={rec_tok}",
                       json={"text": "short"}).status_code == 400


def test_legacy_verbal_rows_map_to_experience_project_section(h):
    _, sid = _session(h)
    with h.ctx.db.session() as s:
        row = s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sid,
                                                         SessionQuestionSet.question_mode == "VERBAL")).first()
        row.question_category = "VERBAL"  # as persisted by sessions created before the 5-section layout
        s.flush()
        assert section_of(row) == "EXPERIENCE_PROJECT"
        st = LiveInterviewService(h.ctx).live_state(s, s.get(InterviewSession, sid), role="recruiter")
    assert {q["section"] for q in st["questions"]} <= set(CATEGORIES)
    assert CATEGORY_LABELS["VERBAL"] == CATEGORY_LABELS["EXPERIENCE_PROJECT"]
    # Gemini answers that still use the old section names are accepted and normalised
    assert LLMQuestion(category="VERBAL", difficulty="hard", question="Describe a project you led end to end?"
                       ).category == "EXPERIENCE_PROJECT"
