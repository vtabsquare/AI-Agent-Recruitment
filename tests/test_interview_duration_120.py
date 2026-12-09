"""Interview Workflow Improvements - Phase 7: 120-minute (2-hour) interview duration everywhere."""
from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from app.config import Mode, Settings
from app.db.models import Interview, InterviewRound, InterviewSession
from app.interview import live_interview as li
from app.interview.live_interview import LiveInterviewService
from app.scheduling.default_slots import slot_defs
from tests.live_helpers import ADMIN, booked_session, live_harness

ROOT = Path(__file__).resolve().parent.parent
CAND = "kavya.iyer@example.org"


def test_defaults_are_120_minutes(monkeypatch):
    assert Settings(mode=Mode.SIMULATION).interview_duration_minutes == 120
    monkeypatch.delenv("INTERVIEW_DURATION_MINUTES", raising=False)
    assert li.INTERVIEW_DURATION_MINUTES == 120
    assert InterviewRound.__table__.c.duration_minutes.default.arg == 120
    jobs = json.loads((ROOT / "config" / "jobs.json").read_text(encoding="utf-8"))["jobs"]
    assert jobs and all(r["duration_minutes"] == 120 for j in jobs for r in j["interview_rounds"])
    morning = next(d for d in slot_defs(Settings(mode=Mode.SIMULATION)) if d.key == "MORNING")
    assert morning.minutes == 120


@pytest.fixture
def h(make_harness):
    # no interview_duration_minutes override: the 120-minute product default (and config/jobs.json) applies
    return live_harness(make_harness, live_timer_requires_both_participants=True, interview_duration_minutes=120,
                        jobs_config_file=ROOT / "config" / "jobs.json")


def test_round_dashboard_and_clock_use_120(h):
    sid, client = booked_session(h)
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        rnd = s.get(InterviewRound, sess.interview_round_id)
        iv = s.get(Interview, sess.interview_id)
        assert rnd.duration_minutes == 120
        assert iv.end_utc - iv.start_utc == timedelta(minutes=120)  # Morning slot 11:00-13:00
        svc = LiveInterviewService(h.ctx)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
        clk = svc.clock(sess)
        assert clk["duration_minutes"] == 120 and 7195 <= clk["remaining_seconds"] <= 7200
        app_id = sess.application_id
    page = client.get(f"/dashboard/{app_id}").text
    assert "120 min" in page


def test_no_expiry_before_120_and_completion_after(h):
    sid, _ = booked_session(h)
    with h.ctx.db.session() as s:
        sess, svc = s.get(InterviewSession, sid), LiveInterviewService(h.ctx)
        svc.record_presence(s, sess, role="candidate", state="joined", actor=CAND)
        svc.record_presence(s, sess, role="recruiter", state="joined", actor=ADMIN)
        qs = svc.live_state(s, sess, role="recruiter")["questions"]
        start = sess.live_started_at
        sess.live_started_at = start - timedelta(minutes=95)  # past the old 90-minute mark: still running
        clk = svc.clock(sess)
        assert clk["running"] and not clk["time_up"] and clk["remaining_seconds"] > 20 * 60
        svc.launch_question(s, sess, qs[0]["question_id"], actor=ADMIN)
        sess.live_started_at = start - timedelta(minutes=121)  # 2 hours over: no new questions
        assert svc.clock(sess)["time_up"]
        with pytest.raises(PermissionError, match="120-minute"):
            svc.launch_question(s, sess, qs[1]["question_id"], actor=ADMIN)
        assert sess.meeting_status == li.LIVE  # the recruiter still ends it explicitly
        svc.end_interview(s, sess, actor=ADMIN)
        assert sess.meeting_status == li.LIVE_ENDED
