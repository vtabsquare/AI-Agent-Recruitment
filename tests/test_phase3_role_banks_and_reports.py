"""Tests for Role-Based Question Banks, SQL/Java Sandbox, Audio Capture, Admin KB, and PDF Reports."""
from __future__ import annotations

import io
import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader
from sqlalchemy import select

from app.db.models import (
    Interview,
    InterviewQuestion,
    InterviewQuestionPlan,
    InterviewReport,
    RecordingArtifact,
    SessionCodingTask,
    SessionQuestionSet,
)
from app.interview.question_bank import ensure_role_question_bank
from app.interview.service import InterviewService
from app.web import create_app


def _next_weekday(days_ahead: int = 3) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


@pytest.fixture
def h(make_harness):
    return make_harness(
        recruitment_mailbox="vitabsquare@gmail.com",
        approver_allowlist=["vitabsquare@gmail.com"],
        scheduling_admin_allowlist=["vitabsquare@gmail.com"],
        scheduling_enabled=True,
    )


def _book_candidate(h, email: str, name: str, role_subject: str = "Application - Data Analyst", days_ahead: int = 3, resume_text: str | None = None):
    kw = {"sender": email, "sender_name": name, "subject": role_subject, "body": f"Applying for {role_subject}."}
    if resume_text:
        kw["resume_text"] = resume_text
    h.apply(**kw)
    h.run()
    with h.ctx.db.session() as s:
        from app.db.models import Application, Candidate
        cand = s.scalar(select(Candidate).where(Candidate.email == email))
        app = s.scalar(select(Application).where(Application.candidate_id == cand.id))
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[-1]
    admin_tok = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html).group(1)
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    d1 = _next_weekday(days_ahead)
    assert client.post(
        "/scheduling/admin",
        data={"token": admin_tok, "opt1_checked": "1", "opt1_date": d1, "opt1_time": "10:00"},
    ).status_code == 200
    h.run()
    cand_mail = h.outbox("sched_candidate_offer", to=email)[-1]
    cand_tok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", cand_mail.body_html).group(1)
    assert client.post(
        "/scheduling/candidate",
        data={"token": cand_tok, "selection": "option_1", "candidate_tz": "Asia/Kolkata"},
    ).status_code == 200
    h.run()
    with h.ctx.db.session() as s:
        iv = s.scalar(select(Interview).where(Interview.application_id == app.id))
        assert iv is not None and iv.status == "SCHEDULED"
    return app, iv


def test_role_question_bank_generated_once_reused_shuffled_and_persisted(h):
    with h.ctx.db.session() as s:
        plan, assessments = ensure_role_question_bank(s, job_id="JOB-DATA-ANALYST")
        qs = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())
        bank_a = [q for q in qs if q.bank_type == "STANDARD"]
        bank_b = [q for q in qs if q.bank_type == "PRACTICAL"]
        assert len(bank_a) == 50
        assert len(bank_b) == 50
        assert len(assessments) >= 5
        # Calling again does not duplicate questions
        plan2, _ = ensure_role_question_bank(s, job_id="JOB-DATA-ANALYST")
        assert plan2.id == plan.id
        qs2 = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())
        assert len(qs2) == 100

    app1, iv1 = _book_candidate(h, "rb1@example.org", "Riya Nair", days_ahead=3)
    app2, iv2 = _book_candidate(h, "rb2@example.org", "Arjun Mehta", days_ahead=6)
    with h.ctx.db.session() as s:
        svc = InterviewService(h.ctx)
        s1, t1, _ = svc.create_session_for_interview(s, interview_id=iv1.id, send_invitation=False)
        s2, t2, _ = svc.create_session_for_interview(s, interview_id=iv2.id, send_invitation=False)
        qset1 = list(s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == s1.id).order_by(SessionQuestionSet.sequence)).all())
        qset2 = list(s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == s2.id).order_by(SessionQuestionSet.sequence)).all())
        assert len(qset1) == 15
        assert len(qset2) == 15
        # Zero duplicates within a session
        assert len({q.question_text for q in qset1}) == 15
        # Balanced difficulty
        diffs = {q.difficulty for q in qset1}
        assert {"BASIC", "INTERMEDIATE", "ADVANCED"}.issubset(diffs)
        # Shuffled across candidates
        assert [q.question_id for q in qset1] != [q.question_id for q in qset2]
        sid1 = s1.id

    # Page refresh reuses saved questions without regenerating
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    ws1 = client.get(f"/api/interviews/{sid1}/workspace?token={t1}").json()
    ws2 = client.get(f"/api/interviews/{sid1}/workspace?token={t1}").json()
    assert ws1["current_question"]["id"] == ws2["current_question"]["id"]


