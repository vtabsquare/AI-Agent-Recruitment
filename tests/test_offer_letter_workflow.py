"""Tests for Automated Offer Letter Generation, Acceptance/Rejection, and Onboarding Workflow."""
from __future__ import annotations

import base64
import hashlib
import hmac
import io
import json
import re
import time

import pytest
from pypdf import PdfReader

from app.agents.offer_letter import OFFER_ACCEPT, sign_offer_decision_token
from app.agents.onboarding_workflow import candidate_documents_url
from app.db.models import Application, CandidateOfferLetter
from tests.phase4_helpers import HARNESS_KW, candidate_reply, client, complete_interview

SAMPLE_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"


@pytest.fixture
def h(make_harness, tmp_path):
    pol = tmp_path / "policies"
    pol.mkdir()
    (pol / "Code_of_Conduct.pdf").write_bytes(SAMPLE_PDF)
    return make_harness(**{**HARNESS_KW, "ai_autopilot_enabled": False, "policy_documents_dir": pol})


def _auth_client(h):
    c = client(h)
    payload = base64.urlsafe_b64encode(
        json.dumps({"role": "recruiter", "exp": int(time.time()) + 3600}).encode()
    ).decode().rstrip("=")
    sig = hmac.new(h.ctx.settings.approval_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    c.cookies.set("vtab_recruiter_session", f"{payload}.{sig}")
    return c


def _advance_to_verified_docs(h, c):
    app, _ = complete_interview(h)
    assert c.post(f"/dashboard/{app.id}/select", follow_redirects=False).status_code == 303
    candidate_reply(h, "YES, I AM INTERESTED", template="candidate_policy_offer")

    with h.ctx.db.session() as s:
        doc_url = candidate_documents_url(h.ctx, s.get(Application, app.id))
    tok = doc_url.split("token=")[1]
    for key in ("aadhaar_card", "marksheet_10_12", "degree_certificate"):
        assert c.post(
            f"/candidate/documents/{app.id}/upload?token={tok}",
            data={"doc_key": key},
            files={"file": (f"{key}.pdf", SAMPLE_PDF, "application/pdf")},
            follow_redirects=False,
        ).status_code == 303
    assert c.post(f"/candidate/documents/{app.id}/submit?token={tok}", follow_redirects=False).status_code == 303

    # Offer letter MUST NOT be issued before recruiter approves documents
    assert not h.outbox("candidate_offer_letter")
    assert c.get(f"/dashboard/{app.id}/offer-letter.pdf").status_code == 404

    assert c.post(
        f"/dashboard/{app.id}/onboarding/verify-documents",
        data={"action": "APPROVE", "note": "All verified"},
        follow_redirects=False,
    ).status_code == 303
    h.run()

    # After document approval: Offer Letter Preparation opens, offer email NOT sent yet
    assert not h.outbox("candidate_offer_letter")
    dash_prep = c.get(f"/dashboard/{app.id}").text
    assert "Offer Letter Preparation" in dash_prep and 'name="joining_date"' in dash_prep

    # Sending before previewing is blocked
    assert c.post(
        f"/dashboard/{app.id}/offer-letter/send",
        data={"joining_date": "2027-02-01"},
        follow_redirects=False,
    ).status_code == 400

    # Recruiter selects Joining Date and clicks Preview Offer Letter
    assert c.post(
        f"/dashboard/{app.id}/offer-letter/preview",
        data={"joining_date": "2027-02-01"},
        follow_redirects=False,
    ).status_code == 303
    prev_pdf = c.get(f"/dashboard/{app.id}/offer-letter.pdf")
    assert prev_pdf.status_code == 200
    prev_txt = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(prev_pdf.content)).pages)
    assert "2027-02-01" in prev_txt and "Priya Raman" in prev_txt

    # Recruiter confirms preview and clicks Send Offer Letter
    assert c.post(
        f"/dashboard/{app.id}/offer-letter/send",
        data={"joining_date": "2027-02-01"},
        follow_redirects=False,
    ).status_code == 303
    h.run()
    return app


