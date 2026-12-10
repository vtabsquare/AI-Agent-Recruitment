"""Live Jitsi interview workflow: Google Meet replacement, role links, RBAC, real-time flow, AI scoring & report."""
from __future__ import annotations

import asyncio
import base64
import json
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import (
    Interview,
    InterviewAnswer,
    InterviewAuditEvent,
    InterviewQuestion,
    InterviewReport,
    InterviewSession,
    SessionQuestionSet,
)
from app.interview import live_interview
from app.interview.common_bank import ensure_common_question_bank
from app.interview.live_evaluator import evaluate_answer_against_kb, fallback_semantic_score, score_from_pct
from app.interview.live_events import SessionEventBroker, sse_stream
from app.web import create_app

ADMIN = "vitabsquare@gmail.com"
CAND = "live.cand@example.org"


def _next_weekday(days_ahead: int = 3) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


@pytest.fixture
def h(make_harness):
    return make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        scheduling_enabled=True,
        meeting_provider="jitsi",
    )


def _book(h, *, subject: str = "Application - Data Analyst", resume_text: str | None = None):
    kw = {"sender": CAND, "sender_name": "Kavya Iyer", "subject": subject, "body": f"Applying for {subject}."}
    if resume_text is not None:
        kw["resume_text"] = resume_text
    h.apply(**kw)
    h.run()
    app = h.app()
    admin_mail = h.outbox("sched_admin_availability", to=ADMIN)[0]
    admin_tok = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html).group(1)
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    assert client.post("/scheduling/admin", data={"token": admin_tok, "opt1_checked": "1",
                                                  "opt1_date": _next_weekday(3), "opt1_time": "10:00"}).status_code == 200
    h.run()
    offer = h.outbox("sched_candidate_offer", to=CAND)[0]
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", offer.body_html).group(1)
    assert client.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1",
                                                      "candidate_tz": "Asia/Kolkata"}).status_code == 200
    h.run()
    with h.ctx.db.session() as s:
        iv = s.scalar(select(Interview).where(Interview.application_id == app.id))
        sess = s.scalar(select(InterviewSession).where(InterviewSession.interview_id == iv.id))
        assert iv.status == "SCHEDULED" and sess is not None
        return app, iv, sess


def _tokens(h, iv):
    cand_tok = re.search(r"/interview/live/candidate\?token=(INT-[^\"&\s]+)", iv.meet_url).group(1)
    rec_mail = h.outbox("sched_interviewer_confirmation_live")[0]
    rec_tok = re.search(r"/interview/recruiter/[^?]+\?token=(REC-[^\"&\s]+)", rec_mail.body_text).group(1)
    return cand_tok, rec_tok


def _client(h):
    return TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))


# --------------------------------------------------------------------------- 1. Google Meet replacement + links
def test_booking_provisions_jitsi_room_and_separate_role_links(h):
    app, iv, sess = _book(h)
    assert "meet.google.com" not in (iv.meet_url or "")
    assert "/interview/live/candidate?token=INT-" in iv.meet_url
    assert sess.jitsi_room_name.startswith("vtab-") and sess.meeting_status == "SCHEDULED"

    cand_mail = h.outbox("sched_candidate_confirmation_live", to=CAND)
    assert len(cand_mail) == 1
    assert "/interview/live/candidate?token=INT-" in cand_mail[0].body_text
    assert "REC-" not in cand_mail[0].body_text and "REC-" not in cand_mail[0].body_html
    assert "/interview/recruiter/" not in cand_mail[0].body_text
    assert not h.outbox("sched_candidate_confirmation", to=CAND)  # legacy Google Meet template not used

    rec_mail = h.outbox("sched_interviewer_confirmation_live")
    assert rec_mail and all(m.to_addr != CAND for m in rec_mail)
    assert f"/interview/recruiter/{sess.id}?token=REC-" in rec_mail[0].body_text

    # calendar event still created for time-blocking (without a Google Meet room being required)
    assert iv.calendar_event_id and h.ctx.calendar.get_event(iv.calendar_event_id)["status"] != "cancelled"


def test_common_question_bank_assigned_with_reference_answers(h):
    app, iv, sess = _book(h)
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sess.id)
        assert sess.selected_set == "COMMON"
        rows = list(s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sess.id)).all())
        assert len(rows) >= 5
        assert all(r.reference_answer and r.expected_key_points for r in rows)
        assert all(r.live_status == "PENDING" and not r.recruiter_checked for r in rows)
        assert not any("[Set A]" in r.question_text or "[Set B]" in r.question_text for r in rows)
        assert len({r.question_text for r in rows}) == len(rows)

        plan = ensure_common_question_bank(s, job_id=app.job_id)
        qs = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())
        assert plan.question_set == "COMMON" and len(qs) >= 8
        assert all(q.reference_answer and q.expected_key_points for q in qs)
        assert not any("Explain the core purpose and key concepts of" in q.question_text for q in qs)
        assert not any((q.reference_answer or "").startswith("A strong answer for a ") for q in qs)
        n = len(qs)
        ensure_common_question_bank(s, job_id=app.job_id)  # idempotent
        assert len(list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())) == n