def test_sql_dialects_draft_restore_audio_admin_kb_and_pdf_report(h):
    h.ctx.settings.interview_recording_enabled = True
    app, iv = _book_candidate(h, "sqlcand@example.org", "Karan Verma")
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # Admin KB question bank management
    r_qpage = client.get("/admin/kb/JOB-DATA-ANALYST/questions")
    assert r_qpage.status_code == 200
    assert "Verbal Question Bank" in r_qpage.text
    assert client.post(
        "/admin/kb/JOB-DATA-ANALYST/questions",
        data={"question_text": "Explain window functions vs GROUP BY.", "bank_type": "STANDARD", "difficulty": "INTERMEDIATE", "competency": "sql"},
        follow_redirects=False,
    ).status_code == 303
    with h.ctx.db.session() as s:
        plan = s.scalar(select(InterviewQuestionPlan).where(InterviewQuestionPlan.job_id == "JOB-DATA-ANALYST", InterviewQuestionPlan.question_set == "COMMON"))
        assert plan.version >= 2

    with h.ctx.db.session() as s:
        sess, tok, _ = InterviewService(h.ctx).create_session_for_interview(s, interview_id=iv.id, send_invitation=False)
        sid = sess.id
        tasks = list(s.scalars(select(SessionCodingTask).where(SessionCodingTask.interview_session_id == sid).order_by(SessionCodingTask.sequence)).all())
        sql_task = next(t for t in tasks if t.question_type == "SQL")
        prior_tasks = [t for t in tasks if t.sequence < sql_task.sequence]

    # Audio recording blocked before consent, allowed after consent
    assert client.post(f"/api/interviews/{sid}/audio?token={tok}", content=b"RIFFfakeaudio").status_code == 403
    assert client.post(
        f"/api/interviews/{sid}/consent?token={tok}",
        json={"transcription_consented": True, "recording_consented": True, "proctoring_acknowledged": True},
    ).status_code == 200
    r_aud = client.post(f"/api/interviews/{sid}/audio?token={tok}", content=b"RIFFfakeaudio")
    assert r_aud.status_code == 200
    with h.ctx.db.session() as s:
        assert s.scalar(select(RecordingArtifact).where(RecordingArtifact.interview_session_id == sid)) is not None

    # Unlock sequential coding tasks prior to SQL task
    for pt in prior_tasks:
        assert client.post(
            f"/api/interviews/{sid}/code-submissions?token={tok}",
            json={"assessment_id": pt.assessment_id, "language": pt.latest_language, "source_code": pt.draft_code},
        ).status_code == 200

    # SQL execution across PostgreSQL, MySQL, and SQL Server syntax + forbidden PRAGMA block
    sql_query = (
        "SELECT d.name AS department_name, COUNT(e.id) AS employee_count, ROUND(AVG(e.salary), 2) AS avg_salary "
        "FROM departments d JOIN employees e ON e.department_id = d.id "
        "GROUP BY d.id, d.name ORDER BY d.name ASC;"
    )
    for dialect in ("sql_postgresql", "sql_mysql", "sql_sqlserver"):
        r_sql = client.post(
            f"/api/interviews/{sid}/code-runs?token={tok}",
            json={"assessment_id": sql_task.assessment_id, "language": dialect, "source_code": sql_query},
        )
        assert r_sql.status_code == 200
        assert r_sql.json()["status"] == "COMPLETED"

    r_bad_sql = client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"assessment_id": sql_task.assessment_id, "language": "sql_postgresql", "source_code": "PRAGMA table_info(employees);"},
    )
    assert r_bad_sql.json()["status"] == "BLOCKED"

    # Draft code auto-save & restore
    assert client.post(
        f"/api/interviews/{sid}/code-draft?token={tok}",
        json={"assessment_id": sql_task.assessment_id, "language": "sql_mysql", "source_code": "-- saved draft\nSELECT 1;"},
    ).status_code == 200
    ws_after = client.get(f"/api/interviews/{sid}/workspace?token={tok}").json()
    restored = next(t for t in ws_after["coding_tasks"] if t["id"] == sql_task.assessment_id)
    assert restored["latest_code"].startswith("-- saved draft")

    # Java execution returns clean ERROR when JDK absent (or COMPLETED if present)
    r_java = client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"assessment_id": sql_task.assessment_id, "language": "java", "source_code": "public class Solution { public static void main(String[] a){} }"},
    )
    assert r_java.status_code == 200
    assert r_java.json()["status"] in {"COMPLETED", "ERROR"}

    # Complete interview, save recruiter review, and download valid PDF report
    assert client.post(f"/api/interviews/{sid}/complete?token={tok}", json={}).status_code == 200
    h.run()
    admin_rep_mails = h.outbox("phase3_admin_report", to="vitabsquare@gmail.com")
    assert len(admin_rep_mails) == 1
    assert "Download PDF Report" in admin_rep_mails[0].body_html
    assert f"/dashboard/{app.id}/interview/{sid}/report.pdf" in admin_rep_mails[0].body_html
    assert client.post(
        f"/dashboard/{app.id}/interview/{sid}/review",
        data={"reviewed_by": "vitabsquare@gmail.com", "override_notes": "Strong SQL fundamentals."},
        follow_redirects=False,
    ).status_code == 303

    r_pdf = client.get(f"/dashboard/{app.id}/interview/{sid}/report.pdf")
    assert r_pdf.status_code == 200
    assert r_pdf.headers["content-type"] == "application/pdf"
    reader = PdfReader(io.BytesIO(r_pdf.content))
    pdf_text = "\n".join(page.extract_text() or "" for page in reader.pages)
    assert "AI INTERVIEW PERFORMANCE REPORT" in pdf_text
    assert "Strong SQL fundamentals." in pdf_text

    # Candidate session cannot download PDF report
    cand_client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    cand_client.get(f"/interview/candidate?token={tok}")
    assert cand_client.get(f"/dashboard/{app.id}/interview/{sid}/report.pdf").status_code == 403


