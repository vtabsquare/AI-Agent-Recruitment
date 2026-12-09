"""Shared helpers for the Interview Workflow Improvements live-interview tests (Phases 4-7)."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.db.models import InterviewSession
from app.web import create_app

ADMIN = "vitabsquare@gmail.com"


def live_harness(make_harness, **kw):
    base = dict(recruitment_mailbox="careers@vtab-test.example", approver_allowlist=[ADMIN],
                scheduling_admin_allowlist=[ADMIN], scheduling_enabled=True,
                scheduling_recruiter_confirmation=True, meeting_provider="jitsi")
    base.update(kw)
    return make_harness(**base)


def weekday(days_ahead: int) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.isoformat()


def booked_session(h, email="kavya.iyer@example.org", name="Kavya Iyer") -> tuple[str, TestClient]:
    """Apply -> default slot -> candidate Yes -> recruiter Confirm; return (interview session id, client)."""
    h.apply(resume_text=simtools.DEMO_RESUME.replace("Priya Raman", name), sender=email, sender_name=name,
            subject="Application - Data Analyst", body="Applying.")
    h.run()
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    tok = re.search(r"/scheduling/admin\?token=([^\"&\s<]+)",
                    h.outbox("sched_admin_availability", to=ADMIN)[-1].body_html).group(1)
    client.post("/scheduling/admin", data={"token": tok, "mode": "default_slots", "slot_date": weekday(3),
                                           "slot_keys": ["MORNING"]})
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)",
                     h.outbox("sched_candidate_offer", to=email)[-1].body_html).group(1)
    client.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1"})
    conf = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)",
                     h.outbox("sched_admin_candidate_selected", to=ADMIN)[-1].body_html).group(1)
    assert client.post("/scheduling/admin/confirm", data={"token": conf, "action": "confirm"}).status_code == 200
    app = h.app()
    with h.ctx.db.session() as s:
        sess = s.scalar(select(InterviewSession).where(InterviewSession.application_id == app.id))
        assert sess is not None
        return sess.id, client