# --------------------------------------------------------------------------- 2. RBAC + JWT roles
def test_rbac_candidate_and_recruiter_links_are_separated(h):
    app, iv, sess = _book(h)
    cand_tok, rec_tok = _tokens(h, iv)
    c = _client(h)
    assert c.get(f"/interview/recruiter/{sess.id}?token={cand_tok}").status_code == 403
    assert c.get(f"/interview/recruiter/{sess.id}/monitor?token={cand_tok}").status_code == 403
    assert c.get(f"/dashboard?token={cand_tok}").status_code == 403
    assert c.get(f"/api/interviews/{sess.id}/report?token={cand_tok}").status_code == 403
    assert c.get(f"/api/interviews/{sess.id}/live/report?token={cand_tok}").status_code == 403
    assert c.post(f"/api/interviews/{sess.id}/live/end?token={cand_tok}").status_code == 403
    q1 = None
    with h.ctx.db.session() as s:
        q1 = s.scalar(select(SessionQuestionSet.question_id).where(SessionQuestionSet.interview_session_id == sess.id,
                                                                    SessionQuestionSet.sequence == 1))
    assert c.post(f"/api/interviews/{sess.id}/live/questions/{q1}/launch?token={cand_tok}").status_code == 403
    # recruiter token cannot act as the candidate, nor open the legacy candidate workspace endpoints
    r = _client(h)
    assert r.post(f"/api/interviews/{sess.id}/live/answers?token={rec_tok}", json={"question_id": q1, "answer_text": "x"}).status_code == 403
    assert r.get(f"/api/interviews/{sess.id}/workspace?token={rec_tok}").status_code == 403
    assert r.get(f"/interview/live/candidate?token={rec_tok}").status_code == 403
    # both pages render for their own role
    assert r.get(f"/interview/recruiter/{sess.id}?token={rec_tok}").status_code == 200
    assert r.get(f"/interview/recruiter/{sess.id}/monitor?token={rec_tok}").status_code == 200
    page = _client(h).get(f"/interview/live/candidate?token={cand_tok}")
    assert page.status_code == 200 and "Candidate Screen" in page.text
    # candidate state never contains reference answers / scores / audit
    st = _client(h).get(f"/api/interviews/{sess.id}/live/state?token={cand_tok}").json()
    assert "questions" not in st and "audit" not in st and "scores" not in st
    # token for another session is rejected
    assert r.get(f"/interview/recruiter/IVW-OTHER?token={rec_tok}").status_code == 403


def _jwt_payload(jwt: str) -> dict:
    part = jwt.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def test_jitsi_jwt_moderator_flags(h):
    h.ctx.settings.jitsi_app_id = "vtab-app"
    h.ctx.settings.jitsi_jwt_secret = "jwt-secret-" + "y" * 30
    app, iv, sess = _book(h)
    cand_tok, rec_tok = _tokens(h, iv)
    c = _client(h)
    cj = c.get(f"/api/interviews/{sess.id}/live/state?token={cand_tok}").json()["jitsi"]
    rj = c.get(f"/api/interviews/{sess.id}/live/state?token={rec_tok}").json()["jitsi"]
    assert _jwt_payload(cj["jwt"])["context"]["user"]["moderator"] is False
    assert _jwt_payload(rj["jwt"])["context"]["user"]["moderator"] is True
    assert _jwt_payload(rj["jwt"])["room"] == sess.jitsi_room_name