def test_sequential_unlocking_role_isolation_js_runtime_and_clipboard_guard(h):
    # Role isolation: Python Developer gets Python Developer questions, not Data Analyst
    py_resume = (
        "Devika Menon\nPython Developer - 3.5 years experience\n"
        "Skills: Python, Django, Flask, FastAPI, REST APIs, Object-Oriented Programming, SQL / PostgreSQL, Git, Backend Development, Pandas, NumPy, Docker, pytest, CI/CD.\n"
        "Experience: 3.5 years as Python Developer building backend REST APIs with Django, Flask, FastAPI, PostgreSQL, Docker, and CI/CD.\n"
        "Projects: Built scalable FastAPI microservices with PostgreSQL, Pandas, Docker, and automated pytest suites.\n"
        "Responsibilities: Design and develop scalable Python backend services and REST APIs; write clean, testable, well-documented code; optimize database queries and API latency; collaborate on code reviews and CI/CD.\n"
        "Education: B.Tech Computer Science."
    )
    app_py, iv_py = _book_candidate(
        h, "pydev@example.org", "Devika Menon", role_subject="Application - Python Developer", days_ahead=4, resume_text=py_resume
    )
    with h.ctx.db.session() as s:
        sess, tok, _ = InterviewService(h.ctx).create_session_for_interview(s, interview_id=iv_py.id, send_invitation=False)
        sid = sess.id
        qset = list(s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sid).order_by(SessionQuestionSet.sequence)).all())
        assert any("Python" in q.question_text or "Django" in q.question_text or "FastAPI" in q.question_text for q in qset)
        tasks = list(s.scalars(select(SessionCodingTask).where(SessionCodingTask.interview_session_id == sid).order_by(SessionCodingTask.sequence)).all())
        assert len(tasks) >= 2
        t1, t2 = tasks[0], tasks[1]

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # 1. Empty verbal answer rejected and does not advance
    assert client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "   "}).status_code == 400
    ws0 = client.get(f"/api/interviews/{sid}/workspace?token={tok}").json()
    assert ws0["current_question_seq"] == 1

    # 2. Workspace HTML includes clipboard guard & full runtime catalog
    html_res = client.get(f"/interview/candidate?token={tok}")
    assert html_res.status_code == 200
    assert "user-select:none" in html_res.text
    assert "document.addEventListener(ev" in html_res.text
    rt_ids = {r["id"] for r in ws0["available_runtimes"]}
    assert {"python", "javascript", "java", "sql_postgresql", "sql_mysql", "sql_sqlserver"}.issubset(rt_ids)

    # 3. Sequential coding lock: Task 2 is locked until Task 1 is submitted (running Task 1 alone does NOT unlock Task 2)
    assert ws0["coding_tasks"][0]["locked"] is False
    assert ws0["coding_tasks"][1]["locked"] is True
    assert client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"assessment_id": t2.assessment_id, "language": "python", "source_code": "def solve(*a): return []"},
    ).status_code == 400
    assert client.post(
        f"/api/interviews/{sid}/code-submissions?token={tok}",
        json={"assessment_id": t2.assessment_id, "language": "python", "source_code": "def solve(*a): return []"},
    ).status_code == 409

    # Run Task 1 in JavaScript (Node.js) -> succeeds, Task 2 still locked until final submit
    js_code = "function solve(nums, target) { const m = new Map(); for (let i=0;i<nums.length;i++){ if(m.has(target-nums[i])) return [m.get(target-nums[i]), i]; m.set(nums[i], i);} return []; }"
    if t1.question_type == "CODING":
        r_js = client.post(
            f"/api/interviews/{sid}/code-runs?token={tok}",
            json={"assessment_id": t1.assessment_id, "language": "javascript", "source_code": js_code},
        )
        assert r_js.status_code == 200
        assert r_js.json()["status"] == "COMPLETED"

    ws_mid = client.get(f"/api/interviews/{sid}/workspace?token={tok}").json()
    assert ws_mid["coding_tasks"][1]["locked"] is True

    # Submit Task 1 -> Task 2 unlocks!
    sub_lang = "sql_postgresql" if t1.question_type == "SQL" else "python"
    assert client.post(
        f"/api/interviews/{sid}/code-submissions?token={tok}",
        json={"assessment_id": t1.assessment_id, "language": sub_lang, "source_code": t1.draft_code or "SELECT 1;"},
    ).status_code == 200
    ws_unlocked = client.get(f"/api/interviews/{sid}/workspace?token={tok}").json()
    assert ws_unlocked["coding_tasks"][1]["locked"] is False


