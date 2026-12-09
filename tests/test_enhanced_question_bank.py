"""Enhanced Question Bank tests: all roles, all 7 categories, all 3 difficulties (incl. Advanced), UI & Admin CRUD."""
from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import InterviewQuestion
from app.interview.common_bank import derive_question_category, ensure_common_question_bank
from app.interview.enhanced_bank import DIFFICULTIES, QUESTION_CATEGORIES
from app.services.role_kb import RoleKnowledgeEntry, list_role_kb, save_role_kb
from app.web import create_app


def test_all_roles_and_categories_have_basic_intermediate_advanced(h):
    """Every existing and newly added role has Basic, Intermediate, and Advanced questions across all 7 categories."""
    extra_roles = [
        ("JOB-DS", "Data Scientist", ["Python", "ML", "SQL"]),
        ("JOB-PBI", "Power BI Developer", ["Power BI", "DAX", "SQL"]),
        ("JOB-SQL", "SQL Developer", ["PostgreSQL", "T-SQL", "Indexing"]),
        ("JOB-JAVA", "Java Developer", ["Java", "Spring Boot", "Kafka"]),
        ("JOB-FS", "Full Stack Developer", ["React", "Node.js", "PostgreSQL"]),
        ("JOB-QA", "QA Engineer", ["Pytest", "Playwright", "API Testing"]),
        ("JOB-DEVOPS", "DevOps Engineer", ["Docker", "Kubernetes", "Terraform"]),
        ("JOB-BA", "Business Analyst", ["BRD", "SQL", "Jira"]),
        ("JOB-UIUX", "UI/UX Designer", ["Figma", "Accessibility", "Design Systems"]),
        ("JOB-HR", "HR Executive", ["ATS", "Onboarding", "Compliance"]),
    ]
    with h.ctx.db.session() as s:
        for jid, title, skills in extra_roles:
            save_role_kb(s, h.settings, RoleKnowledgeEntry(job_id=jid, title=title, required_skills=skills))
        all_roles = list_role_kb(s)
        assert len(all_roles) >= 13
        for r in all_roles:
            plan = ensure_common_question_bank(s, job_id=r.job_id)
            qs = list(s.scalars(select(InterviewQuestion).where(InterviewQuestion.plan_id == plan.id)).all())
            by_cat_diff = {(derive_question_category(q), q.difficulty) for q in qs}
            for cat in QUESTION_CATEGORIES:
                for diff in DIFFICULTIES:
                    assert (cat, diff) in by_cat_diff, f"{r.title} missing {cat} / {diff}"
            for q in qs:
                assert q.reference_answer and q.reference_answer.strip()
                rub = q.rubric or {}
                assert rub.get("detailed_explanation")
                assert rub.get("evaluation_criteria")
                assert rub.get("sample_answer")


def test_question_bank_ui_filters_and_admin_crud(h):
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # /admin/questions redirects to role question bank
    r_idx = client.get("/admin/questions", follow_redirects=False)
    assert r_idx.status_code == 303 and "/questions" in r_idx.headers["location"]

    # Main page displays all-roles coverage, filters, and difficulty tabs
    page = client.get("/admin/kb/JOB-DATA-ANALYST/questions")
    assert page.status_code == 200
    assert "All Roles Difficulty Coverage" in page.text
    assert "All Categories / Scenarios" in page.text
    assert "Advanced (" in page.text

    # Filter by Advanced + Search
    adv_page = client.get("/admin/kb/JOB-DATA-ANALYST/questions?difficulty=ADVANCED&category=Technical")
    assert adv_page.status_code == 200
    assert "Technical" in adv_page.text and "ADVANCED" in adv_page.text

    # Validation: missing expected answer when category is provided is rejected
    r_bad = client.post(
        "/admin/kb/JOB-DATA-ANALYST/questions",
        data={"category": "Technical", "difficulty": "ADVANCED", "question_text": "Q?", "reference_answer": ""},
        follow_redirects=False,
    )
    assert r_bad.status_code == 303 and "err=" in r_bad.headers["location"]

    # Add -> Edit -> Delete question lifecycle
    r_add = client.post(
        "/admin/kb/JOB-DATA-ANALYST/questions",
        data={
            "category": "Scenario-Based",
            "difficulty": "ADVANCED",
            "competency": "warehouse",
            "skills_csv": "SQL, Snowflake",
            "question_text": "Custom Advanced Snowflake Partitioning Question",
            "reference_answer": "Cluster by event_date and filter on partition keys.",
            "detailed_explanation": "Micro-partition pruning reduces scanned bytes.",
            "evaluation_criteria": "Mentions micro-partitions and pruning.",
            "sample_answer": "Use clustering keys on high-cardinality date columns.",
        },
        follow_redirects=False,
    )
    assert r_add.status_code == 303 and "msg=" in r_add.headers["location"]

    with h.ctx.db.session() as s:
        added = s.scalar(
            select(InterviewQuestion).where(InterviewQuestion.question_text == "Custom Advanced Snowflake Partitioning Question")
        )
        assert added is not None
        qid = added.id

    r_edit = client.post(
        f"/admin/kb/JOB-DATA-ANALYST/questions/{qid}/edit",
        data={
            "category": "Technical",
            "difficulty": "ADVANCED",
            "competency": "snowflake",
            "skills_csv": "SQL, Tuning",
            "question_text": "Edited Advanced Snowflake Tuning Question",
            "reference_answer": "Edited expected answer for Snowflake.",
            "detailed_explanation": "Edited explanation.",
            "evaluation_criteria": "Edited criteria.",
            "sample_answer": "Edited sample.",
        },
        follow_redirects=False,
    )
    assert r_edit.status_code == 303 and "msg=Question+updated" in r_edit.headers["location"]

    with h.ctx.db.session() as s:
        q_row = s.get(InterviewQuestion, qid)
        assert q_row.question_text == "Edited Advanced Snowflake Tuning Question"
        assert q_row.rubric["question_category"] == "Technical"

    r_del = client.post(f"/admin/kb/JOB-DATA-ANALYST/questions/{qid}/delete", follow_redirects=False)
    assert r_del.status_code == 303 and "msg=Question+deleted" in r_del.headers["location"]
    with h.ctx.db.session() as s:
        assert s.get(InterviewQuestion, qid) is None
