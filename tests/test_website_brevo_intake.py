"""Tests for website career application emails relayed via Brevo (extracting candidate Email field)."""
from __future__ import annotations

from sqlalchemy import select

from app import simtools
from app.db.models import Application, Candidate, EmailOutbox
from app.integrations.gmail_client import GmailProvider
from tests.live_helpers import ADMIN


def test_gmail_should_fetch_allows_brevo_career_application_but_skips_marketing(make_harness):
    h = make_harness(recruitment_mailbox="vitabsquare@gmail.com", approver_allowlist=[ADMIN])
    gp = GmailProvider(h.settings)

    class _FakeExec:
        def __init__(self, data):
            self._data = data

        def execute(self, **kwargs):
            return self._data

    class _FakeMessages:
        def __init__(self, payloads):
            self._payloads = payloads

        def get(self, userId, id, format, metadataHeaders):
            return _FakeExec(self._payloads[id])

    class _FakeUsers:
        def __init__(self, payloads):
            self._m = _FakeMessages(payloads)

        def messages(self):
            return self._m

    class _FakeSvc:
        def __init__(self, payloads):
            self._u = _FakeUsers(payloads)

        def users(self):
            return self._u

    payloads = {
        "m_app": {
            "payload": {
                "headers": [
                    {"name": "From", "value": "VTab Square AI Team <vitabsquare@11400954.brevosend.com>"},
                    {"name": "Subject", "value": "Application for Full Stack AI Developer (React + Node + Python)"},
                ],
                "parts": [{"filename": "resume_17981199494406_sm88e.docx"}],
            }
        },
        "m_promo": {
            "payload": {
                "headers": [
                    {"name": "From", "value": "Brevo Newsletter <news@brevosend.com>"},
                    {"name": "Subject", "value": "Monthly Product Updates"},
                ],
                "parts": [],
            }
        },
    }
    gp._service = _FakeSvc(payloads)
    assert gp.should_fetch("m_app") is True
    assert gp.should_fetch("m_promo") is False


def test_website_brevo_application_uses_email_field_from_body(make_harness):
    h = make_harness(
        recruitment_mailbox="vitabsquare@gmail.com",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
    )
    resume = (
        simtools.DEMO_RESUME.replace("Priya Raman", "Aakaash Padhmanaban")
        .replace("priya.raman@example.org", "aakaashpadhmanaban@gmail.com")
        + "\nSkills: Python, Django, FastAPI, React, Node.js, PostgreSQL, SQL\n"
    )
    body = (
        "New career application\n\n"
        "Role: Python Developer\n"
        "Candidate: Aakaash Padhmanaban\n"
        "Email: aakaashpadhmanaban@gmail.com\n"
        "Phone: +919629631022\n"
        "LinkedIn: Not provided\n"
        "Resume: https://example.supabase.co/storage/v1/object/public/resumes/resume_sm88e.pdf\n"
        "Note: No additional note\n"
    )
    h.apply(
        resume_text=resume,
        sender="vitabsquare@11400954.brevosend.com",
        sender_name="VTab Square AI Team",
        subject="Application for Python Developer",
        body=body,
    )
    h.run()

    with h.ctx.db.session() as s:
        cand = s.scalar(select(Candidate).where(Candidate.email == "aakaashpadhmanaban@gmail.com"))
        assert cand is not None
        assert cand.full_name == "Aakaash Padhmanaban"
        assert cand.phone == "+919629631022"
        assert s.scalar(select(Candidate).where(Candidate.email == "vitabsquare@11400954.brevosend.com")) is None

        app_obj = s.scalar(select(Application).where(Application.candidate_id == cand.id))
        assert app_obj is not None
        assert app_obj.reply_to_addr == "aakaashpadhmanaban@gmail.com"
        assert app_obj.source == "WEBSITE_BREVO"

        ack_rows = s.scalars(
            select(EmailOutbox).where(
                EmailOutbox.application_id == app_obj.id,
                EmailOutbox.template_key == "acknowledgement",
            )
        ).all()
        assert len(ack_rows) == 1
        assert ack_rows[0].to_addr == "aakaashpadhmanaban@gmail.com"
        assert s.scalars(
            select(EmailOutbox).where(EmailOutbox.to_addr == "vitabsquare@11400954.brevosend.com")
        ).all() == []
