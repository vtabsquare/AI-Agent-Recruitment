"""Tests for Approval Email View Screening Link and In-App Approve / Reject Workflow."""
from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.domain.states import AppState
from app.web import create_app


@pytest.fixture
def h(make_harness):
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})
    return make_harness(approver_allowlist=reviewers)


PARTIAL_ANALYST_RESUME = """
Priya Raman
priya.raman.demo@example.org
+91 98765 43210
Location: Chennai

Summary
Data Analyst with 1 year of experience in SQL, Excel, Power BI, and reporting.

Skills
SQL, Power BI, Excel, Data Cleaning, Statistics

Experience
Data Analyst | FinCo | Jan 2025 - Present
- Built SQL queries and Power BI dashboards for regional sales reporting.
- Automated weekly Excel reporting and KPI tracking.

Education
B.Sc Mathematics, Madras University, 2024
"""


LOW_MATCH_ANALYST_RESUME = """
Priya Raman
priya.low@example.org
+91 98765 43210
Location: Chennai

Skills
SQL, Tableau, Excel

Experience
Analyst | FinCo | Jan 2024 - Present
- Built SQL queries and Tableau dashboards for regional sales reporting.

Education
B.Sc Mathematics, Madras University, 2023
"""


def test_partial_match_auto_accepts_and_advances_without_approver_email(h):
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
        resume_text=PARTIAL_ANALYST_RESUME,
    )
    h.run()

    app = h.app()
    assert not h.outbox("approval_request")
    assert not h.approvals(app.id)
    assert app.state == AppState.SHORTLISTED_AWAITING_SCHEDULING.value
    shortlist_mails = h.outbox("shortlist", to="priya.raman.demo@example.org")
    assert len(shortlist_mails) == 1
    assert shortlist_mails[0].status == "SENT"
    assert shortlist_mails[0].subject == "Congratulations! Your Profile Has Been Shortlisted – Data Analyst"
    assert "Congratulations! Your profile has been shortlisted for the Data Analyst position" in shortlist_mails[0].body_text
    assert "VTAB Square Recruitment Team" in shortlist_mails[0].body_text


def test_below_60_auto_rejects_without_approver_email(h):
    h.apply(
        sender="priya.low@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
        resume_text=LOW_MATCH_ANALYST_RESUME,
    )
    h.run()

    app = h.app()
    assert not h.outbox("approval_request")
    assert not h.approvals(app.id)
    assert app.state == AppState.REJECTED.value
    rej_mails = h.outbox("not_proceeding", to="priya.low@example.org")
    assert len(rej_mails) == 1
    assert rej_mails[0].status == "SENT"
    assert rej_mails[0].subject == "Application Status Update – Data Analyst"


def test_manual_review_rejection_sends_rejection_email(h):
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

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    reviewer = h.ctx.settings.approver_allowlist[0]
    rej = client.post(
        f"/dashboard/{app.id}/decide",
        data={"decision": "REJECT", "reviewer": reviewer, "note": "Role mismatch"},
        follow_redirects=True,
    )
    assert rej.status_code == 200
    assert "has been Rejected" in rej.text
    assert h.app(app.id).state == AppState.REJECTED.value

    rej_mails = h.outbox("not_proceeding", to="alex.rivera@example.org")
    assert len(rej_mails) == 1
    assert rej_mails[0].status == "SENT"
    assert rej_mails[0].subject.startswith("Application Status Update –")


def test_perfect_match_auto_advances_without_approver_email_and_publishes_live_events(h):
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
    )
    h.run()

    app = h.app()
    assert app.state == AppState.SHORTLISTED_AWAITING_SCHEDULING.value
    assert not h.outbox("approval_request")
    assert len(h.outbox("shortlist", to="priya.raman.demo@example.org")) == 1

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    live = client.get("/api/live-events")
    assert live.status_code == 200
    stages = [e["stage"] for e in live.json()["events"]]
    assert any("Perfect Match" in s for s in stages)
