"""Interview Workflow Improvements - Phase 2: recruiter confirmation email with candidate profile summary and the
candidate's original resume attached."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import Application, CandidateDocument, EmailOutbox
from app.scheduling.candidate_brief import build_candidate_brief, deterministic_summary, primary_resume_attachment
from app import simtools
from app.web import create_app

ADMIN = "vitabsquare@gmail.com"
SUBJECT = "Interview Confirmed – Candidate Profile & Resume"


def _weekday(days_ahead: int) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


@pytest.fixture(params=["jitsi", "google_meet"])
def h(request, make_harness):
    return make_harness(recruitment_mailbox="careers@vtab-test.example", approver_allowlist=[ADMIN],
                        scheduling_admin_allowlist=[ADMIN], scheduling_enabled=True,
                        scheduling_recruiter_confirmation=True, meeting_provider=request.param)


def _confirmed(h, email="kavya.iyer@example.org", name="Kavya Iyer"):
    h.apply(resume_text=simtools.DEMO_RESUME.replace("Priya Raman", name), sender=email, sender_name=name,
            subject="Application - Data Analyst", body="Applying.")
    h.run()
    app = h.app()
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    tok = re.search(r"/scheduling/admin\?token=([^\"&\s<]+)",
                    h.outbox("sched_admin_availability", to=ADMIN)[-1].body_html).group(1)
    assert client.post("/scheduling/admin", data={"token": tok, "mode": "default_slots", "slot_date": _weekday(3),
                                                  "slot_keys": ["MORNING"]}).status_code == 200
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)",
                     h.outbox("sched_candidate_offer", to=email)[-1].body_html).group(1)
    client.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1"})
    # no recruiter profile email before the recruiter confirms
    assert not [m for m in h.outbox(to=ADMIN) if m.subject == SUBJECT]
    sel = h.outbox("sched_admin_candidate_selected", to=ADMIN)[-1]
    conf = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)", sel.body_html).group(1)
    assert client.post("/scheduling/admin/confirm", data={"token": conf, "action": "confirm"}).status_code == 200
    return app


def _recruiter_mail(h) -> EmailOutbox:
    mails = [m for m in h.outbox(to=ADMIN) if m.template_key.startswith("sched_interviewer_confirmation")]
    assert len(mails) == 1
    return mails[0]


def test_recruiter_email_has_profile_summary_link_and_resume(h):
    app = _confirmed(h)
    m = _recruiter_mail(h)
    assert m.subject in {SUBJECT, "Recruitment Process – Kavya Iyer – Data Analyst"}
    body = m.body_text
    for needle in ("Kavya Iyer", "kavya.iyer@example.org", "Data Analyst", "Total experience", " years",
                   "SQL", "Power BI", "Acme Retail Analytics", "Northwind Services",
                   "Profile summary", "Asia/Kolkata", "11:00"):
        assert needle in body, needle
    assert "Education (reference only" not in body
    if h.settings.meeting_provider == "jitsi":
        assert "/interview/recruiter/" in body and "token=REC-" in body
    for needle in ("CANDIDATE PROFILE", "Kavya Iyer", "Power BI", "Profile summary", "Acme Retail Analytics"):
        assert needle in m.body_html, needle
    # original resume attached, owned by this application only
    atts = m.attachment_paths or []
    assert len(atts) == 1
    with h.ctx.db.session() as s:
        doc = s.get(CandidateDocument, atts[0]["document_id"])
        assert doc.application_id == app.id and doc.is_primary_resume
        assert atts[0]["storage_key"] == doc.storage_path and atts[0]["filename"] == doc.original_filename
        assert atts[0]["mime"] == "application/pdf"
        assert h.ctx.storage.get(doc.storage_path)[:4] == b"%PDF"
    # the candidate never receives the profile email or the resume
    cand_mails = h.outbox(to="kavya.iyer@example.org")
    assert all(m2.subject != SUBJECT and not m2.attachment_paths for m2 in cand_mails)


def test_resume_attachment_is_delivered_by_the_dispatcher(h):
    _confirmed(h)
    h.release_retries()
    h.run()
    m = _recruiter_mail(h)
    with h.ctx.db.session() as s:
        row = s.get(EmailOutbox, m.id)
        assert row.status == "SENT", row.last_error
    sent = list(h.settings.sim_outbox_dir.rglob("*.eml"))
    blob = b"".join(p.read_bytes() for p in sent if SUBJECT.encode() in p.read_bytes()
                    or b"Candidate Profile" in p.read_bytes() or b"Recruitment Process" in p.read_bytes())
    assert b"Resume.pdf" in blob


def test_attachment_is_never_taken_from_another_application(h):
    app_a = _confirmed(h, "first.cand@example.org", "First Cand")
    h.apply(resume_text=simtools.DEMO_RESUME.replace("Priya Raman", "Second Cand"), sender="second.cand@example.org",
            sender_name="Second Cand", subject="Application - Data Analyst", body="Applying.")
    h.run()
    with h.ctx.db.session() as s:
        app_b = s.scalars(select(Application).where(Application.reply_to_addr == "second.cand@example.org")).first()
        doc_a = s.scalars(select(CandidateDocument).where(CandidateDocument.application_id == app_a.id)).first()
        # tamper: point B's primary document at A's resume -> must be ignored
        app_b.primary_document_id = doc_a.id
        s.flush()
        att = primary_resume_attachment(h.ctx, s, app_b)
        assert att is None or att["application_id"] == app_b.id and att["document_id"] != doc_a.id


def test_deterministic_summary_fallback_without_llm(h):
    app = _confirmed(h, "sum.cand@example.org", "Sum Cand")
    with h.ctx.db.session() as s:
        b = build_candidate_brief(h.ctx, s, s.get(Application, app.id))
    assert b["summary_source"] == "DETERMINISTIC"
    assert "Data Analyst" in b["summary"] and "SQL" in b["summary"]
    assert deterministic_summary("X", "Role", {}) == "X is a candidate for the Role role."