def test_offer_letter_accept_triggers_onboarding_and_prevents_duplicates(h):
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)

    # Personalized offer letter email sent with PDF attachment & ACCEPT/REJECT buttons
    ofr_mails = h.outbox("candidate_offer_letter")
    assert len(ofr_mails) == 1 and ofr_mails[0].status == "SENT"
    body = ofr_mails[0].body_text
    assert "ACCEPT OFFER:" in body and "REJECT OFFER:" in body
    assert len(ofr_mails[0].attachment_paths) == 1

    # Verify PDF content is personalized and never hardcodes Mohammed Yasin
    pdf_resp = c.get(f"/dashboard/{app.id}/offer-letter.pdf")
    assert pdf_resp.status_code == 200
    pdf_txt = "\n".join(p.extract_text() for p in PdfReader(io.BytesIO(pdf_resp.content)).pages)
    assert "Priya Raman" in pdf_txt
    assert "Mohammed Yasin" not in pdf_txt
    assert "Janakiammal Estate" not in pdf_txt
    assert "Vignesh Raja S" not in pdf_txt

    # Duplicate document approval does not issue a second offer letter
    assert c.post(
        f"/dashboard/{app.id}/onboarding/verify-documents",
        data={"action": "APPROVE"},
        follow_redirects=False,
    ).status_code == 303
    assert len(h.outbox("candidate_offer_letter")) == 1

    # Expired / tampered token rejected safely
    assert c.get("/candidate/offer/respond?token=tampered.sig").status_code == 403
    with h.ctx.db.session() as s:
        ofr = s.query(CandidateOfferLetter).filter_by(application_id=app.id).one()
        expired_tok = sign_offer_decision_token(h.ctx, app.id, ofr.id, OFFER_ACCEPT, ttl_seconds=-10)
    assert c.get(f"/candidate/offer/respond?token={expired_tok}").status_code == 403

    # Candidate clicks ACCEPT OFFER -> Offer Accepted -> Onboarded + official onboarding email + recruiter notice
    accept_url = re.search(r"ACCEPT OFFER:\s*(\S+)", body).group(1)
    accept_path = accept_url.split("8000", 1)[1] if "8000" in accept_url else accept_url
    r_acc = c.get(accept_path)
    assert r_acc.status_code == 200 and "Offer Accepted" in r_acc.text
    h.run()

    with h.ctx.db.session() as s:
        fresh_app = s.get(Application, app.id)
        wf = fresh_app.profile_snapshot["onboarding_workflow"]
        assert wf["status"] == "Onboarded"
        assert wf["offer_status"] == "ACCEPTED"
        assert wf.get("onboarded_at")
        assert s.get(CandidateOfferLetter, ofr.id).status == "ACCEPTED"

    onb_mails = h.outbox("candidate_officially_onboarded")
    assert len(onb_mails) == 1 and onb_mails[0].status == "SENT"
    assert "2027-02-01" in onb_mails[0].body_text  # exact same selected Joining Date
    assert len(onb_mails[0].attachment_paths) >= 1  # policy + offer documents attached
    assert len(h.outbox("recruiter_status_notification")) == 1

    # Repeated click on ACCEPT OFFER is idempotent (no duplicate onboarding email)
    assert c.get(accept_path).status_code == 200
    assert len(h.outbox("candidate_officially_onboarded")) == 1


def test_offer_letter_reject_terminates_onboarding_and_notifies_recruiter(h):
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)

    body = h.outbox("candidate_offer_letter")[0].body_text
    reject_url = re.search(r"REJECT OFFER:\s*(\S+)", body).group(1)
    reject_path = reject_url.split("8000", 1)[1] if "8000" in reject_url else reject_url

    r_rej = c.get(reject_path)
    assert r_rej.status_code == 200 and "Offer Declined" in r_rej.text
    h.run()

    with h.ctx.db.session() as s:
        fresh_app = s.get(Application, app.id)
        wf = fresh_app.profile_snapshot["onboarding_workflow"]
        assert wf["status"] == "Offer Rejected"
        assert wf["offer_status"] == "REJECTED"
        assert not wf.get("onboarded_at")
        ofr = s.query(CandidateOfferLetter).filter_by(application_id=app.id).one()
        assert ofr.status == "REJECTED"

    # No onboarding confirmation email sent; recruiter notified
    assert not h.outbox("candidate_officially_onboarded")
    rec_ofr = h.outbox("recruiter_offer_notice")
    assert len(rec_ofr) == 1 and rec_ofr[0].status == "SENT"
    assert "REJECTED" in rec_ofr[0].body_text

    # Onboarding workflow is locked (manual approve-send and repeated reject are safe)
    assert c.post(
        f"/dashboard/{app.id}/onboarding/approve-send",
        data={
            "role_designation": "Data Analyst",
            "joining_date": "2027-01-15",
            "work_location": "Remote",
            "reporting_manager": "HR",
            "onboarding_instructions": "Report",
            "hr_contact_email": "hr@vtabsquare.com",
        },
    ).status_code == 400
    assert c.get(reject_path).status_code == 200
    assert len(h.outbox("recruiter_offer_notice")) == 1

    # Deleting candidate with both CandidatePolicyAgreement and CandidateOfferLetter succeeds cleanly (no FK error)
    r_del = c.post(
        f"/dashboard/{app.id}/delete",
        data={"reviewer": h.ctx.settings.approver_allowlist[0]},
        follow_redirects=False,
    )
    assert r_del.status_code == 303
    with h.ctx.db.session() as s:
        assert s.get(Application, app.id) is None


