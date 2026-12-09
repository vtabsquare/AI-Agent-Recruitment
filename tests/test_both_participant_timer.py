"""Interview Workflow Improvements - Phase 5: the interview clock starts only when BOTH the recruiter and the
candidate are present; ``live_started_at`` is server-authoritative, persisted and survives refresh / reconnect."""
from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from app.db.models import InterviewSession
from app.interview.live_interview import LIVE, SCHEDULED, LiveInterviewService
from tests.live_helpers import ADMIN, booked_session, live_harness

CAND = "kavya.iyer@example.org"
TPL = Path(__file__).resolve().parent.parent / "app" / "web_templates"


@pytest.fixture
def h(make_harness):
    return live_harness(make_harness, live_timer_requires_both_participants=True)


def _svc(h):
    svc = LiveInterviewService(h.ctx)
    svc.events.clear()
    return svc


def test_recruiter_alone_does_not_start_the_clock(h):
    sid, _ = booked_session(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), _svc(h)
        svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
        res = svc.set_meeting_status(s, sess, LIVE, actor=ADMIN)  # Screen 1 asking to go live is not enough
        assert res["meeting_status"] == SCHEDULED and res["waiting_for"] == ["candidate"]
        assert sess.live_started_at is None and sess.meeting_status != LIVE
        st = svc.live_state(s, sess, role="recruiter")
        assert st["clock"]["live_started_at"] is None and st["clock"]["running"] is False
        assert st["participants"] == {"recruiter": True, "candidate": False}
        q = st["questions"][0]["question_id"]
        with pytest.raises(PermissionError):
            svc.launch_question(s, sess, q, actor=ADMIN)
        assert not [e for e in svc.events if e[0] == "MEETING_STATUS_CHANGED"]


def test_candidate_alone_does_not_start_the_clock(h):
    sid, _ = booked_session(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), _svc(h)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        assert sess.live_started_at is None and sess.meeting_status != LIVE
        assert svc.live_state(s, sess, role="candidate")["clock"]["running"] is False


def test_both_present_starts_live_once_and_survives_refresh_and_reconnect(h):
    sid, _ = booked_session(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), _svc(h)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        out = svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
        assert sess.meeting_status == LIVE and sess.live_started_at is not None
        assert out["meeting_status"] == LIVE and out["clock"]["running"]
        ev = [d for e, d in svc.events if e == "MEETING_STATUS_CHANGED"]
        assert len(ev) == 1 and ev[0]["status"] == LIVE and ev[0]["live_started_at"] and ev[0]["ends_at"]
        started = sess.live_started_at
        clk = svc.clock(sess)
        assert clk["duration_minutes"] == svc.duration_minutes()
        assert 0 < clk["remaining_seconds"] <= svc.duration_minutes() * 60
        # disconnect + reconnect + explicit LIVE again: the clock is never reset
        svc.record_presence(s, sess, role="candidate", state="left", actor=CAND)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        svc.set_meeting_status(s, sess, LIVE, actor=ADMIN)
        assert sess.live_started_at == started
        assert len([1 for e, _ in svc.events if e == "MEETING_STATUS_CHANGED"]) == 1
    # browser refresh = fresh request / fresh service: same persisted start for every screen
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        svc = LiveInterviewService(h.ctx)
        rec, cand = svc.live_state(s, sess, role="recruiter"), svc.live_state(s, sess, role="candidate")
        assert sess.live_started_at == started
        assert rec["clock"]["live_started_at"] == cand["clock"]["live_started_at"] == rec["live_started_at"]
        assert rec["clock"]["ends_at"] == cand["clock"]["ends_at"]
        # launching works once both are in
        svc.launch_question(s, sess, rec["questions"][0]["question_id"], actor=ADMIN)


def test_clock_counts_down_from_server_start(h):
    sid, _ = booked_session(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), _svc(h)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
        sess.live_started_at = sess.live_started_at - timedelta(minutes=30)
        rem = svc.clock(sess)["remaining_seconds"]
        full = svc.duration_minutes() * 60
        assert full - 30 * 60 - 5 <= rem <= full - 30 * 60


def test_screens_render_the_shared_clock():
    common = (TPL / "_live_common.html").read_text(encoding="utf-8")
    assert "function clockInit" in common and "waiting for both participants" in common
    for f in ("live_recruiter.html", "live_candidate.html", "live_recruiter_monitor.html"):
        t = (TPL / f).read_text(encoding="utf-8")
        assert 'id="meetClock"' in t and "L.clockInit(state)" in t and "L.clockEvent(type, d)" in t, f
    rec = (TPL / "live_recruiter.html").read_text(encoding="utf-8")
    assert 'body: { status: "LIVE" }' not in rec  # opening Screen 1 no longer forces LIVE