# --------------------------------------------------------------------------- 3. full live loop + report
def test_live_interview_end_to_end_scoring_checklist_proctoring_and_report(h):
    app, iv, sess = _book(h)
    sid = sess.id
    cand_tok, rec_tok = _tokens(h, iv)
    rec, cand = _client(h), _client(h)
    R = lambda p: f"/api/interviews/{sid}/live{p}?token={rec_tok}"  # noqa: E731
    C = lambda p: f"/api/interviews/{sid}/live{p}?token={cand_tok}"  # noqa: E731

    st = rec.get(R("/state")).json()
    assert st["meeting_status"] == "SCHEDULED" and st["active_question"] is None
    assert rec.post(R("/meeting-status"), json={"status": "LIVE"}).json()["meeting_status"] == "LIVE"
    qs = st["questions"]
    verbal_qs = [q for q in qs if q.get("question_mode", "VERBAL") == "VERBAL"]
    q1, q2 = verbal_qs[0], verbal_qs[1]

    # candidate cannot answer before a question is launched
    assert cand.post(C("/answers"), json={"question_id": q1["question_id"], "answer_text": "hi"}).status_code == 400

    # Launch Q1 -> candidate sees it (without reference answer)
    assert rec.post(R(f"/questions/{q1['question_id']}/launch")).status_code == 200
    cst = cand.get(C("/state")).json()
    assert cst["active_question"]["question_id"] == q1["question_id"]
    assert "reference_answer" not in cst["active_question"]

    # strong answer (paraphrase of the KB reference) -> Correct
    good = q1["reference_answer"]
    r = cand.post(C("/answers"), json={"question_id": q1["question_id"], "answer_text": good})
    assert r.status_code == 200 and r.json()["status"] == "SUBMITTED"
    assert "score_out_of_10" not in r.json() and "semantic_match_pct" not in r.json()
    # double submit is idempotent
    assert cand.post(C("/answers"), json={"question_id": q1["question_id"], "answer_text": good}).json()["status"] == "ALREADY_SUBMITTED"
    # cannot relaunch an answered question
    assert rec.post(R(f"/questions/{q1['question_id']}/launch")).status_code == 400

    # Launch Q2, weak answer -> Wrong 0/10
    assert rec.post(R(f"/questions/{q2['question_id']}/launch")).status_code == 200
    # answering a non-active question is rejected
    assert cand.post(C("/answers"), json={"question_id": q1["question_id"], "answer_text": "x y z"}).status_code == 400
    assert cand.post(C("/answers"), json={"question_id": q2["question_id"], "answer_text": "I am not sure."}).status_code == 200

    st = rec.get(R("/state")).json()
    a1 = next(q for q in st["questions"] if q["question_id"] == q1["question_id"])["answer"]
    a2 = next(q for q in st["questions"] if q["question_id"] == q2["question_id"])["answer"]
    assert a1["result"] == "Correct" and a1["score_out_of_10"] in (7, 8, 9) and a1["semantic_match_pct"] >= 70
    assert a1["evaluation_mode"] == "fallback"
    assert a2["result"] == "Wrong" and a2["score_out_of_10"] == 0
    assert st["scores"]["total_score"] == a1["score_out_of_10"] and st["scores"]["max_score"] == 20

    # recruiter review keeps the raw AI score
    assert rec.post(R(f"/answers/{a2['answer_id']}/review"), json={"note": "Partially explained verbally", "override_score": 5}).status_code == 200
    with h.ctx.db.session() as s:
        ans = s.get(InterviewAnswer, a2["answer_id"])
        assert ans.score_out_of_10 == 0 and ans.recruiter_override_score == 5 and ans.evaluation_result == "Wrong"

    # checklist tick / untick
    r = rec.post(R(f"/questions/{q1['question_id']}/check"), json={"checked": True}).json()
    assert r["is_checked"] is True and r["live_status"] == "COMPLETED"
    r = rec.post(R(f"/questions/{q1['question_id']}/check"), json={"checked": False}).json()
    assert r["is_checked"] is False and r["live_status"] == "ANSWERED"
    rec.post(R(f"/questions/{q1['question_id']}/check"), json={"checked": True})

    # tab-switch proctoring: 1-2 warnings, 3rd is a violation
    actions = []
    for _ in range(3):
        live_interview._LAST_PROCTOR.clear()
        actions.append(cand.post(C("/proctor-event"), json={"event_type": "TAB_SWITCH"}).json())
    assert [a["action"] for a in actions] == ["WARN", "WARN", "FLAG"]
    assert actions[-1]["violation_count"] == 3
    # immediate duplicate (blur + visibilitychange) is counted once
    assert cand.post(C("/proctor-event"), json={"event_type": "WINDOW_BLUR"}).json()["action"] == "DEDUPED"

    # audit trail contains every mandatory event type
    audit = {e["action"] for e in rec.get(R("/state")).json()["audit"]}
    for ev in ("MEETING_STARTED", "QUESTION_LAUNCHED", "ANSWER_SUBMITTED", "AI_SCORE_COMPUTED", "QUESTION_CHECKED",
               "QUESTION_UNCHECKED", "TAB_SWITCH_WARNING", "TAB_SWITCH_VIOLATION", "ANSWER_REVIEWED"):
        assert ev in audit, ev

    # End interview -> Live Ended + report + PDF
    r = rec.post(R("/end")).json()
    assert r["meeting_status"] == "LIVE_ENDED" and r["report_id"]
    assert rec.post(R("/end")).json().get("already_ended") is True
    rep = rec.get(R("/report")).json()["live_interview"]
    assert rep["questions_presented"] == 2 and rep["questions_answered"] == 2
    assert rep["total_score"] == a1["score_out_of_10"] and rep["max_score"] == 20
    assert rep["proctoring"]["tab_switch_count"] == 3 and rep["proctoring"]["flagged"] is True
    assert rep["checklist"]["checked"] == 1
    assert rep["recommendation"] in {"FIT", "NEEDS FURTHER TECHNICAL EVALUATION", "NOT FIT"}
    pdf = rec.get(f"/dashboard/{app.id}/interview/{sid}/live-report.pdf")
    assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")
    assert rec.get(f"/dashboard/{app.id}/interview/{sid}/report.pdf").status_code == 200  # legacy PDF still works
    with h.ctx.db.session() as s:
        s_obj = s.get(InterviewSession, sid)
        assert s_obj.meeting_status == "LIVE_ENDED" and s_obj.jitsi_room_closed
        assert s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sid)) is not None
        assert s.scalar(select(InterviewAuditEvent).where(InterviewAuditEvent.interview_session_id == sid,
                                                          InterviewAuditEvent.event_type == "MEETING_ENDED"))
    # after the end nothing can be launched / submitted, and the candidate sees the room closed
    assert rec.post(R(f"/questions/{qs[2]['question_id']}/launch")).status_code == 409
    cst = cand.get(C("/state")).json()
    assert cst["meeting_status"] == "LIVE_ENDED" and cst["jitsi"] is None
    # dashboard shows the live report
    assert "Download Live AI Evaluation PDF" in rec.get(f"/dashboard/{app.id}").text


