"""Email & candidate workflow enhancements: plain-text emails, loading overlay, policy acceptance by email reply."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from sqlalchemy import select

from app.agents.onboarding_workflow import candidate_documents_url, get_workflow_state
from app.agents.policy_acceptance import (
    ACCEPT, AMBIGUOUS, DECLINE, apply_policy_decision, classify_policy_reply,
)
from app.db.models import Application, EmailMessage
from app.services.plain_email import plain_text_to_html, render_email_html
from tests.phase4_helpers import HARNESS_KW, client, complete_interview
from tests.test_live_jitsi_interview import ADMIN, CAND

SAMPLE_PDF = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\ntrailer\n<<>>\n%%EOF"
SAMPLE_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SAMPLE_JPG = b"\xff\xd8\xff\xe0" + b"\x00" * 32


@pytest.fixture
def h(make_harness, tmp_path):
    pol = tmp_path / "policies"
    pol.mkdir()
    (pol / "Code_of_Conduct.pdf").write_bytes(SAMPLE_PDF)
    (pol / "notes.md").write_text("never attached")
    return make_harness(**{**HARNESS_KW, "ai_autopilot_enabled": False, "policy_documents_dir": pol})


def _auth_client(h):
    c = client(h)
    payload = base64.urlsafe_b64encode(
        json.dumps({"role": "recruiter", "exp": int(time.time()) + 3600}).encode()
    ).decode().rstrip("=")
    sig = hmac.new(h.ctx.settings.approval_secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    c.cookies.set("vtab_recruiter_session", f"{payload}.{sig}")
    return c


def _selected(h):
    app, _ = complete_interview(h)
    c = _auth_client(h)
    r = c.post(f"/dashboard/{app.id}/select", data={"note": "Great interview"}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    h.run()
    return app, c


def _wf(h, app_id):
    with h.ctx.db.session() as s:
        return get_workflow_state(s.get(Application, app_id))


def _reply(h, text, *, sender=CAND):
    o = h.outbox("candidate_policy_offer", to=CAND)[-1]
    h.send(sender=sender, sender_name="Kavya Iyer", subject="Re: " + o.subject, body=text,
           in_reply_to=o.rfc822_message_id, references=o.references)
    h.run()


def _upload_all_and_submit(h, c, app):
    with h.ctx.db.session() as s:
        url = candidate_documents_url(h.ctx, s.get(Application, app.id))
    tok = url.split("token=")[1]
    for key, fname, blob, mime in [("aadhaar_card", "a.pdf", SAMPLE_PDF, "application/pdf"),
                                   ("marksheet_10_12", "m.jpg", SAMPLE_JPG, "image/jpeg"),
                                   ("degree_certificate", "d.png", SAMPLE_PNG, "image/png")]:
        r = c.post(f"/candidate/documents/{app.id}/upload?token={tok}", data={"doc_key": key},
                   files={"file": (fname, blob, mime)}, follow_redirects=False)
        assert r.status_code == 303 and "ok=" in r.headers["location"]
    assert c.post(f"/candidate/documents/{app.id}/submit?token={tok}", follow_redirects=False).status_code == 303
    return tok


# ----------------------------------------------------------------------------- parsing (unit)
def test_policy_reply_parsing_reads_only_new_text():
    assert classify_policy_reply("YES, I AM INTERESTED") == ACCEPT
    assert classify_policy_reply("yes i'm interested, thank you!") == ACCEPT
    assert classify_policy_reply("NO, I AM NOT INTERESTED") == DECLINE
    assert classify_policy_reply("No - I am not interested anymore.") == DECLINE
    assert classify_policy_reply("YES, I AM INTERESTED\nNO, I AM NOT INTERESTED") == AMBIGUOUS
    quoted_only = ("Thanks for the email.\n\nOn Mon, 7 Dec 2026, HR wrote:\n"
                   "> YES, I AM INTERESTED\n> NO, I AM NOT INTERESTED\n")
    assert classify_policy_reply(quoted_only) is None
    assert classify_policy_reply("Yes, I will upload my documents tomorrow.") is None


def test_plain_text_html_has_no_cards_and_clickable_links():
    out = plain_text_to_html("Dear A & B,\n\nUpload here: https://x.example/upload?token=abc.\n")
    assert "white-space:pre-wrap" in out and "A &amp; B" in out
    assert 'href="https://x.example/upload?token=abc"' in out and "text-decoration:underline" in out
    assert ">https://x.example/upload?token=abc</a>." in out
    for clutter in ("<table", "border-radius", "background", "<button"):
        assert clutter not in out


def test_universal_html_formats_headings_labels_dividers_and_links():
    sample = (
        "1. CANDIDATE INFORMATION\n"
        "- Application ID : APP-123\n"
        "Join link : https://meet.example/room1\n"
        "--\n"
        "Reference details\n"
    )
    out = plain_text_to_html(sample)
    assert '<strong style="color:#0f172a;font-size:15px;">1. CANDIDATE INFORMATION</strong>' in out
    assert '<strong style="color:#334155;">Application ID : </strong>APP-123' in out
    assert '<strong style="color:#334155;">Join link : </strong><a href="https://meet.example/room1"' in out
    assert "<hr " in out
    assert '<strong style="color:#0f172a;font-size:15px;">Reference details</strong>' in out


def test_premium_email_ui_adapts_per_purpose():
    invite_html = render_email_html(
        "Dear Kavya,\n\nRole : Data Analyst\nJoin link : https://meet.example/abc\n\nPlease choose a slot within 24 hours.\n",
        subject="Interview Invitation",
        template_key="sched_candidate_offer",
        company_name="VTAB Square",
    )
    assert "background-color:#ffffff" in invite_html
    assert "VTAB Square" in invite_html
    assert "#0b2e6b" in invite_html
    assert "You're Invited to an Interview" in invite_html
    assert ">Join link &rarr;</a>" in invite_html
    assert "border-left:4px solid #f97316" in invite_html
    assert "<table" not in invite_html

    onb_html = render_email_html(
        "Dear Kavya,\n\nConfirmed Onboarding Summary:\n- Joining Date : 2027-01-15\n",
        subject="Onboarded",
        template_key="candidate_officially_onboarded",
    )
    assert "Congratulations! You Are Officially Onboarded" in onb_html
    assert "HR &amp; Onboarding" in onb_html

    for rendered in (invite_html, onb_html, plain_text_to_html("Hello")):
        assert "max-width" not in rendered
        assert "margin:0 auto" not in rendered and "margin: auto" not in rendered
        assert "width:100%" in rendered and "text-align:left" in rendered


# ----------------------------------------------------------------------------- email content
def test_doc_verification_email_is_plain_text_with_policy_attached(h):
    app, c = _selected(h)
    pol = h.outbox("candidate_policy_offer", to=CAND)[-1]
    assert pol.status == "SENT"
    assert len(pol.attachment_paths) == 1
    att_name = pol.attachment_paths[0]["filename"]
    assert "Policy_Agreement" in att_name and att_name.endswith(".pdf")
    body = pol.body_text
    for needle in ("Yes, I Am Interested:", "Not Interested:", "/candidate/policy/respond?token=",
                   "YES, I AM INTERESTED", "NO, I AM NOT INTERESTED", att_name, app.id):
        assert needle in body, needle
    assert "Yes, I Am Interested" in pol.body_html and "Not Interested" in pol.body_html
    assert "<table" not in pol.body_html
    assert _wf(h, app.id)["policy_status"] == "Pending"
    assert not h.outbox("candidate_doc_verification", to=CAND)
    # every candidate email carries candidate, role and Application ID
    sel = h.outbox("candidate_selected", to=CAND)[-1]
    assert app.id in sel.body_text

    # clicking "Yes, I Am Interested" button automatically sends Document Verification email
    import re
    m = re.search(r"Yes, I Am Interested:\s*(https?://\S+)", body)
    assert m, body
    accept_path = "/" + m.group(1).split("/", 3)[3]
    r = c.get(accept_path)
    assert r.status_code == 200 and "Policy Accepted" in r.text
    h.run()
    doc = h.outbox("candidate_doc_verification", to=CAND)[-1]
    assert doc.status == "SENT"
    assert "<table" not in doc.body_html and "background-color:#ffffff" in doc.body_html and "VTAB Square" in doc.body_html
    for needle in ("Aadhaar Card", "Degree / Graduation Certificate", "/candidate/documents/", app.id):
        assert needle in doc.body_text, needle
    assert _wf(h, app.id)["policy_status"] == "Accepted"
    assert _wf(h, app.id)["status"] == "Documents Pending"


# ----------------------------------------------------------------------------- YES
def test_yes_reply_accepts_policy_once(h):
    app, _ = _selected(h)
    _reply(h, "YES, I AM INTERESTED\n\nRegards,\nKavya")
    wf = _wf(h, app.id)
    assert wf["policy_status"] == "Accepted" and wf["status"] == "Documents Pending"
    assert any(x["status"] == "Policy Accepted" for x in wf["history"])
    assert any(x["status"] == "Documents Pending" for x in wf["history"])
    assert len(h.outbox("candidate_doc_verification", to=CAND)) == 1
    assert len(h.events(app.id, "POLICY_ACCEPTED")) == 1
    sent_before = len(h.outbox())

    # the same answer again is recorded as a duplicate and changes nothing
    _reply(h, "Yes, I am interested")
    assert len(h.events(app.id, "POLICY_ACCEPTED")) == 1
    assert len(h.events(app.id, "POLICY_REPLY_DUPLICATE")) == 1
    assert len(h.outbox()) == sent_before

    # re-processing an already applied email is a no-op
    with h.ctx.db.session() as s:
        em = s.scalars(select(EmailMessage).where(EmailMessage.application_id == app.id,
                                                  EmailMessage.direction == "IN")
                       .order_by(EmailMessage.id)).all()[-2]
        res = apply_policy_decision(s, h.ctx, s.get(Application, app.id), ACCEPT, actor=CAND, email=em)
        assert res["result"] == "ALREADY_PROCESSED"


def test_reply_from_another_address_is_not_applied(h):
    app, _ = _selected(h)
    _reply(h, "YES, I AM INTERESTED", sender="someone.else@example.org")
    assert _wf(h, app.id)["policy_status"] == "Pending"
    assert not h.events(app.id, "POLICY_ACCEPTED")


# ----------------------------------------------------------------------------- NO
def test_no_reply_stops_onboarding_and_notifies_recruiter(h):
    app, c = _selected(h)
    _reply(h, "NO, I AM NOT INTERESTED")
    wf = _wf(h, app.id)
    assert wf["policy_status"] == "Declined" and wf["status"] == "Not Interested"
    assert len(h.events(app.id, "CANDIDATE_NOT_INTERESTED")) == 1

    notice = h.outbox("recruiter_policy_notice", to=ADMIN)
    assert len(notice) == 1 and notice[0].status == "SENT"
    assert app.id in notice[0].body_text and "NOT INTERESTED" in notice[0].body_text

    # locked: no uploads, no verification, no onboarding
    with h.ctx.db.session() as s:
        url = candidate_documents_url(h.ctx, s.get(Application, app.id))
    tok = url.split("token=")[1]
    r = c.post(f"/candidate/documents/{app.id}/upload?token={tok}", data={"doc_key": "aadhaar_card"},
               files={"file": ("a.pdf", SAMPLE_PDF, "application/pdf")}, follow_redirects=False)
    assert "err=" in r.headers["location"]
    assert c.post(f"/dashboard/{app.id}/onboarding/verify-documents", data={"action": "APPROVE"}).status_code == 400
    assert "NO, I AM NOT INTERESTED" in c.get(f"/dashboard/{app.id}").text

    # a second NO does not notify the recruiter twice
    _reply(h, "no, i am not interested")
    assert len(h.outbox("recruiter_policy_notice", to=ADMIN)) == 1


def test_not_interested_button_stops_process_and_notifies_admin(h):
    import re
    app, c = _selected(h)
    pol = h.outbox("candidate_policy_offer", to=CAND)[-1]
    m = re.search(r"Not Interested:\s*(https?://\S+)", pol.body_text)
    assert m, pol.body_text
    decline_path = "/" + m.group(1).split("/", 3)[3]
    r = c.get(decline_path)
    assert r.status_code == 200 and "closed" in r.text.lower()
    h.run()
    wf = _wf(h, app.id)
    assert wf["policy_status"] == "Declined" and wf["status"] == "Not Interested"
    assert not h.outbox("candidate_doc_verification", to=CAND)
    notice = h.outbox("recruiter_policy_notice", to=ADMIN)
    assert len(notice) == 1 and notice[0].status == "SENT"
    with h.ctx.db.session() as s:
        assert s.get(Application, app.id).state == "WITHDRAWN"


# ----------------------------------------------------------------------------- gating
def test_onboarding_waits_for_policy_acceptance_then_completes(h):
    app, c = _selected(h)
    _upload_all_and_submit(h, c, app)
    r = c.post(f"/dashboard/{app.id}/onboarding/verify-documents", data={"action": "APPROVE"},
               follow_redirects=False)
    assert r.status_code == 303
    h.run()
    wf = _wf(h, app.id)
    assert wf["documents_verified"] and not wf.get("onboarded_at")
    assert wf["status"] == "Awaiting Policy Acceptance"
    assert not h.outbox("candidate_officially_onboarded")

    manual = c.post(f"/dashboard/{app.id}/onboarding/approve-send", data={
        "role_designation": "Data Analyst", "joining_date": "2027-01-15", "work_location": "Chennai",
        "reporting_manager": "Anita Rao", "onboarding_instructions": "Report at 9:30 AM.",
        "hr_contact_email": "hr@vtabsquare.com"})
    assert manual.status_code == 400 and "has not accepted the company policy" in manual.text

    _reply(h, "YES, I AM INTERESTED")
    wf = _wf(h, app.id)
    assert wf["policy_status"] == "Accepted" and wf["status"] == "Offer Letter Preparation"

    # Recruiter selects Joining Date, previews, and sends Offer Letter
    assert c.post(f"/dashboard/{app.id}/offer-letter/preview", data={"joining_date": "2027-01-15"}, follow_redirects=False).status_code == 303
    assert c.post(f"/dashboard/{app.id}/offer-letter/send", data={"joining_date": "2027-01-15"}, follow_redirects=False).status_code == 303
    h.run()
    ofr_mail = h.outbox("candidate_offer_letter", to=CAND)
    assert len(ofr_mail) == 1 and ofr_mail[0].status == "SENT"

    # Candidate accepts the Offer Letter -> automatically onboarded
    import re
    accept_url = re.search(r"ACCEPT OFFER:\s*(\S+)", ofr_mail[0].body_text).group(1)
    accept_path = accept_url.split("8000", 1)[1] if "8000" in accept_url else accept_url
    assert c.get(accept_path).status_code == 200
    h.run()
    wf = _wf(h, app.id)
    assert wf.get("onboarded_at")
    onb = h.outbox("candidate_officially_onboarded", to=CAND)
    assert len(onb) == 1 and onb[0].status == "SENT"


def test_recruiter_can_record_policy_decision(h):
    app, c = _selected(h)
    r = c.post(f"/dashboard/{app.id}/onboarding/policy", data={"decision": "ACCEPT"}, follow_redirects=False)
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    wf = _wf(h, app.id)
    assert wf["policy_status"] == "Accepted" and wf["policy_decision_source"] == "RECRUITER"
    assert c.post(f"/dashboard/{app.id}/onboarding/policy", data={"decision": "MAYBE"}).status_code == 400


# ----------------------------------------------------------------------------- loading overlay
def test_pages_include_loading_overlay(h):
    app, c = _selected(h)
    page = c.get(f"/dashboard/{app.id}").text
    assert 'id="vtabLoading"' in page and "Processing Your Request..." in page
    with h.ctx.db.session() as s:
        url = candidate_documents_url(h.ctx, s.get(Application, app.id))
    portal = c.get(url.split("8000", 1)[1] if "8000" in url else url).text
    assert 'id="vtabLoading"' in portal and "Uploading Document..." in portal
