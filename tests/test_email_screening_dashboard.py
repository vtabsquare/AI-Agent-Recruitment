"""End-to-end tests for Email-Based Candidate Application, AI Role ID, and Standardized Dashboard."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.config import PROJECT_ROOT
from app.db.models import Application, Candidate, CandidateDocument
from app.domain.states import AppState
from app.web import create_app


@pytest.fixture
def h(make_harness):
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})
    return make_harness(approver_allowlist=reviewers)


def test_job_application_form_removed(h):
    client = TestClient(create_app(h.ctx, h.orch))
    assert client.get("/apply").status_code == 404
    assert client.post("/apply").status_code == 404
    root = client.get("/", follow_redirects=False)
    assert root.status_code == 302
    assert root.headers["location"] == "/dashboard"


def test_email_auto_identifies_role_from_resume_and_displays_standardized_dashboard(h):
    # Subject and body do NOT name the role explicitly; AI/KB identifies Python Developer from resume skills & titles
    py_resume = """
Kiran Verma
kiran.verma@example.org
+91 9988776655
Location: Pune, India

Summary
Backend Python Developer building scalable REST APIs and microservices.

Skills
Python, Django, Flask, FastAPI, REST APIs, Object-Oriented Programming, PostgreSQL, Git, Docker

Experience
Python Developer | TechCraft Labs | Mar 2023 - Present
- Built REST APIs with FastAPI and PostgreSQL using Object-Oriented Programming.
- Maintained backend services and CI/CD pipelines with Git and Docker.

Education
B.E. in Information Technology, Pune University, 2022
"""
    h.apply(
        sender="kiran.verma@example.org",
        sender_name="Kiran Verma",
        subject="Resume attached",
        body="Hi, sharing my profile for suitable openings.",
        attachments=[("Kiran_CV.docx", simtools.make_docx(py_resume))],
    )
    h.run()

    with h.ctx.db.session() as s:
        app = s.scalars(select(Application)).first()
        assert app.job_id == "JOB-PYTHON-DEV"
        assert app.state == AppState.SHORTLISTED_AWAITING_SCHEDULING.value
        doc = s.get(CandidateDocument, app.primary_document_id)

    client = TestClient(create_app(h.ctx, h.orch))
    dash = client.get("/dashboard")
    assert dash.status_code == 200
    assert "Kiran Verma" in dash.text
    assert "Python Developer" in dash.text

    detail = client.get(f"/dashboard/{app.id}")
    assert detail.status_code == 200
    assert "TechCraft Labs" in detail.text
    assert "Hi, sharing my profile for suitable openings." in detail.text  # original email visible

    # Resume view & download endpoints
    dl = client.get(f"/documents/{doc.id}/download")
    assert dl.status_code == 200
    assert "attachment;" in dl.headers["content-disposition"]
    vw = client.get(f"/documents/{doc.id}/view")
    assert vw.status_code == 200
    assert "inline;" in vw.headers["content-disposition"]


def test_unidentifiable_role_marked_role_not_identified_for_manual_review(h):
    generic_resume = """
Alex Rivera
alex.rivera@example.org

Summary
Operations coordinator experienced in office logistics, vendor scheduling, and travel booking.

Experience
Coordinator | Metro Logistics | Jan 2023 - Dec 2024
- Managed office supplies, travel itineraries, and vendor invoices.
"""
    h.apply(
        sender="alex.rivera@example.org",
        sender_name="Alex Rivera",
        subject="Hello",
        body="Please find my resume attached.",
        resume_text=generic_resume,
    )
    h.run()

    app = h.app()
    assert app.state == AppState.JOB_MATCH_REVIEW.value
    assert app.review_reason == "Role Not Identified"

    client = TestClient(create_app(h.ctx, h.orch))
    dash = client.get("/dashboard")
    assert "Role Not Identified" in dash.text
    assert "Not Available" in dash.text  # missing phone/location/education defaulted safely


def test_duplicate_candidate_email_preserves_record_and_resume_versions(h):
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
        attachments=[("Resume_v1.pdf", simtools.make_pdf(simtools.DEMO_RESUME))],
    )
    h.run()

    updated_resume = simtools.DEMO_RESUME + "\n- Added Snowflake and dbt reporting project.\n"
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst (Updated)",
        body="Sending my updated resume for Data Analyst.",
        attachments=[("Resume_v2.pdf", simtools.make_pdf(updated_resume))],
    )
    h.run()

    with h.ctx.db.session() as s:
        cands = s.scalars(select(Candidate)).all()
        apps = s.scalars(select(Application)).all()
        docs = s.scalars(select(CandidateDocument).order_by(CandidateDocument.created_at)).all()
        assert len(cands) == 1
        assert len(apps) == 1
        assert len(docs) == 2

    client = TestClient(create_app(h.ctx, h.orch))
    detail = client.get(f"/dashboard/{apps[0].id}")
    assert detail.status_code == 200
    assert "Resume_v1.pdf" in detail.text
    assert "Resume_v2.pdf" in detail.text


def test_dashboard_multiselect_and_bulk_delete(make_harness):
    h = make_harness()
    h.apply(sender="cand1@example.org", sender_name="Cand One", subject="Application - Python Developer", body="Python dev")
    h.apply(sender="cand2@example.org", sender_name="Cand Two", subject="Application - Data Analyst", body="Data analyst")
    h.run()

    with h.ctx.db.session() as s:
        app_ids = [a.id for a in s.scalars(select(Application)).all()]
    assert len(app_ids) == 2

    client = TestClient(create_app(h.ctx, h.orch))
    dash = client.get("/dashboard").text
    assert 'id="selectAllCands"' in dash and 'class="cand-chk"' in dash and "/dashboard/bulk-delete" in dash

    reviewer = h.settings.approver_allowlist[0]
    r_del = client.post("/dashboard/bulk-delete", data={"reviewer": reviewer, "app_ids": app_ids}, follow_redirects=False)
    assert r_del.status_code == 303
    with h.ctx.db.session() as s:
        assert s.scalars(select(Application)).all() == []


def test_dashboard_bulk_delete_with_interview_slot_and_phase4_records(make_harness):
    """Regression: deleting an application that reached scheduling/live interview/Phase 4 must not 500 on FKs."""
    from app.db.models import EvaluationRun, InterviewSession, InterviewSlotReservation
    from tests.live_helpers import ADMIN, booked_session, live_harness

    h = live_harness(make_harness)
    sess_id, client = booked_session(h)

    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sess_id)
        assert sess is not None
        app_id = sess.application_id
        s.add(EvaluationRun(id="EVR-DEL-1", application_id=app_id, interview_session_id=sess.id,
                            interview_round_id=sess.interview_round_id,
                            rubric_id="RUB-1", rubric_version=1, status="EVALUATION_COMPLETED"))
        assert s.scalar(select(InterviewSlotReservation).where(InterviewSlotReservation.application_id == app_id)) is not None

    r_del = client.post("/dashboard/bulk-delete", data={"reviewer": ADMIN, "app_ids": [app_id]}, follow_redirects=False)
    assert r_del.status_code == 303
    with h.ctx.db.session() as s:
        assert s.scalars(select(Application)).all() == []
        assert s.scalars(select(InterviewSlotReservation)).all() == []