def test_voice_answer_upload_and_auto_terminate(h):
    h.ctx.settings.live_auto_terminate_on_violations = True
    h.ctx.settings.live_tab_switch_warning_limit = 2
    app, iv, sess = _book(h)
    sid = sess.id
    cand_tok, rec_tok = _tokens(h, iv)
    c = _client(h)
    st = c.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()
    q1 = st["questions"][0]["question_id"]
    c.post(f"/api/interviews/{sid}/live/questions/{q1}/launch?token={rec_tok}")
    up = c.post(f"/api/interviews/{sid}/live/audio?token={cand_tok}&question_id={q1}", content=b"\x1aE\xdf\xa3fakewebm",
                headers={"Content-Type": "audio/webm"})
    assert up.status_code == 200 and up.json()["artifact_id"].startswith("AUD-")
    art = up.json()["artifact_id"]
    r = c.post(f"/api/interviews/{sid}/live/answers?token={cand_tok}", json={"question_id": q1, "answer_text": "",
                                                                              "audio_artifact_id": art})
    assert r.status_code == 200
    audio = c.get(f"/api/interviews/{sid}/live/audio/{art}?token={rec_tok}")
    assert audio.status_code == 200 and audio.content.startswith(b"\x1aE")
    assert c.get(f"/api/interviews/{sid}/live/audio/{art}?token={cand_tok}").status_code == 403
    with h.ctx.db.session() as s:
        a = s.scalar(select(InterviewAnswer).where(InterviewAnswer.interview_session_id == sid))
        assert a.answer_source == "VOICE" and a.audio_artifact_id == art and a.evaluation_result == "Wrong"
    for _ in range(2):
        live_interview._LAST_PROCTOR.clear()
        res = c.post(f"/api/interviews/{sid}/live/proctor-event?token={cand_tok}", json={"event_type": "TAB_SWITCH"}).json()
    assert res["action"] == "TERMINATED"
    assert c.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()["meeting_status"] == "LIVE_ENDED"


# --------------------------------------------------------------------------- 4. rubric + evaluator
@pytest.mark.parametrize("pct,score,result", [
    (100, 9, "Correct"), (92, 9, "Correct"), (90, 9, "Correct"), (89.9, 8, "Correct"), (84, 8, "Correct"),
    (80, 8, "Correct"), (79.5, 7, "Correct"), (70, 7, "Correct"), (69.9, 0, "Wrong"), (69, 0, "Wrong"), (0, 0, "Wrong"),
])
def test_scoring_rubric_thresholds(pct, score, result):
    assert score_from_pct(pct) == (score, result)


def test_fallback_evaluator_semantics():
    kps = ["add indexes to speed up lookups", "cache frequent query results", "partition large tables"]
    ref = "Use indexes to speed up lookups, caching for frequent results and partitioning for large tables."
    good = fallback_semantic_score("I would add proper indexes so lookups are fast, cache the frequent query results "
                                   "in memory and partition the very large tables by date.", ref, kps)
    bad = fallback_semantic_score("I would ask my manager what to do.", ref, kps)
    assert good.result == "Correct" and good.evaluation_mode == "fallback"
    assert bad.result == "Wrong" and bad.score_out_of_10 == 0
    assert fallback_semantic_score("", ref, kps).semantic_match_pct == 0.0


def test_llm_evaluator_used_when_active_and_falls_back_on_error():
    class FakeLLM:
        active = True

        def __init__(self, pct=None, boom=False):
            self.pct, self.boom = pct, boom

        def generate_structured(self, name, content, schema):
            if self.boom:
                raise RuntimeError("quota")
            assert name == "live_answer_evaluation_v1" and "candidate_answer" in content
            return schema(semantic_match_pct=self.pct, matched_points=["a"], missing_points=[], feedback="ok")

    ev = evaluate_answer_against_kb(question="q", answer="some answer", reference_answer="r", key_points=["a"], llm=FakeLLM(84))
    assert (ev.score_out_of_10, ev.result, ev.evaluation_mode) == (8, "Correct", "llm_semantic")
    ev = evaluate_answer_against_kb(question="q", answer="some answer", reference_answer="r", key_points=["a"],
                                    llm=FakeLLM(boom=True))
    assert ev.evaluation_mode == "fallback"


# --------------------------------------------------------------------------- 5. real-time hub
def test_event_broker_audience_filtering_and_replay():
    b = SessionEventBroker()
    qc = b.subscribe("S1", "candidate")
    qr = b.subscribe("S1", "recruiter")
    b.publish("S1", "QUESTION_LAUNCHED", {"question_id": "Q1"})
    m2 = b.publish("S1", "ANSWER_EVALUATED", {"score_out_of_10": 9})
    b.publish("S2", "QUESTION_LAUNCHED", {"question_id": "OTHER"})
    cand_events = [qc.get_nowait()["event"] for _ in range(qc.qsize())]
    rec_events = [qr.get_nowait()["event"] for _ in range(qr.qsize())]
    assert cand_events == ["QUESTION_LAUNCHED"]
    assert rec_events == ["QUESTION_LAUNCHED", "ANSWER_EVALUATED"]
    replay = b.subscribe("S1", "recruiter", last_event_id=m2["id"] - 1)
    assert replay.get_nowait()["event"] == "ANSWER_EVALUATED"


def test_sse_stream_formats_events():
    b = SessionEventBroker()

    async def run():
        out = []
        gen = sse_stream("S9", "candidate", broker=b, max_seconds=0.5, heartbeat_seconds=60)
        out.append(await gen.__anext__())  # retry hint
        b.publish("S9", "QUESTION_LAUNCHED", {"prompt": "Explain joins"})
        b.publish("S9", "AUDIT_EVENT", {"x": 1})  # recruiter-only: filtered
        async for chunk in gen:
            out.append(chunk)
        return "".join(out)

    text = asyncio.run(run())
    assert "event: QUESTION_LAUNCHED" in text and "Explain joins" in text and "AUDIT_EVENT" not in text
    assert b.subscriber_count("S9") == 0


