"""Interview Workflow Improvements - Phase 3: resume-based AI interview questions (15-20, four sections, balanced
difficulty, deterministic fallback when Gemini is unavailable / geo_blocked, persisted per session)."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.db.models import InterviewSession, SessionQuestionSet
from app.integrations.llm import LLMClient
from app.interview.ai_question_gen import (CATEGORIES, LLMQuestion, LLMQuestionSet, difficulty_plan,
                                           experience_level, plan_counts)
from app.interview.common_bank import prepare_live_session_questions
from app.interview.live_interview import LiveInterviewService
from app.web import create_app

ADMIN = "vitabsquare@gmail.com"


class FakeGemini(LLMClient):
    active = True

    def __init__(self, *, blocked: bool = False):
        self.blocked, self.calls = blocked, []

    def generate_structured(self, prompt_name, untrusted_content, schema, **kw):
        self.calls.append(prompt_name)
        if self.blocked:
            self.last_error = "geo_blocked"
            return None
        if schema is LLMQuestionSet:
            qs = []
            for cat, n in (("TECHNICAL", 4), ("SCENARIO", 4), ("EXPERIENCE_PROJECT", 3), ("PROBLEM_SOLVING", 3)):
                for i, d in enumerate(["BASIC", "INTERMEDIATE", "ADVANCED", "INTERMEDIATE", "BASIC", "ADVANCED"][:n]):
                    qs.append(LLMQuestion(category=cat, difficulty=d, skill="SQL",
                                          question=f"AI {cat.lower()} question {i + 1} about SQL window functions?",
                                          reference_answer="A model answer.", key_points=["point a", "point b"]))
            return LLMQuestionSet(questions=qs)
        return None


def _weekday(days_ahead: int) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


@pytest.fixture
def h(make_harness):
    return make_harness(recruitment_mailbox="careers@vtab-test.example", approver_allowlist=[ADMIN],
                        scheduling_admin_allowlist=[ADMIN], scheduling_enabled=True,
                        scheduling_recruiter_confirmation=True, meeting_provider="jitsi",
                        interview_question_source="ai_resume", ai_question_count=18)


def _booked_session(h, email="kavya.iyer@example.org", name="Kavya Iyer") -> str:
    h.apply(resume_text=simtools.DEMO_RESUME.replace("Priya Raman", name), sender=email, sender_name=name,
            subject="Application - Data Analyst", body="Applying.")
    h.run()
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    tok = re.search(r"/scheduling/admin\?token=([^\"&\s<]+)",
                    h.outbox("sched_admin_availability", to=ADMIN)[-1].body_html).group(1)
    client.post("/scheduling/admin", data={"token": tok, "mode": "default_slots", "slot_date": _weekday(3),
                                           "slot_keys": ["MORNING"]})
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)",
                     h.outbox("sched_candidate_offer", to=email)[-1].body_html).group(1)
    client.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1"})
    conf = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)",
                     h.outbox("sched_admin_candidate_selected", to=ADMIN)[-1].body_html).group(1)
    assert client.post("/scheduling/admin/confirm", data={"token": conf, "action": "confirm"}).status_code == 200
    app = h.app()
    with h.ctx.db.session() as s:
        sess = s.scalar(select(InterviewSession).where(InterviewSession.application_id == app.id))
        assert sess is not None
        return sess.id


def _rows(h, sid):
    with h.ctx.db.session() as s:
        return [(r.question_id, r.question_category, r.difficulty, r.question_mode, r.source_type,
                 bool(r.coding_spec), r.question_text)
                for r in s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sid)
                                   .order_by(SessionQuestionSet.sequence)).all()]


# ------------------------------------------------------------------------------------------ planning units
def test_plan_counts_and_difficulty_balance():
    for total in range(10, 25):
        c = plan_counts(total)
        assert 15 <= sum(c.values()) <= 20 and set(c) == set(CATEGORIES) and min(c.values()) >= 3
    assert plan_counts(18) == {"TECHNICAL": 4, "SCENARIO": 4, "EXPERIENCE_PROJECT": 3, "CODING": 4,
                               "PROBLEM_SOLVING": 3}
    assert CATEGORIES == ("TECHNICAL", "SCENARIO", "EXPERIENCE_PROJECT", "CODING", "PROBLEM_SOLVING")
    assert experience_level(1) == "JUNIOR" and experience_level(4) == "MID" and experience_level(9) == "SENIOR"
    jun, sen = Counter(difficulty_plan("JUNIOR", 6)), Counter(difficulty_plan("SENIOR", 6))
    assert jun["BASIC"] > jun["ADVANCED"] and sen["ADVANCED"] > sen["BASIC"]
    assert all(Counter(difficulty_plan(lvl, 4))[t] >= 1 for lvl in ("JUNIOR", "MID", "SENIOR")
               for t in ("BASIC", "INTERMEDIATE", "ADVANCED"))


# ------------------------------------------------------------------------------------------ end-to-end
def test_fallback_set_is_resume_based_sectioned_and_persisted(h):
    sid = _booked_session(h)
    rows = _rows(h, sid)
    assert 15 <= len(rows) <= 20
    cats = Counter(r[1] for r in rows)
    assert set(cats) == set(CATEGORIES) and cats["CODING"] >= 3
    assert all(r[3] == "CODING" and r[5] for r in rows if r[1] == "CODING")  # executable coding spec
    assert all(r[3] == "VERBAL" for r in rows if r[1] != "CODING")
    assert len({r[6].lower() for r in rows}) == len(rows)  # no duplicates
    assert {r[2] for r in rows} == {"BASIC", "INTERMEDIATE", "ADVANCED"}
    text = " ".join(r[6] for r in rows)
    assert "Acme Retail Analytics" in text or "SQL" in text  # driven by the candidate's resume
    assert not any(r[4] == "CANDIDATE_AI" for r in rows)  # no Gemini in tests -> deterministic fallback
    # never regenerated on refresh / reload
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        LiveInterviewService(h.ctx).rows(s, sess)
        prepare_live_session_questions(s, sess, job_id=h.app().job_id, ctx=h.ctx)
    assert _rows(h, sid) == rows
    # section metadata reaches Screen 1 / Screen 2
    with h.ctx.db.session() as s:
        st = LiveInterviewService(h.ctx).live_state(s, s.get(InterviewSession, sid), role="recruiter")
    secs = {q["section"] for q in st["questions"]}
    assert secs == set(CATEGORIES)
    assert all(q["section_label"].startswith("Section") for q in st["questions"])


def test_gemini_questions_used_when_available(h):
    sid = _booked_session(h)
    fake = FakeGemini()
    h.ctx.llm = fake
    with h.ctx.db.session() as s:
        out = prepare_live_session_questions(s, s.get(InterviewSession, sid), job_id=h.app().job_id, ctx=h.ctx,
                                             force=True)
        assert "interview_questions_v1" in fake.calls
        by_src = Counter(r.source_type for r in out)
        assert by_src["CANDIDATE_AI"] >= 12
        assert all(r.question_category == "CODING" for r in out if r.source_type != "CANDIDATE_AI"
                   and r.question_mode == "CODING")
        assert 15 <= len(out) <= 20


def test_geo_blocked_gemini_falls_back_deterministically(h):
    sid = _booked_session(h)
    before = _rows(h, sid)
    h.ctx.llm = FakeGemini(blocked=True)
    with h.ctx.db.session() as s:
        out = prepare_live_session_questions(s, s.get(InterviewSession, sid), job_id=h.app().job_id, ctx=h.ctx,
                                             force=True)
        assert 15 <= len(out) <= 20 and not any(r.source_type == "CANDIDATE_AI" for r in out)
    after = _rows(h, sid)
    assert [r[6] for r in after] == [r[6] for r in before]  # deterministic for the same session


def test_common_bank_mode_is_unchanged(make_harness):
    h2 = make_harness(recruitment_mailbox="careers@vtab-test.example", approver_allowlist=[ADMIN],
                      scheduling_admin_allowlist=[ADMIN], scheduling_enabled=True,
                      scheduling_recruiter_confirmation=True, meeting_provider="jitsi",
                      interview_question_source="common_bank")
    sid = _booked_session(h2)
    rows = _rows(h2, sid)
    assert rows and all(r[4].startswith(("COMMON", "CANDIDATE_SPECIFIC")) for r in rows)
    assert all(r[1] is None for r in rows)
