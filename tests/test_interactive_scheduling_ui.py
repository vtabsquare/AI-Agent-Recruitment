"""Tests for Phase 2 Interactive Admin & Candidate Scheduling Email Templates & Hosted Web UI."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import AdminAvailabilityRequest, Application, CandidateSlotOffer, Interview, SchedulingRequest
from app.domain.states import AppState, SchedState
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


def _start_app(h, email: str = "cand1@example.org", name: str = "Priya Raman"):
    h.apply(sender=email, sender_name=name, subject="Application - Data Analyst", body="Applying for Data Analyst.")
    h.run()
    return h.app()


def test_admin_html_email_and_interactive_options_1_2_3_to_candidate_confirmation(h):
    app = _start_app(h)
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[0]
    assert "Open Interview Scheduling" in admin_mail.body_html
    m = re.search(r"http://127\.0\.0\.1:8000(/scheduling/admin\?token=[^\"&\s]+)", admin_mail.body_html)
    assert m is not None
    admin_path = m.group(1)
    token = admin_path.split("token=")[1]

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    # Invalid token rejected
    assert client.get("/scheduling/admin?token=bad.tok").status_code == 403

    r_get = client.get(admin_path)
    assert r_get.status_code == 200
    assert "Select Your Available Interview Dates" in r_get.text
    assert "Option 4" in r_get.text
    assert "None of the above dates are available?" in r_get.text

    # Invalid submission (no option selected)
    r_bad = client.post("/scheduling/admin", data={"token": token})
    assert r_bad.status_code == 400

    d1 = _next_weekday(3)
    d2 = _next_weekday(5)
    d3 = _next_weekday(7)
    r_post = client.post(
        "/scheduling/admin",
        data={
            "token": token,
            "opt1_checked": "1", "opt1_date": d1, "opt1_time": "10:00",
            "opt2_checked": "1", "opt2_date": d2, "opt2_time": "11:30",
            "opt3_checked": "1", "opt3_date": d3, "opt3_time": "15:00",
        },
    )
    assert r_post.status_code == 200
    assert "Availability submitted!" in r_post.text

    # Duplicate submission blocked
    assert client.post("/scheduling/admin", data={"token": token, "opt1_checked": "1", "opt1_date": d1, "opt1_time": "10:00"}).status_code == 409

    # Candidate HTML email sent with Open Interview Scheduling link
    h.run()
    cand_mail = h.outbox("sched_candidate_offer", to="cand1@example.org")[0]
    assert "Open Interview Scheduling" in cand_mail.body_html
    m2 = re.search(r"http://127\.0\.0\.1:8000(/scheduling/candidate\?token=[^\"&\s]+)", cand_mail.body_html)
    assert m2 is not None
    cand_path = m2.group(1)
    cand_tok = cand_path.split("token=")[1]

    assert client.get("/scheduling/candidate?token=bad.tok").status_code == 403
    c_get = client.get(cand_path)
    assert c_get.status_code == 200
    assert "Option 1" in c_get.text and "Option 2" in c_get.text and "Option 3" in c_get.text

    # Invalid candidate submission (no selection)
    assert client.post("/scheduling/candidate", data={"token": cand_tok}).status_code == 400

    # Candidate selects Option 2
    c_post = client.post("/scheduling/candidate", data={"token": cand_tok, "selection": "option_2"})
    assert c_post.status_code == 200
    assert "Your interview slot is confirmed!" in c_post.text
    assert "meet.google.com" in c_post.text

    # Duplicate candidate submission prevented
    assert client.post("/scheduling/candidate", data={"token": cand_tok, "selection": "option_2"}).status_code == 409

    h.run()
    assert h.app(app.id).state == AppState.INTERVIEW_SCHEDULED.value
    # Both separate confirmation emails sent (Candidate + Admin vitabsquare@gmail.com)
    cand_conf = h.outbox("sched_candidate_confirmation", to="cand1@example.org")
    adm_conf = h.outbox("sched_interviewer_confirmation", to="vitabsquare@gmail.com")
    assert len(cand_conf) == 1 and cand_conf[0].status == "SENT" and cand_conf[0].body_html
    assert len(adm_conf) == 1 and adm_conf[0].status == "SENT" and adm_conf[0].body_html


def test_admin_custom_option4_and_candidate_custom_reschedule_roundtrip(h):
    app = _start_app(h, email="cand2@example.org", name="Sonia Kapoor")
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[0]
    token = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html).group(1)
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    d1 = _next_weekday(3)
    r_post = client.post(
        "/scheduling/admin",
        data={
            "token": token,
            "custom_checked": "1", "custom_date": d1, "custom_time": "14:00",
            "custom_remarks": "Prefer afternoon",
        },
    )
    assert r_post.status_code == 200
    h.run()

    cand_mail = h.outbox("sched_candidate_offer", to="cand2@example.org")[0]
    cand_tok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", cand_mail.body_html).group(1)

    # Candidate requests a custom date
    d_custom = _next_weekday(6)
    c_post = client.post(
        "/scheduling/candidate",
        data={
            "token": cand_tok,
            "selection": "custom",
            "custom_date": d_custom,
            "custom_time": "11:00",
            "custom_remarks": "Morning works better",
        },
    )
    assert c_post.status_code == 200
    assert "sent to the interviewer for approval" in c_post.text
    h.run()

    # Fresh admin availability email sent with candidate's custom preference
    admin_mails = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")
    assert len(admin_mails) == 2
    assert d_custom in admin_mails[1].body_text

    # Admin approves the candidate's custom date
    token2 = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mails[1].body_html).group(1)
    assert client.post(
        "/scheduling/admin",
        data={"token": token2, "opt1_checked": "1", "opt1_date": d_custom, "opt1_time": "11:00"},
    ).status_code == 200
    h.run()

    cand_mail2 = h.outbox("sched_candidate_offer", to="cand2@example.org")[-1]
    cand_tok2 = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", cand_mail2.body_html).group(1)
    assert client.post("/scheduling/candidate", data={"token": cand_tok2, "selection": "option_1"}).status_code == 200
    h.run()
    assert h.app(app.id).state == AppState.INTERVIEW_SCHEDULED.value


def test_admin_none_available_reason_negotiation(h):
    _start_app(h, email="cand3@example.org", name="Vikram Rao")
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[0]
    token = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html).group(1)
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # Missing reason rejected
    assert client.post("/scheduling/admin", data={"token": token, "none_available": "1"}).status_code == 400

    # Valid reason sent to candidate
    r_post = client.post(
        "/scheduling/admin",
        data={"token": token, "none_available": "1", "none_reason": "Available only after 2:00 PM IST"},
    )
    assert r_post.status_code == 200
    assert "AWAITING_CANDIDATE_SELECTION" in r_post.text
    h.run()

    cand_mail = h.outbox("sched_candidate_offer", to="cand3@example.org")[0]
    assert "Available only after 2:00 PM IST" in cand_mail.body_text
    cand_tok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", cand_mail.body_html).group(1)
    assert client.get(f"/scheduling/candidate?token={cand_tok}").status_code == 200


def test_24h_expiry_expired_page_and_dashboard_resend_flow(h):
    app = _start_app(h, email="cand4@example.org", name="Kiran Nair")
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[0]
    token = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html).group(1)
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # Per-option validation error shown beside Option 1 when too soon
    bad_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    r_soon = client.post(
        "/scheduling/admin",
        data={"token": token, "opt1_checked": "1", "opt1_date": bad_date, "opt1_time": "09:30"},
    )
    assert r_soon.status_code == 400
    assert "opt-err" in r_soon.text

    # Submit Options 1 and 2 with valid future weekdays
    d1, d2 = _next_weekday(3), _next_weekday(5)
    r_ok = client.post(
        "/scheduling/admin",
        data={
            "token": token,
            "opt1_checked": "1", "opt1_date": d1, "opt1_time": "10:00",
            "opt2_checked": "1", "opt2_date": d2, "opt2_time": "14:00",
        },
    )
    assert r_ok.status_code == 200
    h.run()

    cand_mail = h.outbox("sched_candidate_offer", to="cand4@example.org")[0]
    assert "Option 1:" in cand_mail.body_html and "Option 2:" in cand_mail.body_html
    assert "Option 3:" not in cand_mail.body_html
    assert "within <strong>24 hours</strong>" in cand_mail.body_html
    cand_tok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", cand_mail.body_html).group(1)

    # Verify exact 24h expiry from issued timestamp
    with h.ctx.db.session() as s:
        off = s.scalar(select(CandidateSlotOffer).where(CandidateSlotOffer.application_id == app.id))
        assert off is not None
        out_row = h.outbox("sched_candidate_offer", to="cand4@example.org")[0]
        diff_hours = (off.expires_at - out_row.sent_at).total_seconds() / 3600.0
        assert 23.9 <= diff_hours <= 24.1

        # Simulate expiration (>24h)
        off.expires_at = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=5)

    r_exp = client.get(f"/scheduling/candidate?token={cand_tok}")
    assert r_exp.status_code == 410
    assert "Interview Scheduling Link Expired" in r_exp.text
    assert "/dashboard" not in r_exp.text
    assert "View in Admin Dashboard" not in r_exp.text
    assert "View in Recruitment Dashboard" not in r_exp.text
    assert "Priya Raman" in r_exp.text

    # Admin Dashboard shows EXPIRED offer and Resend Scheduling Offer button (recruiter client)
    recruiter_client = TestClient(create_app(h.ctx, h.orch))
    r_dash = recruiter_client.get(f"/dashboard/{app.id}")
    assert r_dash.status_code == 200
    assert "EXPIRED" in r_dash.text
    assert "Resend Scheduling Offer" in r_dash.text

    # Clicking Resend Scheduling Offer issues a fresh Admin availability request
    r_resend = recruiter_client.post(f"/dashboard/{app.id}/scheduling/resend", follow_redirects=False)
    assert r_resend.status_code == 303
    h.run()
    assert len(h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")) == 2


def test_candidate_preference_display_and_rbac(h):
    app = _start_app(h, email="cand5@example.org", name="Karthik Raj")
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[0]
    m_adm = re.search(r"http://127\.0\.0\.1:8000/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html)
    assert m_adm is not None
    admin_tok = m_adm.group(1)

    recruiter_client = TestClient(create_app(h.ctx, h.orch))
    cand_client = TestClient(create_app(h.ctx, h.orch))

    # 1. Recruiter dashboard & API are directly accessible without login
    r_dash_direct = recruiter_client.get("/dashboard", follow_redirects=False)
    assert r_dash_direct.status_code == 200
    r_api_direct = recruiter_client.get("/api/applications")
    assert r_api_direct.status_code == 200

    # 2. Admin submits Option 1
    d1 = _next_weekday(3)
    r_admin_sub = recruiter_client.post(
        "/scheduling/admin",
        data={
            "token": admin_tok,
            "opt1_checked": "1",
            "opt1_date": d1,
            "opt1_time": "10:00",
        },
    )
    assert r_admin_sub.status_code == 200
    h.run()
    cand_mail = h.outbox("sched_candidate_offer", to="cand5@example.org")[0]
    m_cand = re.search(r"http://127\.0\.0\.1:8000/scheduling/candidate\?token=([^\"&\s]+)", cand_mail.body_html)
    assert m_cand is not None
    cand_tok = m_cand.group(1)

    # 3. Candidate submits a custom preferred date/time (reschedule request)
    pref_date = _next_weekday(5)
    r_cand_sub = cand_client.post(
        "/scheduling/candidate",
        data={
            "token": cand_tok,
            "selection": "custom",
            "custom_date": pref_date,
            "custom_time": "14:30",
            "candidate_tz": "Asia/Kolkata",
            "custom_remarks": "Need afternoon slot",
        },
    )
    assert r_cand_sub.status_code == 200
    assert "sent to the interviewer for approval" in r_cand_sub.text
    assert "/dashboard" not in r_cand_sub.text
    assert "View in Recruitment Dashboard" not in r_cand_sub.text

    # 4. Re-opening submitted candidate link shows Already Submitted with exact message and no /dashboard link
    r_already = cand_client.get(f"/scheduling/candidate?token={cand_tok}")
    assert r_already.status_code == 409
    assert "Already Submitted" in r_already.text
    assert "Your interview availability response has already been recorded successfully. Your response is with the recruitment team. You will receive an email notification once your interview is scheduled." in r_already.text
    assert "/dashboard" not in r_already.text
    assert "View in Recruitment Dashboard" not in r_already.text

    # 5. Candidate session/token is strictly blocked (403) from all internal routes
    for path in ("/dashboard", f"/dashboard/{app.id}", "/admin/kb", "/activity-logs", "/api/applications", "/api/live-events"):
        r_blk = cand_client.get(path, follow_redirects=False)
        assert r_blk.status_code == 403, f"Expected 403 for {path}, got {r_blk.status_code}"

    r_tok_blk = recruiter_client.get(f"/dashboard?token={cand_tok}", follow_redirects=False)
    assert r_tok_blk.status_code == 403

    # 6. Process pipeline so Attempt 2 admin availability request is generated
    h.run()
    admin_out = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")
    assert len(admin_out) == 2
    m_adm2 = re.search(r"http://127\.0\.0\.1:8000/scheduling/admin\?token=([^\"&\s]+)", admin_out[1].body_html)
    assert m_adm2 is not None
    admin_tok_2 = m_adm2.group(1)

    # 7. Recruiter sees Candidate Preferred Interview Slot on Dashboard & Admin page directly without login
    r_dash2 = recruiter_client.get(f"/dashboard/{app.id}")
    assert r_dash2.status_code == 200
    assert "Candidate Preferred Interview Slot" in r_dash2.text
    assert pref_date in r_dash2.text
    assert "14:30" in r_dash2.text
    assert "Asia/Kolkata" in r_dash2.text

    r_adm2 = recruiter_client.get(f"/scheduling/admin?token={admin_tok_2}")
    assert r_adm2.status_code == 200
    assert "Candidate Preferred Interview Slot" in r_adm2.text
    assert pref_date in r_adm2.text
    assert "14:30" in r_adm2.text
    assert "Asia/Kolkata" in r_adm2.text
    assert "Use Candidate's Preferred Slot" in r_adm2.text

    # 8. Recruiter schedules using candidate's preferred slot (or another slot) and history is preserved
    r_adm2_sub = recruiter_client.post(
        "/scheduling/admin",
        data={
            "token": admin_tok_2,
            "opt1_checked": "1",
            "opt1_date": pref_date,
            "opt1_time": "14:30",
        },
    )
    assert r_adm2_sub.status_code == 200
    r_dash_after = recruiter_client.get(f"/dashboard/{app.id}")
    assert r_dash_after.status_code == 200
    assert "<td>1</td>" in r_dash_after.text
    assert "<td>2</td>" in r_dash_after.text
    assert "RESCHEDULE" in r_dash_after.text.upper()