# --------------------------------------------------------------------------- 6. backward compatibility
def test_google_meet_provider_still_supported(make_harness):
    h = make_harness(recruitment_mailbox=ADMIN, approver_allowlist=[ADMIN], scheduling_admin_allowlist=[ADMIN],
                     scheduling_enabled=True)  # default provider = google_meet
    assert h.settings.meeting_provider == "google_meet"
    h.apply(sender=CAND, sender_name="Kavya Iyer", subject="Application - Data Analyst", body="Applying.")
    h.run()
    app = h.app()
    admin_tok = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", h.outbox("sched_admin_availability", to=ADMIN)[0].body_html).group(1)
    c = _client(h)
    c.post("/scheduling/admin", data={"token": admin_tok, "opt1_checked": "1", "opt1_date": _next_weekday(4), "opt1_time": "11:00"})
    h.run()
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", h.outbox("sched_candidate_offer", to=CAND)[0].body_html).group(1)
    c.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1", "candidate_tz": "Asia/Kolkata"})
    h.run()
    with h.ctx.db.session() as s:
        iv = s.scalar(select(Interview).where(Interview.application_id == app.id))
        assert iv.meet_url.startswith("https://meet.google.com/")
        assert s.scalar(select(InterviewSession).where(InterviewSession.interview_id == iv.id)) is None
    assert h.outbox("sched_candidate_confirmation", to=CAND)
    assert not h.outbox("sched_candidate_confirmation_live")


def test_all_questions_loaded_multi_role_common_bank_and_recruiter_email(make_harness):
    """Verify: (1) >15 / ALL role questions loaded without regeneration, (2) multi-role separation,
    (3) Common Question Bank UI has no Set A/B split, (4) Recruiter Screen shows KB reference answer open,
    and (5) registered recruiter admin receives the Jitsi notification email for the same room."""
    recruiter_admin = "recruiter-admin@vtab.example"
    h = make_harness(
        recruitment_mailbox=ADMIN,
        approver_allowlist=[ADMIN, recruiter_admin],
        scheduling_admin_allowlist=[ADMIN, recruiter_admin],
        scheduling_enabled=True,
        meeting_provider="jitsi",
    )
    py_resume = (
        "Kavya Iyer - Python Developer\n"
        "Email: kavya@candidate.example | Experience: 4 years\n"
        "Summary: Python Developer with 4 years of experience in backend development, REST APIs, Django, Flask, FastAPI, SQL, PostgreSQL, Git, Docker, pytest, CI/CD.\n"
        "Skills: Python, Django, Flask, FastAPI, REST APIs, Object-Oriented Programming, OOP, "
        "SQL, PostgreSQL, Git, Backend Development, Docker, pytest, CI/CD, Pandas, NumPy\n"
        "Experience:\n"
        "- Built and maintained scalable Python backend services and REST APIs using Django, Flask, and FastAPI.\n"
        "- Designed relational database schemas and optimized SQL queries in PostgreSQL.\n"
        "- Wrote automated unit and integration tests using pytest and configured CI/CD pipelines with Docker and Git.\n"
        "- Collaborated with frontend and product teams to deliver reliable backend APIs.\n"
        "Projects: Built microservices in FastAPI and Django with PostgreSQL, automated CI/CD and pytest suites.\n"
        "Education: B.E. Computer Science\n"
    )
    app, iv, sess = _book(h, subject="Application - Python Developer", resume_text=py_resume)
    cand_tok, rec_tok = _tokens(h, iv)
    c = _client(h)

    # Registered recruiter admin (even when it equals the recruitment mailbox) also receives the recruiter Jitsi link
    admin_mails = h.outbox("sched_interviewer_confirmation_live", to=recruiter_admin)
    assert len(admin_mails) == 1
    assert f"/interview/recruiter/{sess.id}?token=REC-" in admin_mails[0].body_text
    self_mailbox_mails = h.outbox("sched_interviewer_confirmation_live", to=ADMIN)
    assert len(self_mailbox_mails) == 1
    assert f"/interview/recruiter/{sess.id}?token=REC-" in self_mailbox_mails[0].body_text

    # All generated Python Developer questions are loaded with realistic KB reference answers
    st = c.get(f"/api/interviews/{sess.id}/live/state?token={rec_tok}").json()
    assert len(st["questions"]) >= 8
    assert all(q.get("reference_answer") for q in st["questions"])
    assert any("list" in q["prompt"].lower() and "tuple" in q["prompt"].lower() for q in st["questions"])
    assert any("django" in q["prompt"].lower() for q in st["questions"])

    # Re-opening live state does not regenerate or duplicate questions
    st2 = c.get(f"/api/interviews/{sess.id}/live/state?token={rec_tok}").json()
    assert [q["question_id"] for q in st["questions"]] == [q["question_id"] for q in st2["questions"]]

    # Review Update Part 1 / Section 3.3: Recruiter Screen 1 keeps the expected answer COLLAPSED by default
    s1_html = c.get(f"/interview/recruiter/{sess.id}?token={rec_tok}").text
    assert '<details class="ref" open' not in s1_html and "View Expected Answer" in s1_html

    # Admin Common Question Bank UI has no Set A / Set B split and shows KB reference answers
    for role_id in ("JOB-PYTHON-DEV", "JOB-DATA-ANALYST", "JOB-DATA-ENGINEER"):
        pg = c.get(f"/admin/kb/{role_id}/questions")
        assert pg.status_code == 200
        assert "Common Question Bank" in pg.text
        assert "?qset=A" not in pg.text and "?qset=B" not in pg.text
        assert "KB Reference Answer:" in pg.text

    # Adding a question to the Common Question Bank persists with a KB reference answer
    add_res = c.post(
        "/admin/kb/JOB-PYTHON-DEV/questions",
        data={
            "question_set": "COMMON",
            "bank_type": "STANDARD",
            "difficulty": "INTERMEDIATE",
            "competency": "python",
            "question_text": "Explain how Python asyncio event loops schedule coroutines.",
            "reference_answer": "An asyncio event loop schedules coroutines as Tasks and yields control at await points.",
        },
        follow_redirects=False,
    )
    assert add_res.status_code == 303
    pg_after = c.get("/admin/kb/JOB-PYTHON-DEV/questions").text
    assert "Explain how Python asyncio event loops schedule coroutines." in pg_after
    assert "An asyncio event loop schedules coroutines as Tasks and yields control at await points." in pg_after


