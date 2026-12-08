"""Tests for Role Knowledge Base, Experience-Level Classification, AI Screening, and Admin KB UI."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.config import PROJECT_ROOT
from app.db.models import Application, ScreeningResult
from app.services.role_kb import classify_experience_level, get_role_kb, list_role_kb
from app.web import create_app


@pytest.fixture
def h(make_harness):
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})
    return make_harness(approver_allowlist=reviewers)


def test_role_kb_seeded_with_all_six_roles(h):
    with h.ctx.db.session() as s:
        roles = {r.job_id: r for r in list_role_kb(s)}
        titles = {r.title for r in roles.values()}
        for expected in (
            "Data Engineer",
            "Data Analyst",
            "Python Developer",
            "Senior Data Engineer",
            "Senior Data Analyst",
            "Senior Python Developer",
        ):
            assert expected in titles

        de = roles["JOB-DATA-ENGINEER"]
        assert "Apache Spark" in de.mandatory_skills
        assert "Snowflake" in de.optional_skills
        assert de.weightages.technical_skills == 40
        assert de.weightages.relevant_experience == 25
        assert de.weightages.project_experience == 20
        assert de.weightages.role_responsibilities == 10
        assert de.weightages.education_certification == 5


def test_experience_level_classification():
    assert classify_experience_level(0.5) == "Fresher"
    assert classify_experience_level(2.0) == "Junior"
    assert classify_experience_level(3.5) == "Mid-Level"
    assert classify_experience_level(6.0) == "Senior"
    assert classify_experience_level(10.0) == "Lead / Architect"
    assert classify_experience_level(None) == "Unknown"


def test_senior_data_engineer_email_screening_and_context_scoring(h):
    senior_resume = """
Rohan Mehta
rohan.mehta@example.org
+91 9811122233
Location: Bengaluru

Summary
Senior Data Engineer with 6+ years of experience designing scalable ETL/ELT data pipelines.

Skills
Python, SQL, Apache Spark, PySpark, Databricks, Azure Data Factory, AWS, Snowflake, Data Modeling

Experience
Lead Data Engineer | CloudData Corp | Jan 2021 - Present
- Architected end-to-end Data Pipelines using Python, PySpark, and Apache Spark on Databricks.
- Designed dimensional Data Warehousing schemas in Snowflake and Azure Data Factory for enterprise clients.
- Led and mentored a team of 5 engineers, owning production system design and performance tuning.

Data Engineer | FinTech Analytics | Jan 2020 - Dec 2020
- Built ETL workflows in AWS and SQL, resolving pipeline bottlenecks and improving SLA by 40%.

Education
B.Tech in Computer Science, NIT Trichy, 2018
"""
    client = TestClient(create_app(h.ctx, h.orch))
    with h.ctx.db.session() as s:
        de_kb = get_role_kb(s, "JOB-DATA-ENGINEER")
    r_kb = client.post(
        "/admin/kb",
        data={
            "job_id": de_kb.job_id,
            "title": de_kb.title,
            "aliases": ", ".join(de_kb.aliases),
            "department": de_kb.department,
            "location": de_kb.location,
            "status": "ACTIVE",
            "public_description": de_kb.public_description,
            "experience_level": "Senior",
            "min_experience_years": 4,
            "max_experience_years": 9,
            "mandatory_skills": ", ".join(de_kb.mandatory_skills),
            "optional_skills": ", ".join(de_kb.optional_skills),
            "responsibilities": "\n".join(de_kb.responsibilities),
            "w_technical_skills": 40,
            "w_relevant_experience": 25,
            "w_project_experience": 20,
            "w_role_responsibilities": 10,
            "w_education_certification": 5,
        },
    )
    assert r_kb.status_code == 200

    h.apply(
        sender="rohan.mehta@example.org",
        sender_name="Rohan Mehta",
        subject="Application for Senior Data Engineer",
        body="Hi team, please find my resume attached.",
        resume_text=senior_resume,
    )
    h.run()

    with h.ctx.db.session() as s:
        app = s.scalars(select(Application)).first()
        sr = s.scalar(select(ScreeningResult).where(ScreeningResult.application_id == app.id))
        rs = sr.report["role_screening"]
        assert rs["applied_job_role"] == "Senior Data Engineer"
        assert rs["candidate_experience_level"] == "Senior"
        assert rs["resume_matching_score"] >= 80.0
        assert rs["screening_status"] == "Accepted – Perfect Match"
        assert rs["decision_status"] == "ACCEPTED"
        assert sr.report["recommendation"] == "REVIEW_REQUIRED"
        assert len(rs["senior_evaluation"]) == 6
        assert any(se["evidenced"] for se in rs["senior_evaluation"])

    dash = client.get(f"/dashboard/{app.id}")
    assert dash.status_code == 200
    assert "Accepted – Perfect Match" in dash.text
    assert "CloudData Corp" in dash.text


def test_admin_kb_add_role_and_weightage_validation(h):
    client = TestClient(create_app(h.ctx, h.orch))

    bad = client.post(
        "/admin/kb",
        data={
            "job_id": "JOB-ML-ENG",
            "title": "ML Engineer",
            "status": "ACTIVE",
            "experience_level": "Mid-Level",
            "min_experience_years": 2,
            "max_experience_years": 5,
            "mandatory_skills": "Python, PyTorch",
            "optional_skills": "MLflow",
            "responsibilities": "Train ML models",
            "w_technical_skills": 50,
            "w_relevant_experience": 25,
            "w_project_experience": 20,
            "w_role_responsibilities": 10,
            "w_education_certification": 5,
        },
    )
    assert bad.status_code == 422
    assert "Weightages must total 100%" in bad.text

    ok = client.post(
        "/admin/kb",
        data={
            "job_id": "JOB-ML-ENG",
            "title": "ML Engineer",
            "status": "ACTIVE",
            "experience_level": "Mid-Level",
            "min_experience_years": 2,
            "max_experience_years": 5,
            "mandatory_skills": "Python, PyTorch, SQL",
            "optional_skills": "MLflow, Docker",
            "responsibilities": "Train and deploy ML models",
            "w_technical_skills": 40,
            "w_relevant_experience": 25,
            "w_project_experience": 20,
            "w_role_responsibilities": 10,
            "w_education_certification": 5,
        },
    )
    assert ok.status_code == 200
    assert "Saved role" in ok.text
