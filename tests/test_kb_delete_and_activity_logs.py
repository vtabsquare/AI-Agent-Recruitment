"""Tests for Knowledge Base Add/Edit/Delete/View, Candidate Record Deletion, and Activity Logs."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import PROJECT_ROOT
from app.db.models import Application, Candidate, CandidateDocument, WorkflowEvent
from app.services.role_kb import ensure_kb_seeded
from app.web import create_app


@pytest.fixture
def h(make_harness):
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})
    return make_harness(approver_allowlist=reviewers)


def test_kb_add_edit_view_delete_and_logs(h):
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # Add
    add_r = client.post(
        "/admin/kb",
        data={
            "job_id": "JOB-CLOUD-ENG",
            "title": "Cloud Engineer",
            "status": "ACTIVE",
            "experience_level": "Mid-Level",
            "min_experience_years": 2,
            "max_experience_years": 5,
            "mandatory_skills": "AWS, Terraform",
            "optional_skills": "Kubernetes",
            "responsibilities": "Manage cloud infrastructure",
            "w_technical_skills": 40,
            "w_relevant_experience": 25,
            "w_project_experience": 20,
            "w_role_responsibilities": 10,
            "w_education_certification": 5,
        },
    )
    assert add_r.status_code == 200
    assert "Cloud Engineer" in add_r.text

    # Edit
    edit_r = client.post(
        "/admin/kb",
        data={
            "job_id": "JOB-CLOUD-ENG",
            "title": "Cloud Engineer",
            "status": "ACTIVE",
            "experience_level": "Senior",
            "min_experience_years": 4,
            "max_experience_years": 8,
            "mandatory_skills": "AWS, Terraform, Docker",
            "optional_skills": "Kubernetes",
            "responsibilities": "Architect cloud infrastructure",
            "w_technical_skills": 40,
            "w_relevant_experience": 25,
            "w_project_experience": 20,
            "w_role_responsibilities": 10,
            "w_education_certification": 5,
        },
    )
    assert edit_r.status_code == 200
    assert "Docker" in edit_r.text

    # Delete
    del_r = client.post("/admin/kb/JOB-CLOUD-ENG/delete")
    assert del_r.status_code == 200
    assert "Deleted role" in del_r.text

    with h.ctx.db.session() as s:
        entries = ensure_kb_seeded(s)
        assert "JOB-CLOUD-ENG" not in entries
        types = [e.event_type for e in s.scalars(select(WorkflowEvent)).all()]
        assert "KNOWLEDGE_BASE_ADDED" in types
        assert "KNOWLEDGE_BASE_UPDATED" in types
        assert "KNOWLEDGE_BASE_DELETED" in types


def test_dashboard_delete_candidate_preserves_logs_and_other_candidates(h):
    from app import simtools
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
    )
    h.apply(
        sender="second.cand@example.org",
        sender_name="Second Candidate",
        subject="Application - Data Analyst 2",
        body="Applying for Data Analyst.",
        resume_text=simtools.DEMO_RESUME.replace("Priya Raman", "Second Candidate").replace(
            "priya.raman.demo@example.org", "second.cand@example.org"
        ),
    )
    h.run()

    apps = h.apps()
    assert len(apps) == 2
    target_app = next(a for a in apps if a.reply_to_addr == "priya.raman.demo@example.org")
    other_app = next(a for a in apps if a.reply_to_addr == "second.cand@example.org")

    with h.ctx.db.session() as s:
        doc = s.get(CandidateDocument, target_app.primary_document_id)
        doc_path = doc.storage_path

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # Unauthorized delete blocked
    unauth = client.post(
        f"/dashboard/{target_app.id}/delete",
        data={"reviewer": "intruder@example.com"},
        follow_redirects=True,
    )
    assert unauth.status_code == 200
    assert "Unauthorized" in unauth.text
    assert len(h.apps()) == 2

    # Authorized delete removes target candidate + app + doc, keeps other candidate + historical logs
    reviewer = h.ctx.settings.approver_allowlist[0]
    ok = client.post(
        f"/dashboard/{target_app.id}/delete",
        data={"reviewer": reviewer},
        follow_redirects=True,
    )
    assert ok.status_code == 200
    assert "Deleted candidate record" in ok.text

    with h.ctx.db.session() as s:
        assert s.get(Application, target_app.id) is None
        assert s.get(Application, other_app.id) is not None
        assert s.scalar(select(Candidate).where(Candidate.email == "priya.raman.demo@example.org")) is None
        assert s.scalar(select(Candidate).where(Candidate.email == "second.cand@example.org")) is not None
        events = s.scalars(select(WorkflowEvent).where(WorkflowEvent.application_id == target_app.id)).all()
        assert any(e.event_type == "APPLICATION_RECEIVED" for e in events)
        assert any(e.event_type == "CANDIDATE_RECORD_DELETED" for e in events)

    with pytest.raises(FileNotFoundError):
        h.ctx.storage.get(doc_path)


def test_activity_logs_page_filters_and_ordering(h):
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
    )
    h.run()

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    page = client.get("/activity-logs")
    assert page.status_code == 200
    assert "AI Resume Screening Completed" in page.text
    assert "Candidate Email Received" in page.text

    filtered = client.get("/activity-logs", params={"event_type": "SCREENING_REPORT_CREATED", "q": "Priya"})
    assert filtered.status_code == 200
    assert "AI Resume Screening Completed" in filtered.text
    assert "Candidate Email Received" not in filtered.text