def test_single_jitsi_session_guard_and_idempotent_presence(h):
    """Verify single-tab Jitsi lock, unload cleanup, named Screen 1 target, and idempotent presence tracking."""
    from app.db.models import InterviewAuditEvent, InterviewParticipant
    app, iv, sess = _book(h)
    cand_tok, rec_tok = _tokens(h, iv)
    c = _client(h)

    rec_html = c.get(f"/interview/recruiter/{sess.id}?token={rec_tok}").text
    cand_html = c.get(f"/interview/live/candidate?token={cand_tok}").text
    mon_html = c.get(f"/interview/recruiter/{sess.id}/monitor?token={rec_tok}").text
    for html in (rec_html, cand_html):
        assert "L.joinOnce(" in html
        assert "BroadcastChannel" in html
        assert "disposeJitsi" in html
        assert "pagehide" in html
    assert f'target="vtab-screen1-{sess.id}"' in mon_html

    # Repeated joined calls (e.g., refresh/reconnect) do not create duplicate participants or audit rows
    assert c.post(f"/api/interviews/{sess.id}/live/presence?token={rec_tok}", json={"state": "joined"}).json() == {"present": True}
    assert c.post(f"/api/interviews/{sess.id}/live/presence?token={rec_tok}", json={"state": "joined"}).json() == {"present": True, "deduped": True}
    assert c.post(f"/api/interviews/{sess.id}/live/presence?token={cand_tok}", json={"state": "joined"}).json() == {"present": True}
    assert c.post(f"/api/interviews/{sess.id}/live/presence?token={cand_tok}", json={"state": "joined"}).json() == {"present": True, "deduped": True}

    with h.ctx.db.session() as s:
        parts = list(s.scalars(select(InterviewParticipant).where(InterviewParticipant.interview_session_id == sess.id)).all())
        rec_parts = [p for p in parts if p.role == "RECRUITER"]
        cand_parts = [p for p in parts if p.role == "CANDIDATE"]
        assert len(rec_parts) == 1
        assert len(cand_parts) == 1
        joined_evs = list(s.scalars(select(InterviewAuditEvent).where(
            InterviewAuditEvent.interview_session_id == sess.id,
            InterviewAuditEvent.event_type == "PARTICIPANT_JOINED",
        )).all())
        assert len(joined_evs) == 2


