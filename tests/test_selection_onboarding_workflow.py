"""End-to-end tests for Recruiter Approval, Document Verification & Automated Onboarding Workflow."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest

from app.agents.onboarding_workflow import candidate_documents_url, candidate_portal_url
from app.db.models import Application, EmailOutbox
from tests.phase4_helpers import HARNESS_KW, candidate_reply, client, complete_interview


@pytest.fixture
def h(make_harness):
    return make_harness(**{**HARNESS_KW, "ai_autopilot_enabled": False})


def _auth_client(h):
    c = client(h)
    payload = base64.urlsafe_b64encode(
        json.dumps({"role": "recruiter", "exp": int(time.time()) + 3600}).encode()
    ).decode().rstrip("=")
    sig = hmac.new(h.ctx.settings.approval_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    c.cookies.set("vtab_recruiter_session", f"{payload}.{sig}")
    return c


def test_recruiter_reject_prevents_onboarding(h):
    app, _ = complete_interview(h)
    c = _auth_client(h)

    r_rej = c.post(f"/dashboard/{app.id}/reject", data={"note": "Not a fit"}, follow_redirects=False)
    assert r_rej.status_code == 303
    rej_mails = h.outbox("candidate_rejected")
    assert len(rej_mails) == 1 and rej_mails[0].status == "SENT"
    assert not h.outbox("candidate_doc_verification")
    assert c.post(f"/dashboard/{app.id}/select").status_code == 400
    assert "Rejected" in c.get(f"/dashboard/{app.id}").text


def test_full_approval_document_verification_and_onboarding_workflow(h):
    app, _ = complete_interview(h)
    c = _auth_client(h)

    # 1. Subsequent steps are locked before recruiter approval
    assert c.post(f"/dashboard/{app.id}/onboarding/verify-documents", data={"action": "APPROVE"}).status_code == 400
    assert c.post(f"/dashboard/{app.id}/onboarding/approve-send", data={"role_designation": "Data Analyst"}).status_code == 400

    # 2. Recruiter clicks Approve Candidate -> Selected + Congratulatory email + Policy Offer email (with Yes / Not Interested)
    r_sel = c.post(f"/dashboard/{app.id}/select", data={"note": "Great interview"}, follow_redirects=False)
    assert r_sel.status_code == 303
    assert len(h.outbox("candidate_selected")) == 1
    assert h.outbox("candidate_selected")[0].subject in {"Congratulations! You Have Been Selected", "Recruitment Process – Kavya Iyer – Data Analyst"}
    pol_mails = h.outbox("candidate_policy_offer")
    assert len(pol_mails) == 1
    assert pol_mails[0].status == "SENT"
    assert "Yes, I Am Interested:" in pol_mails[0].body_text and "Not Interested:" in pol_mails[0].body_text
    assert not h.outbox("candidate_doc_verification")

    # 2b. Candidate accepts the company policy -> automatically sends Document Verification email
    candidate_reply(h, "YES, I AM INTERESTED", template="candidate_policy_offer")
    with h.ctx.db.session() as s:
        assert s.get(Application, app.id).profile_snapshot["onboarding_workflow"]["policy_status"] == "Accepted"
    doc_mails = h.outbox("candidate_doc_verification")
    assert len(doc_mails) == 1
    assert doc_mails[0].subject in {"Congratulations! You Have Been Selected - Document Verification Required", "Recruitment Process – Kavya Iyer – Data Analyst"}
    assert doc_mails[0].status == "SENT"

    # Duplicate approve click does not send duplicate emails
    assert c.post(f"/dashboard/{app.id}/select", follow_redirects=False).status_code == 303
    assert len(h.outbox("candidate_selected")) == 1

    # 3. Candidate opens Document Verification Portal & uploads documents
    with h.ctx.db.session() as s:
        fresh_app = s.get(Application, app.id)
        doc_url = candidate_documents_url(h.ctx, fresh_app)
        portal_url = candidate_portal_url(h.ctx, fresh_app)
    doc_path_q = doc_url.split("8000", 1)[1] if "8000" in doc_url else doc_url
    tok = doc_path_q.split("token=")[1]
    assert c.get(f"/candidate/documents/{app.id}?token=bad").status_code == 403
    assert c.get(doc_path_q).status_code == 200

    # Invalid file type rejected
    r_bad = c.post(
        f"/candidate/documents/{app.id}/upload?token={tok}",
        data={"doc_key": "aadhaar_card"},
        files={"file": ("bad.exe", b"MZ123", "application/octet-stream")},
        follow_redirects=True,
    )
    assert "Invalid file type" in r_bad.text

    # Upload only 2 of 3 -> submit is blocked
    sample_pdf = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
    sample_png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    sample_jpg = b"\xff\xd8\xff\xe0" + b"\x00" * 32
    doc_page = c.get(doc_path_q).text
    assert "Aadhaar Card" in doc_page and "10th / 12th Marksheet" in doc_page and "Degree / Graduation Certificate" in doc_page
    assert "Address Proof" not in doc_page and "Updated Resume" not in doc_page

    for key, fname, blob, mime in [
        ("aadhaar_card", "aadhaar.pdf", sample_pdf, "application/pdf"),
        ("marksheet_10_12", "marks.jpg", sample_jpg, "image/jpeg"),
    ]:
        assert c.post(
            f"/candidate/documents/{app.id}/upload?token={tok}",
            data={"doc_key": key},
            files={"file": (fname, blob, mime)},
            follow_redirects=False,
        ).status_code == 303

    r_missing_sub = c.post(f"/candidate/documents/{app.id}/submit?token={tok}", follow_redirects=True)
    assert "Degree / Graduation Certificate" in r_missing_sub.text

    # Upload 3rd mandatory document
    assert c.post(
        f"/candidate/documents/{app.id}/upload?token={tok}",
        data={"doc_key": "degree_certificate"},
        files={"file": ("degree.png", sample_png, "image/png")},
        follow_redirects=False,
    ).status_code == 303

    # Submit documents -> Documents Submitted + Recruiter notification email
    r_sub = c.post(f"/candidate/documents/{app.id}/submit?token={tok}", follow_redirects=False)
    assert r_sub.status_code == 303
    rec_mails = h.outbox("recruiter_docs_submitted")
    assert len(rec_mails) == 1 and rec_mails[0].status == "SENT"

    # Recruiter can securely view uploaded file
    r_view = c.get(f"/dashboard/{app.id}/onboarding/documents/aadhaar_card")
    assert r_view.status_code == 200 and r_view.content.startswith(b"%PDF")

    # 4. Recruiter requests correction for individual document (marksheet_10_12)
    r_corr = c.post(
        f"/dashboard/{app.id}/onboarding/verify-documents",
        data={"action": "CORRECT_ONE:marksheet_10_12", "note": "Image blurry"},
        follow_redirects=False,
    )
    assert r_corr.status_code == 303
    corr_mails = h.outbox("candidate_doc_correction")
    assert len(corr_mails) == 1 and "10th / 12th Marksheet" in corr_mails[0].body_text

    # Candidate re-uploads marksheet_10_12 and resubmits
    c.post(
        f"/candidate/documents/{app.id}/upload?token={tok}",
        data={"doc_key": "marksheet_10_12"},
        files={"file": ("marks_clear.pdf", sample_pdf, "application/pdf")},
        follow_redirects=False,
    )
    c.post(f"/candidate/documents/{app.id}/submit?token={tok}", follow_redirects=False)

    # 5. Recruiter approves all 3 documents individually -> opens Offer Letter Preparation -> Preview -> Send
    for dk in ("aadhaar_card", "marksheet_10_12", "degree_certificate"):
        assert c.post(
            f"/dashboard/{app.id}/onboarding/verify-documents",
            data={"action": f"APPROVE_ONE:{dk}", "note": "Verified"},
            follow_redirects=False,
        ).status_code == 303
    assert c.post(f"/dashboard/{app.id}/offer-letter/preview", data={"joining_date": "2027-01-15"}, follow_redirects=False).status_code == 303
    assert c.post(f"/dashboard/{app.id}/offer-letter/send", data={"joining_date": "2027-01-15"}, follow_redirects=False).status_code == 303
    h.run()
    ofr_mails = h.outbox("candidate_offer_letter")
    assert len(ofr_mails) == 1 and ofr_mails[0].status == "SENT"

    # 5b. Candidate clicks ACCEPT OFFER -> automatically moves to Onboarded & sends email
    import re
    accept_url = re.search(r"ACCEPT OFFER:\s*(\S+)", ofr_mails[0].body_text).group(1)
    accept_path = accept_url.split("8000", 1)[1] if "8000" in accept_url else accept_url
    assert c.get(accept_path).status_code == 200
    h.run()

    dash_html = c.get(f"/dashboard/{app.id}").text
    assert "7. Onboarding Details" not in dash_html
    assert "4. Policy Document" in dash_html and "8. Offer Letter Release" in dash_html
    assert "9. Onboarded" in dash_html and "10. Joined" not in dash_html
    assert "Confirmed Onboarding Summary:" in dash_html

    # 6. Recruiter approves & sends final onboarding email -> Onboarded + exact message
    r_onb = c.post(
        f"/dashboard/{app.id}/onboarding/approve-send",
        data={
            "role_designation": "Data Analyst",
            "department": "Analytics",
            "joining_date": "2027-01-15",
            "work_location": "Chennai Office (Hybrid)",
            "reporting_manager": "Anita Rao",
            "reporting_manager_contact": "anita@vtabsquare.com",
            "required_documents": "Verified",
            "onboarding_instructions": "Report at 9:30 AM.",
            "document_submission_method": "Candidate Portal",
            "hr_contact_email": "hr@vtabsquare.com",
            "document_submission_deadline": "2026-12-20",
            "candidate_response_deadline": "2026-12-25",
        },
        follow_redirects=False,
    )
    assert r_onb.status_code == 303
    onb_mails = h.outbox("candidate_officially_onboarded")
    assert len(onb_mails) == 1
    assert onb_mails[0].subject in {"Congratulations! You Are Officially Onboarded", "Recruitment Process – Kavya Iyer – Data Analyst"}
    assert "officially onboarded with" in onb_mails[0].body_text.lower()
    assert onb_mails[0].status == "SENT"

    rec_onb_mails = h.outbox("recruiter_status_notification")
    assert len(rec_onb_mails) == 1 and rec_onb_mails[0].status == "SENT"
    assert "Onboarded" in rec_onb_mails[0].subject or "Onboarded" in rec_onb_mails[0].body_text
    assert app.id in rec_onb_mails[0].body_text

    # 7. Further joining status updates sync dashboard, emails, and Candidate Status Portal
    r_upd = c.post(f"/dashboard/{app.id}/onboarding/status", data={"status": "Joined", "note": "Stage: Joined"}, follow_redirects=False)
    assert r_upd.status_code == 303
    assert len(h.outbox("candidate_onboarding_status")) == 1

    rec_all_mails = h.outbox("recruiter_status_notification")
    assert len(rec_all_mails) == 2 and rec_all_mails[-1].status == "SENT"
    assert "Joined" in rec_all_mails[-1].subject or "Joined" in rec_all_mails[-1].body_text
    assert app.id in rec_all_mails[-1].body_text and app.reply_to_addr in rec_all_mails[-1].body_text

    # Duplicate Joined post does not send duplicate recruiter email
    assert c.post(f"/dashboard/{app.id}/onboarding/status", data={"status": "Joined"}, follow_redirects=False).status_code == 303
    assert len(h.outbox("recruiter_status_notification")) == 2

    portal_path_q = portal_url.split("8000", 1)[1] if "8000" in portal_url else portal_url
    r_portal = c.get(portal_path_q)
    assert r_portal.status_code == 200 and "Joined" in r_portal.text

    # 8. Email failure retry works cleanly
    with h.ctx.db.session() as s:
        s.add(EmailOutbox(
            id="OUT-DEAD-TEST-1",
            idempotency_key=f"cand-onb-dead-test:{app.id}",
            category="CANDIDATE_ONBOARDING",
            template_key="candidate_onboarding_status",
            template_version="v1",
            application_id=app.id,
            to_addr=app.reply_to_addr,
            subject="Retry Test",
            body_text="Retry body",
            body_html="",
            rfc822_message_id=f"<dead-test-{app.id}@vtab.local>",
            status="DEAD",
            attempts=6,
            max_attempts=6,
            last_error="SMTP timeout",
        ))
    assert "Retry Send" in c.get(f"/dashboard/{app.id}").text
    assert c.post(f"/dashboard/{app.id}/onboarding/retry-email/OUT-DEAD-TEST-1", follow_redirects=False).status_code == 303
    with h.ctx.db.session() as s:
        assert s.get(EmailOutbox, "OUT-DEAD-TEST-1").status == "SENT"

    # 9. Once onboarded, no meeting link, interview reminder, or scheduling email is ever sent
    from app.agents.communication import enqueue_email
    from app.scheduling.agent import start_scheduling
    with h.ctx.db.session() as s:
        db_app = s.get(Application, app.id)
        assert start_scheduling(h.ctx, s, db_app, reason="post-onboarding-test") is None
        for tpl in ("sched_candidate_offer", "sched_candidate_confirmed_live", "sched_interview_reminder_live"):
            assert enqueue_email(
                s, h.ctx, template_key=tpl, to_addr=db_app.reply_to_addr,
                variables={"candidate_name": "Test", "job_title": "Data Analyst", "round_name": "R1",
                           "when": "Tomorrow", "timezone": "IST", "meet_url": "https://meet.example/1",
                           "interview_ref": "IVW-1", "who": "candidate", "when_short": "Tomorrow",
                           "display_tz": "IST", "options": "1", "expires_at": "Tomorrow", "offer_ref": "OFR-1"},
                idempotency_key=f"post-onb:{tpl}:{app.id}", category="CANDIDATE_SCHEDULING",
                application=db_app,
            ) is None