def test_no_scheduling_emails_sent_after_offer_letter_release(h):
    from app.agents.communication import enqueue_email
    from app.scheduling.agent import start_scheduling

    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)

    with h.ctx.db.session() as s:
        db_app = s.get(Application, app.id)
        assert start_scheduling(h.ctx, s, db_app, reason="post-offer-test") is None
        for tpl in (
            "sched_candidate_offer",
            "sched_candidate_message",
            "sched_candidate_reminder",
            "sched_admin_notice",
            "sched_admin_reminder",
            "sched_interview_reminder_live",
        ):
            rcpt = db_app.reply_to_addr if "candidate" in tpl or "interview" in tpl else h.ctx.settings.approver_allowlist[0]
            cat = "CANDIDATE_SCHEDULING" if "candidate" in tpl or "interview" in tpl else "SCHEDULING_ADMIN"
            assert enqueue_email(
                s, h.ctx, template_key=tpl, to_addr=rcpt,
                variables={
                    "candidate_name": "Priya", "job_title": "Data Analyst", "round_name": "R1",
                    "when": "Tomorrow", "timezone": "IST", "meet_url": "https://meet.example/1",
                    "interview_ref": "IVW-1", "who": "candidate", "when_short": "Tomorrow",
                    "display_tz": "IST", "options": "1", "expires_at": "Tomorrow", "offer_ref": "OFR-1",
                    "message": "Update", "heading": "Notice", "body": "Update",
                    "reminder_no": "1", "request_ref": "SRQ-1", "escalation_target": "admin",
                },
                idempotency_key=f"post-offer-guard:{tpl}:{app.id}",
                category=cat,
                application=db_app,
            ) is None


def test_role_based_email_routing_isolates_candidates_and_recruiters(h):
    from app.agents.communication import enqueue_email

    c = _auth_client(h)
    app_a = _advance_to_verified_docs(h, c)
    recruiter_addr = h.ctx.settings.approver_allowlist[0]

    # Second candidate with a distinct email
    h.apply(
        sender="meera.k@example.org",
        sender_name="Meera Krishnan",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
        resume_text="Meera Krishnan\nEmail: meera.k@example.org\nSkills: SQL, Python\nExperience: 3 years",
    )
    h.run()
    with h.ctx.db.session() as s:
        db_a = s.get(Application, app_a.id)
        db_b = s.query(Application).filter(Application.reply_to_addr == "meera.k@example.org").one()

        # Candidate-only template MUST NOT be delivered to recruiter or to another candidate
        with pytest.raises(ValueError):
            enqueue_email(
                s, h.ctx, template_key="candidate_selected", to_addr=recruiter_addr,
                variables={"candidate_name": "Priya", "job_title": "Data Analyst", "application_ref": db_a.id,
                           "hr_contact_email": recruiter_addr},
                idempotency_key=f"cross-cand-rec:{db_a.id}", category="CANDIDATE_ONBOARDING", application=db_a,
            )
        with pytest.raises(ValueError):
            enqueue_email(
                s, h.ctx, template_key="candidate_selected", to_addr="meera.k@example.org",
                variables={"candidate_name": "Priya", "job_title": "Data Analyst", "application_ref": db_a.id,
                           "hr_contact_email": recruiter_addr},
                idempotency_key=f"cross-cand-b:{db_a.id}", category="CANDIDATE_ONBOARDING", application=db_a,
            )

        # Recruiter-only template MUST NOT be delivered to candidate A or B
        assert enqueue_email(
            s, h.ctx, template_key="recruiter_offer_notice", to_addr=db_a.reply_to_addr,
            variables={"candidate_name": "Priya", "candidate_email": db_a.reply_to_addr, "job_title": "Data Analyst",
                       "application_ref": db_a.id, "offer_id": "OFR-1", "offer_status": "Offer Rejected",
                       "notice_title": "Rejected", "notice_body": "Rejected", "updated_at": "now",
                       "dashboard_url": "http://localhost/dashboard"},
            idempotency_key=f"cross-rec-cand:{db_a.id}", category="ADMIN_NOTIFICATION", application=db_a,
        ) is None
        assert db_b.reply_to_addr == "meera.k@example.org"