def test_15s_timer_unanswered_scoring_fit_pdf_email_and_dashboard_ui(h):
    """Verify: 15s server-authoritative timer & expiry masking, unanswered=0/10 out of all asked questions,
    FIT/NOT FIT recommendation, PDF content, automatic recruiter email with PDF attached, and removed dashboard UI."""
    from datetime import timedelta
    from app.db.models import EmailOutbox, SessionQuestionSet
    from app.integrations.sim_mail import parse_rfc822

    app, iv, sess = _book(h)
    cand_tok, rec_tok = _tokens(h, iv)
    c = _client(h)
    sid = sess.id
    qs = c.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()["questions"]
    assert len(qs) >= 10

    # Launch 10 verbal questions; Q1 expires after 20s (rejected with 400, marked UNANSWERED),
    # Q2 strong, Q3 wrong, Q4-Q10 unanswered -> 10 asked, 2 answered, 8 unanswered
    verbal_only = [q for q in qs if q.get("question_mode") == "VERBAL"]
    for i in range(10):
        q = verbal_only[i]
        res = c.post(f"/api/interviews/{sid}/live/questions/{q['question_id']}/launch?token={rec_tok}")
        assert res.status_code == 200
        launched = res.json()
        assert launched["display_seconds"] == 180 and launched["expires_at"]
        if i == 0:
            # Simulate 20s timer expiry on server -> candidate refresh masks prompt and submission is rejected (400)
            with h.ctx.db.session() as s:
                row0 = s.scalar(select(SessionQuestionSet).where(
                    SessionQuestionSet.interview_session_id == sid,
                    SessionQuestionSet.question_id == q["question_id"],
                ))
                row0.expires_at = row0.launched_at - timedelta(seconds=1)
            cst_exp = c.get(f"/api/interviews/{sid}/live/state?token={cand_tok}").json()["active_question"]
            assert cst_exp["expired"] is True and cst_exp["remaining_seconds"] == 0 and cst_exp["prompt"] == ""
            ans_txt = " ".join(q.get("expected_key_points") or []) + " " + (q.get("reference_answer") or "")
            assert c.post(f"/api/interviews/{sid}/live/answers?token={cand_tok}",
                          json={"question_id": q["question_id"], "answer_text": ans_txt}).status_code == 400
        elif i == 1:
            ans_txt = " ".join(q.get("expected_key_points") or []) + " " + (q.get("reference_answer") or "")
            assert c.post(f"/api/interviews/{sid}/live/answers?token={cand_tok}",
                          json={"question_id": q["question_id"], "answer_text": ans_txt}).status_code == 200
        elif i == 2:
            assert c.post(f"/api/interviews/{sid}/live/answers?token={cand_tok}",
                          json={"question_id": q["question_id"], "answer_text": "Not sure."}).status_code == 200

    # End interview -> evaluate all 10 questions (8 UNANSWERED = 0/10) -> NOT FIT + PDF + email attachment
    end_res = c.post(f"/api/interviews/{sid}/live/end?token={rec_tok}")
    assert end_res.status_code == 200
    h.run()  # flush outbox

    rep = c.get(f"/api/interviews/{sid}/live/report?token={rec_tok}").json()["live_interview"]
    assert rep["questions_presented"] == 10
    assert rep["questions_answered"] == 2
    assert rep["questions_unanswered"] == 8
    assert rep["max_score"] == 100
    assert rep["overall_pct"] == round(100.0 * rep["total_score"] / 100.0, 1)
    assert rep["overall_pct"] <= 20.0
    assert rep["recommendation"] == "NOT FIT"
    assert rep["ai_reason"] and rep["weaknesses"] and rep["missing_skills"]
    assert len(rep["per_question"]) == 10
    unans = [x for x in rep["per_question"] if x["status"] == "UNANSWERED"]
    assert len(unans) == 8 and all(x["marks"] == 0 for x in unans)

    # Recruiter email queued and sent with actual PDF attached
    with h.ctx.db.session() as s:
        ob = s.scalar(select(EmailOutbox).where(
            EmailOutbox.template_key == "live_evaluation_report",
            EmailOutbox.application_id == app.id,
        ))
        assert ob is not None and ob.status == "SENT" and ob.attachment_paths
    sent_files = sorted(h.settings.sim_outbox_dir.glob("*.eml"))
    assert sent_files
    parsed_msgs = [parse_rfc822(p.read_bytes(), p.name) for p in sent_files]
    eval_msgs = [m for m in parsed_msgs if "Final Interview Evaluation Report" in m.subject or "Live Interview AI Evaluation Report" in (m.body_text or "")]
    assert eval_msgs and eval_msgs[-1].attachments
    att = eval_msgs[-1].attachments[0]
    assert att.filename == f"live_interview_report_{sid}.pdf" and att.data.startswith(b"%PDF")

    # Dashboard no longer shows Recruiter Override or standalone Download PDF Report button
    dash_html = c.get(f"/dashboard/{app.id}").text
    assert "Recruiter Override:" not in dash_html
    assert ">Download PDF Report<" not in dash_html
    assert "Download Live AI Evaluation PDF" in dash_html


def test_verbal_and_coding_dynamic_switch_selection_and_scoring(h):
    """Verify Verbal + Coding generation, independent selection, dynamic Candidate editor switching,
    isolated Python sandbox coding evaluation, combined scoring, and PDF sections."""
    app, iv, sess = _book(h)
    cand_tok, rec_tok = _tokens(h, iv)
    rec, cand = _client(h), _client(h)
    sid = sess.id

    st = rec.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()
    verbal_qs = [q for q in st["questions"] if q.get("question_mode") == "VERBAL"]
    coding_qs = [q for q in st["questions"] if q.get("question_mode") == "CODING"]
    assert len(verbal_qs) > 15 and len(coding_qs) > 15

    # UI checks: Screen 1 & Screen 2 side-by-side top layout + Candidate Screen dynamic coding editor
    s1 = rec.get(f"/interview/recruiter/{sid}?token={rec_tok}").text
    s2 = rec.get(f"/interview/recruiter/{sid}/monitor?token={rec_tok}").text
    cs = cand.get(f"/interview/live/candidate?token={cand_tok}").text
    # Review Update Part 1 / Section 3: single-page list under the 5 required sections
    assert all(x in s1 for x in ("Technical Questions", "Scenario-Based Questions",
                                 "Previous Work Experience / Project-Based Questions", "Coding Questions",
                                 "Problem-Solving Questions", 'id="diffFilter"', "Launch Question"))
    assert "Prev" not in s1.split('id="questionPanel"', 1)[1].split("</div>", 1)[0]
    assert "VERBAL · TECHNICAL · SCENARIO QUESTIONS" in s2 and "CODING QUESTIONS" in s2 and 'id="qFilters"' in s2 and 'class="top-split"' in s2
    assert 'id="codeEditor"' in cs and 'id="codeLang"' in cs

    # Independent selection: select 2 verbal + 1 python coding question, but launch only 1 verbal + 1 coding
    py_coding = next((q for q in coding_qs if q.get("programming_language") == "python"), coding_qs[0])
    v1, v_unasked = verbal_qs[0], verbal_qs[1]
    sel = rec.post(f"/api/interviews/{sid}/live/select-questions?token={rec_tok}",
                   json={"question_ids": [v1["question_id"], v_unasked["question_id"], py_coding["question_id"]]})
    assert sel.status_code == 200 and sel.json()["selected_count"] == 3

    # 1. Launch Verbal Question -> 20s timer + VERBAL mode
    lv = rec.post(f"/api/interviews/{sid}/live/questions/{v1['question_id']}/launch?token={rec_tok}")
    assert lv.status_code == 200 and lv.json()["display_seconds"] == 180
    c_v1 = cand.get(f"/api/interviews/{sid}/live/state?token={cand_tok}").json()["active_question"]
    assert c_v1["question_mode"] == "VERBAL" and c_v1["display_seconds"] == 180
    ans_v1 = " ".join(v1.get("expected_key_points") or []) + " " + (v1.get("reference_answer") or "")
    assert cand.post(f"/api/interviews/{sid}/live/answers?token={cand_tok}",
                     json={"question_id": v1["question_id"], "answer_text": ans_v1}).status_code == 200

    # 2. Launch Coding Question -> 10m (600s) timer + CODING mode (reference_code hidden from candidate)
    lc = rec.post(f"/api/interviews/{sid}/live/questions/{py_coding['question_id']}/launch?token={rec_tok}")
    assert lc.status_code == 200 and lc.json()["display_seconds"] == 900
    c_cod = cand.get(f"/api/interviews/{sid}/live/state?token={cand_tok}").json()["active_question"]
    assert c_cod["question_mode"] == "CODING" and c_cod["display_seconds"] == 900 and "reference_code" not in (c_cod.get("coding") or {})
    ref_code = (py_coding.get("coding") or {}).get("reference_code") or "def solve(x):\n    return 0\n"
    sub_cod = cand.post(f"/api/interviews/{sid}/live/answers?token={cand_tok}", json={
        "question_id": py_coding["question_id"],
        "answer_text": ref_code,
        "submitted_code": ref_code,
        "submitted_language": py_coding.get("programming_language") or "python",
    })
    assert sub_cod.status_code == 200

    # Verify combined verbal + coding evaluation excludes selected-but-unasked v_unasked
    assert rec.post(f"/api/interviews/{sid}/live/end?token={rec_tok}").status_code == 200
    rep = rec.get(f"/api/interviews/{sid}/live/report?token={rec_tok}").json()["live_interview"]
    assert rep["selected_not_asked"] == 1
    assert rep["verbal_count"] == 1 and rep["coding_count"] == 1
    assert rep["verbal_max"] == 10 and rep["coding_max"] == 10 and rep["max_score"] == 20
    assert rep["coding_questions"][0]["code_evaluation"]["execution_status"] in {"sandbox_executed", "static_analysis"}
    pdf = rec.get(f"/dashboard/{app.id}/interview/{sid}/live-report.pdf")
    assert pdf.status_code == 200 and b"3A. Verbal Interview Evaluation" in pdf.content and b"3B. Coding Interview Evaluation" in pdf.content
    # Review Update Part 2: after the interview the AI Auto-Pilot routes the candidate (Manual Review / AI Hold ...)
    listing = rec.get("/dashboard").text
    assert "Manual Review" in listing or "AI Recommendation:" in listing
    detail_after = rec.get(f"/dashboard/{app.id}").text
    assert "Interview Completed" in detail_after and "COMPLETED" in detail_after