def test_set_a_and_set_b_distinct_dashboard_selection_locking_and_pdf(h):
    from app.db.models import CandidateQuestionSetSelection, InterviewAuditEvent
    from app.interview.question_bank import ensure_both_sets_for_role
    from app.services.role_kb import list_role_kb

    # 1. Every configured role gets independent Set A & Set B (50 standard + 50 practical each, zero overlap)
    with h.ctx.db.session() as s:
        roles = list_role_kb(s)
        assert len(roles) >= 4
        for r in roles[:3]:
            summary = ensure_both_sets_for_role(s, job_id=r.job_id)
            assert summary["A"]["standard_count"] == 50
            assert summary["A"]["practical_count"] == 50
            assert summary["B"]["standard_count"] == 50
            assert summary["B"]["practical_count"] == 50
            qa = {q.question_text for q in s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == summary["A"]["plan_id"])).all()}
            qb = {q.question_text for q in s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == summary["B"]["plan_id"])).all()}
            assert qa.isdisjoint(qb)

    # 2. Candidate dashboard shows Set A / Set B selection; admin selects Set B -> persisted & reflected in interview + PDF
    app, iv = _book_candidate(h, "setb@example.org", "Meera Krishnan", days_ahead=5)
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    r_dash = client.get(f"/dashboard/{app.id}")
    assert r_dash.status_code == 200
    assert "Common Question Bank" in r_dash.text

    # Select Set A then switch to Set B before interview starts
    assert client.post(
        f"/dashboard/{app.id}/interview/select-set",
        data={"selected_set": "A", "selected_by": "vitabsquare@gmail.com"},
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        f"/dashboard/{app.id}/interview/select-set",
        data={"selected_set": "B", "selected_by": "vitabsquare@gmail.com"},
        follow_redirects=False,
    ).status_code == 303

    r_launch = client.post(f"/dashboard/{app.id}/interview/launch", follow_redirects=False)
    assert r_launch.status_code == 303
    h.run()
    inv = h.outbox("phase3_interview_invitation", to="setb@example.org")[0]
    tok = re.search(r"/interview/candidate\?token=([^\"&\s]+)", inv.body_html).group(1)

    with h.ctx.db.session() as s:
        sel = s.scalar(select(CandidateQuestionSetSelection).where(CandidateQuestionSetSelection.application_id == app.id, CandidateQuestionSetSelection.is_active == True))  # noqa: E712
        assert sel is not None and sel.selected_set == "B"
        from app.db.models import InterviewSession
        sess = s.scalar(select(InterviewSession).where(InterviewSession.application_id == app.id))
        assert sess.selected_set == "B"
        sid = sess.id
        qset = list(s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sid)).all())
        assert any("[Set B]" in q.question_text for q in qset)

    # Candidate opens workspace -> interview starts -> Set B is locked unless override_reason is provided
    cand_client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    assert cand_client.get(f"/interview/candidate?token={tok}").status_code == 200
    r_locked = client.post(
        f"/dashboard/{app.id}/interview/select-set",
        data={"selected_set": "A", "selected_by": "vitabsquare@gmail.com"},
        follow_redirects=False,
    )
    assert r_locked.status_code == 303
    assert "err=" in r_locked.headers["location"]

    # Explicit override with reason succeeds & audits
    r_ovr = client.post(
        f"/dashboard/{app.id}/interview/select-set",
        data={"selected_set": "A", "selected_by": "vitabsquare@gmail.com", "override_reason": "Admin requested Set A"},
        follow_redirects=False,
    )
    assert r_ovr.status_code == 303
    assert "msg=" in r_ovr.headers["location"]

    # Complete interview & verify PDF includes Set B (session's assigned set) and question bank version
    assert cand_client.post(f"/api/interviews/{sid}/complete?token={tok}", json={}).status_code == 200
    r_pdf = client.get(f"/dashboard/{app.id}/interview/{sid}/report.pdf")
    assert r_pdf.status_code == 200
    pdf_text = "\n".join(p.extract_text() or "" for p in PdfReader(io.BytesIO(r_pdf.content)).pages)
    assert "Question Set: Set B" in pdf_text

    # Admin Question Bank Set A / Set B tabs & explicit regenerate
    assert client.get("/admin/kb/JOB-DATA-ANALYST/questions?qset=B").status_code == 200
    assert client.post("/admin/kb/JOB-DATA-ANALYST/questions/regenerate", data={"question_set": "B"}, follow_redirects=False).status_code == 303
