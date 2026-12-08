"""Tests for Match-Based Acceptance Logic (Perfect Match, Partial Match, No Match, Manual Review & Filters)."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import PROJECT_ROOT
from app.db.models import Application, ScreeningResult
from app.web import create_app


@pytest.fixture
def h(make_harness):
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})
    return make_harness(approver_allowlist=reviewers)


def test_partial_match_data_engineer_without_spark_is_accepted(h):
    resume = """
Neha Kulkarni
neha.kulkarni@example.org
+91 9870011223
Location: Hyderabad

Summary
Data Engineer with 3 years of experience in Python, SQL, and ETL pipelines.

Skills
Python, SQL, ETL, Data Pipelines, PostgreSQL

Experience
Data Engineer | DataFlow Systems | Jan 2023 - Present
- Built automated ETL workflows and data pipelines using Python and SQL.
- Designed relational schemas in PostgreSQL for reporting.

Education
B.Tech in Computer Science, 2022
"""
    h.apply(
        sender="neha.kulkarni@example.org",
        sender_name="Neha Kulkarni",
        subject="Application - Data Engineer",
        body="Applying for Data Engineer role.",
        resume_text=resume,
    )
    h.run()

    with h.ctx.db.session() as s:
        app = s.scalars(select(Application)).first()
        sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == app.id))
        rs = sr.report["role_screening"]
        assert rs["decision_status"] == "ACCEPTED"
        assert rs["category"] == "Partial Match"
        assert rs["screening_status"] == "Accepted – Partial Match"


def test_partial_match_data_analyst_tableau_without_powerbi_is_accepted(h):
    resume = """
Sonia Kapoor
sonia.kapoor@example.org
+91 9822334455

Skills
SQL, Excel, Tableau, Data Cleaning, Statistics

Experience
Business Analyst | InsightCorp | Jan 2024 - Present
- Built executive dashboards in Tableau and analyzed sales metrics with SQL and Excel.

Education
B.Sc Statistics, 2023
"""
    h.apply(
        sender="sonia.kapoor@example.org",
        sender_name="Sonia Kapoor",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
        resume_text=resume,
    )
    h.run()

    with h.ctx.db.session() as s:
        app = s.scalars(select(Application)).first()
        sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == app.id))
        rs = sr.report["role_screening"]
        assert rs["decision_status"] == "ACCEPTED"
        assert rs["screening_status"] == "Accepted – Partial Match"
        assert any(r["skill"] == "Power BI" for r in rs["related_skills"])


def test_partial_match_python_dev_flask_without_django_is_accepted(h):
    resume = """
Vikram Rao
vikram.rao@example.org
+91 9845012345
Location: Bengaluru

Summary
Python Developer experienced in building backend web services and REST APIs.

Skills
Python, Flask, REST APIs, Git, SQLAlchemy

Experience
Backend Developer | WebStack | Jan 2024 - Present
- Built and maintained REST APIs using Python and Flask for internal microservices.
- Collaborated with frontend teams using Git workflows and automated unit tests.

Education
B.E. CSE, 2023
"""
    h.apply(
        sender="vikram.rao@example.org",
        sender_name="Vikram Rao",
        subject="Application - Python Developer",
        body="Applying for Python Developer.",
        resume_text=resume,
    )
    h.run()

    with h.ctx.db.session() as s:
        app = s.scalars(select(Application)).first()
        sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == app.id))
        rs = sr.report["role_screening"]
        assert rs["decision_status"] == "ACCEPTED"
        assert rs["screening_status"] == "Accepted – Partial Match"


def test_completely_unrelated_resume_is_no_match(h):
    unrelated_resume = """
Marco Rossi
marco.rossi@example.org

Summary
Executive Pastry Chef with 5 years of culinary experience in artisan baking and menu design.

Skills
Pastry Baking, Cake Decorating, Kitchen Hygiene, Inventory Ordering, Menu Planning

Experience
Head Baker | La Boulangerie | Jan 2021 - Present
- Managed daily bakery production, dough fermentation, and pastry staff scheduling.
- Ordered flour, sugar, and dairy supplies from local food vendors.

Education
Diploma in Culinary Arts, 2020
"""
    h.apply(
        sender="marco.rossi@example.org",
        sender_name="Marco Rossi",
        subject="Application - Python Developer",
        body="Please consider my application for Python Developer.",
        resume_text=unrelated_resume,
    )
    h.run()

    with h.ctx.db.session() as s:
        app = s.scalars(select(Application)).first()
        sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == app.id))
        rs = sr.report["role_screening"]
        assert rs["decision_status"] == "REJECTED"
        assert rs["category"] == "No Match"
        assert rs["screening_status"] == "Rejected – No Match"


def test_dashboard_category_filter_and_recruiter_override(h):
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
    )
    h.run()
    app = h.app()

    client = TestClient(create_app(h.ctx, h.orch))
    # Filter by Accepted – Perfect Match
    f_ok = client.get("/dashboard", params={"status": "Accepted – Perfect Match"})
    assert f_ok.status_code == 200
    assert "Priya Raman" in f_ok.text

    # Filter by Rejected – No Match should not show Priya
    f_rej = client.get("/dashboard", params={"status": "Rejected – No Match"})
    assert f_rej.status_code == 200
    assert "Priya Raman" not in f_rej.text

    # Recruiter manual override
    ov = client.post(
        f"/dashboard/{app.id}/override",
        data={"new_status": "Accepted – Partial Match", "note": "Needs Power BI refresher"},
        follow_redirects=True,
    )
    assert ov.status_code == 200
    assert "Accepted – Partial Match" in ov.text
    assert "Needs Power BI refresher" in ov.text
