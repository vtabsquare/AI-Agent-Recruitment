"""Interview Workflow Improvements - Phase 6: 3-minute Verbal/Technical/Scenario and 15-minute Coding question
timers, server-authoritative (launched_at / expires_at) and identical on every screen."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from app.db.models import InterviewSession, SessionQuestionSet
from app.interview import live_interview as li
from app.interview.live_interview import LiveInterviewService
from tests.live_helpers import ADMIN, booked_session, live_harness

CAND = "kavya.iyer@example.org"
TPL = Path(__file__).resolve().parent.parent / "app" / "web_templates"


def test_timer_constants():
    assert li.VERBAL_TIMER_SECONDS == 180 and li.CODING_TIMER_SECONDS == 900


@pytest.fixture
def h(make_harness):
    return live_harness(make_harness, interview_question_source="ai_resume", live_timer_requires_both_participants=True)


def _live(h):
    sid, _ = booked_session(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), LiveInterviewService(h.ctx)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
    return sid


def test_server_authoritative_timers_synced_across_screens(h):
    sid = _live(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), LiveInterviewService(h.ctx)
        qs = svc.live_state(s, sess, role="recruiter")["questions"]
        tech = next(q for q in qs if q["section"] == "TECHNICAL")
        code = next(q for q in qs if q["section"] == "CODING")
        v = svc.launch_question(s, sess, tech["question_id"], actor=ADMIN)
        assert v["display_seconds"] == 180 and 175 <= v["remaining_seconds"] <= 180
        row = s.query(SessionQuestionSet).filter_by(interview_session_id=sid, question_id=tech["question_id"]).one()
        assert (row.expires_at - row.launched_at) == timedelta(seconds=180)
        first_exp = row.expires_at
        # refresh / re-launch never resets the countdown
        svc.launch_question(s, sess, tech["question_id"], actor=ADMIN)
        assert row.expires_at == first_exp
        rec = svc.live_state(s, sess, role="recruiter")["active_question"]
        cand = svc.live_state(s, sess, role="candidate")["active_question"]
        assert rec["expires_at"] == cand["expires_at"] and rec["server_now"]
        c = svc.launch_question(s, sess, code["question_id"], actor=ADMIN)
        assert c["display_seconds"] == 900 and c["question_mode"] == "CODING"


def test_expired_question_closes_its_answer_window(h):
    sid = _live(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), LiveInterviewService(h.ctx)
        q = next(x for x in svc.live_state(s, sess, role="recruiter")["questions"] if x["question_mode"] == "VERBAL")
        svc.launch_question(s, sess, q["question_id"], actor=ADMIN)
        row = s.query(SessionQuestionSet).filter_by(interview_session_id=sid, question_id=q["question_id"]).one()
        # still inside 3 minutes after 2:59 -> accepted window; past 3:00 -> closed
        row.launched_at -= timedelta(seconds=179)
        row.expires_at -= timedelta(seconds=179)
        assert svc.live_state(s, sess, role="candidate")["active_question"]["expired"] is False
        row.launched_at -= timedelta(seconds=5)
        row.expires_at -= timedelta(seconds=5)
        cand = svc.live_state(s, sess, role="candidate")["active_question"]
        assert cand["expired"] is True and cand["prompt"] == ""
        with pytest.raises(ValueError, match="expired"):
            svc.submit_answer(s, sess, question_id=q["question_id"], answer_text="late answer",
                              audio_artifact_id=None, actor=CAND)


def test_ui_formats_every_timer_as_mm_ss_and_screen2_shows_it():
    for f in ("live_recruiter.html", "live_candidate.html"):
        t = (TPL / f).read_text(encoding="utf-8")
        assert "`${sec}s`" not in t and '"0s"' not in t, f
    assert 'id="qTimer2"' in (TPL / "live_recruiter_monitor.html").read_text(encoding="utf-8")