def test_strict_access_control_and_manual_media_defaults(h):
    """Verify Mic/Camera start OFF (no auto GUM), unauthorized third users get 403, and coding blocks audio."""
    from app.interview.tokens import sign_interview_token
    app, iv, sess = _book(h)
    cand_tok, rec_tok = _tokens(h, iv)
    rec, cand = _client(h), _client(h)
    sid = sess.id

    # Both Jitsi configs enforce initial muted state
    rj = rec.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()["jitsi"]
    cj = cand.get(f"/api/interviews/{sid}/live/state?token={cand_tok}").json()["jitsi"]
    assert rj["start_audio_muted"] is True and rj["start_video_muted"] is True and rj["disable_initial_gum"] is True
    assert cj["start_audio_muted"] is True and cj["start_video_muted"] is True and cj["disable_initial_gum"] is True

    # Frontend HTML enforces Mic/Video OFF on load and no automatic getUserMedia
    for html in (rec.get(f"/interview/recruiter/{sid}?token={rec_tok}").text,
                 cand.get(f"/interview/live/candidate?token={cand_tok}").text):
        assert "startWithAudioMuted: true" in html
        assert "startWithVideoMuted: true" in html
        assert "disableInitialGUM: true" in html
        assert "setAudio(true);" in html and "setVideo(true);" in html

    # Third unauthorized user (wrong email, even with valid HMAC secret) is blocked with 403
    rogue_cand = sign_interview_token(h.settings.approval_secret, prefix="INT", session_id=sid,
                                      application_id=app.id, subject_email="intruder@other.org", ttl_hours=2)
    rogue_rec = sign_interview_token(h.settings.approval_secret, prefix="REC", session_id=sid,
                                     application_id=app.id, subject_email="intruder-rec@other.org", ttl_hours=2)
    assert _client(h).get(f"/interview/live/candidate?token={rogue_cand}").status_code == 403
    assert _client(h).get(f"/api/interviews/{sid}/live/state?token={rogue_cand}").status_code == 403
    assert _client(h).get(f"/interview/recruiter/{sid}?token={rogue_rec}").status_code == 403
    assert _client(h).get(f"/api/interviews/{sid}/live/state?token={rogue_rec}").status_code == 403

    # Audio recording is rejected for coding questions
    st = rec.get(f"/api/interviews/{sid}/live/state?token={rec_tok}").json()
    coding_q = next(q for q in st["questions"] if q.get("question_mode") == "CODING")
    assert rec.post(f"/api/interviews/{sid}/live/questions/{coding_q['question_id']}/launch?token={rec_tok}").status_code == 200
    assert cand.post(f"/api/interviews/{sid}/live/audio?token={cand_tok}&question_id={coding_q['question_id']}",
                     content=b"RIFFxxxxWAVEfmt ", headers={"Content-Type": "audio/wav"}).status_code == 400
