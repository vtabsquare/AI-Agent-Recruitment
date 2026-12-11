"""Tests for Dynamic Candidate-Specific Policy Agreement Generation System."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import time

import pytest
from pypdf import PdfReader
from sqlalchemy import select

from app.db.models import CandidatePolicyAgreement
from tests.phase4_helpers import HARNESS_KW, client, complete_interview


@pytest.fixture
def h(make_harness, tmp_path):
    pol = tmp_path / "policies"
    pol.mkdir()
    (pol / "Code_of_Conduct.pdf").write_bytes(b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF")
    return make_harness(**{**HARNESS_KW, "ai_autopilot_enabled": False, "policy_documents_dir": pol})


def _auth_client(h):
    c = client(h)
    payload = base64.urlsafe_b64encode(
        json.dumps({"role": "recruiter", "exp": int(time.time()) + 3600}).encode()
    ).decode().rstrip("=")
    sig = hmac.new(h.ctx.settings.approval_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    c.cookies.set("vtab_recruiter_session", f"{payload}.{sig}")
    return c


def _sample_terms(*, emp_type: str = "Internship", stipend: str = "7000", prob_sal: str = "13500", post_sal: str = "15000") -> dict[str, str]:
    return {
        "employment_type": emp_type,
        "designation": "Data Analyst",
        "internship_months": "3" if emp_type == "Internship" else "",
        "internship_compensation": "Unpaid" if emp_type == "Internship" else "",
        "training_months": "2",
        "stipend": stipend,
        "probation_months": "4",
        "probation_salary": prob_sal,
        "post_probation_months": "6",
        "post_probation_salary": post_sal,
        "work_start_time": "11:00",
        "work_end_time": "21:00",
        "work_location": "Work from home (office if required)",
        "leave_policy": "Saturdays working; no paid leave until probation confirmation.",
        "salary_payout_day": "15th of every month",
        "resignation_threshold_months": "11",
        "early_resignation_penalty_months": "3",
        "notice_period_days": "90",
        "notice_failure_penalty_months": "5",
    }


def test_missing_salary_or_terms_never_invented(h):
    app, _ = complete_interview(h)
    c = _auth_client(h)

    # Attempting download before HR configures & approves returns 404
    assert c.get(f"/dashboard/{app.id}/policy-agreement.pdf").status_code == 404

    # Missing stipend / salary is rejected (400), never invented
    bad = _sample_terms(stipend="", prob_sal="")
    r_bad = c.post(f"/dashboard/{app.id}/policy-agreement/approve", data=bad)
    assert r_bad.status_code == 400
    assert "Training Stipend" in r_bad.text and "Probation Salary" in r_bad.text
    with h.ctx.db.session() as s:
        assert s.scalars(select(CandidatePolicyAgreement)).all() == []


def test_candidate_specific_pdf_attached_to_emails_and_versioned(h):
    app_a, _ = complete_interview(h)
    h.apply(sender="meera.k@example.org", sender_name="Meera Krishnan",
            subject="Application - Data Analyst", body="Applying for Data Analyst.",
            resume_text="Meera Krishnan\nEmail: meera.k@example.org\nSkills: SQL, Python, Tableau\nExperience: 4 years Data Analyst.")
    h.run()
    app_b = h.app()
    c = _auth_client(h)

    # HR configures & approves distinct terms for A (Internship) and B (FTE)
    r_a = c.post(f"/dashboard/{app_a.id}/policy-agreement/approve",
                 data=_sample_terms(emp_type="Internship", stipend="7500", prob_sal="14000", post_sal="18000"),
                 follow_redirects=False)
    assert r_a.status_code == 303

    r_b = c.post(f"/dashboard/{app_b.id}/policy-agreement/approve",
                 data=_sample_terms(emp_type="FTE", stipend="10000", prob_sal="25000", post_sal="32000"),
                 follow_redirects=False)
    assert r_b.status_code == 303

    # Download each PDF and inspect text
    pdf_a = c.get(f"/dashboard/{app_a.id}/policy-agreement.pdf")
    pdf_b = c.get(f"/dashboard/{app_b.id}/policy-agreement.pdf")
    assert pdf_a.status_code == 200 and pdf_b.status_code == 200
    txt_a = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf_a.content)).pages)
    txt_b = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf_b.content)).pages)

    assert "Priya Raman" in txt_a and app_a.id in txt_a and "7500" in txt_a and "Internship Period:" in txt_a
    assert "Meera Krishnan" not in txt_a and "25000" not in txt_a

    assert "Meera Krishnan" in txt_b and app_b.id in txt_b and "25000" in txt_b
    assert "Internship Period:" not in txt_b  # FTE omits Internship clause
    assert "Priya Raman" not in txt_b

    # Select candidate A -> attaches A's personalized PDF to policy offer
    assert c.post(f"/dashboard/{app_a.id}/select", follow_redirects=False).status_code == 303
    h.run()
    pol_a = h.outbox("candidate_policy_offer", to="live.cand@example.org")[-1]
    assert len(pol_a.attachment_paths) == 1
    assert pol_a.attachment_paths[0]["application_id"] == app_a.id
    assert "Priya_Raman" in pol_a.attachment_paths[0]["filename"]

    # Versioning: re-issuing v2 for A supersedes v1 without affecting B's v1
    r_a2 = c.post(f"/dashboard/{app_a.id}/policy-agreement/approve",
                  data=_sample_terms(emp_type="Internship", stipend="9000", prob_sal="16000", post_sal="21000"),
                  follow_redirects=False)
    assert r_a2.status_code == 303
    with h.ctx.db.session() as s:
        ags_a = s.scalars(select(CandidatePolicyAgreement)
                          .where(CandidatePolicyAgreement.application_id == app_a.id)
                          .order_by(CandidatePolicyAgreement.policy_version)).all()
        ags_b = s.scalars(select(CandidatePolicyAgreement)
                          .where(CandidatePolicyAgreement.application_id == app_b.id)).all()
        assert [(x.policy_version, x.status) for x in ags_a] == [(1, "SUPERSEDED"), (2, "APPROVED")]
        assert [(x.policy_version, x.status) for x in ags_b] == [(1, "APPROVED")]
