"""Candidate-Wise Email Thread Management tests: one continuous thread per candidate for both candidate and recruiter."""
from __future__ import annotations

import re

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.agents.communication import dispatch_outbox
from app.agents.onboarding_workflow import (
    DOC_LABELS,
    approve_and_send_onboarding,
    select_candidate,
    submit_candidate_documents,
    update_joining_status,
    upload_candidate_document,
    verify_candidate_documents,
)
from app.agents.policy_acceptance import ACCEPT, apply_policy_decision
from app.db.models import Application, EmailOutbox
from app.web import create_app
from tests.live_helpers import ADMIN, weekday


def _run_candidate_lifecycle(h, *, sender: str, name: str, role: str, slot_key: str = "MORNING"):
    resume = (
        simtools.DEMO_RESUME.replace("Priya Raman", name)
        .replace("priya.raman@example.org", sender)
    )
    if "python" in role.lower():
        resume += "\nSkills: Python, Django, Flask, FastAPI, REST APIs, PostgreSQL, SQL, Git, Docker, Backend Development\n"
    h.apply(resume_text=resume, sender=sender, sender_name=name, subject=f"Application - {role}", body=f"Applying {role}")
    h.run()

    with h.ctx.db.session() as s:
        app_obj = s.scalar(select(Application).where(Application.reply_to_addr == sender))
        assert app_obj is not None
        app_id = app_obj.id

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    ap_mails = [m for m in h.outbox("approval_request", to=ADMIN) if m.application_id == app_id]
    if ap_mails:
        atoken = re.search(r"token=([^\"&\s<]+)", ap_mails[-1].body_text).group(1)
        client.post(f"/approve/{atoken}", data={"decision": "SHORTLIST", "note": "Good match"})
        h.run()

    admin_avail = [m for m in h.outbox("sched_admin_availability", to=ADMIN) if m.application_id == app_id]
    tok = re.search(r"/scheduling/admin\?token=([^\"&\s<]+)", admin_avail[-1].body_html).group(1)
    client.post("/scheduling/admin", data={"token": tok, "mode": "default_slots", "slot_date": weekday(4), "slot_keys": [slot_key]})

    cand_offer = [m for m in h.outbox("sched_candidate_offer", to=sender) if m.application_id == app_id][-1]
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)", cand_offer.body_html).group(1)
    client.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1"})

    admin_sel = [m for m in h.outbox("sched_admin_candidate_selected", to=ADMIN) if m.application_id == app_id][-1]
    conf_tok = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)", admin_sel.body_html).group(1)
    client.post("/scheduling/admin/confirm", data={"token": conf_tok, "action": "confirm"})
    dispatch_outbox(h.ctx)

    with h.ctx.db.session() as s:
        select_candidate(s, h.ctx, app_id, actor=ADMIN, note="Selected after interview")
        apply_policy_decision(s, h.ctx, s.get(Application, app_id), ACCEPT, actor=ADMIN, source="RECRUITER")
        for doc_key in DOC_LABELS:
            upload_candidate_document(s, h.ctx, app_id, doc_key=doc_key, filename=f"{doc_key}.pdf", data=b"%PDF-1.4\n%ok\n")
        submit_candidate_documents(s, h.ctx, app_id)
        verify_candidate_documents(s, h.ctx, app_id, action="APPROVE", actor=ADMIN)
        approve_and_send_onboarding(
            s, h.ctx, app_id,
            form_data={"role_designation": role, "joining_date": "2027-01-15", "work_location": "Chennai",
                       "reporting_manager": "Lead", "onboarding_instructions": "Report at 10 AM",
                       "hr_contact_email": ADMIN},
            actor=ADMIN,
        )
        update_joining_status(s, h.ctx, app_id, new_status="Joined", actor=ADMIN, note="Joined team")
    dispatch_outbox(h.ctx)
    return app_id


def test_candidate_wise_email_threads_for_candidate_and_recruiter(make_harness):
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        scheduling_enabled=True,
        scheduling_recruiter_confirmation=True,
        meeting_provider="jitsi",
    )
    karthik_id = _run_candidate_lifecycle(h, sender="karthik@example.org", name="Karthik", role="Python Developer", slot_key="MORNING")
    mohammed_id = _run_candidate_lifecycle(h, sender="mohammed@example.org", name="Mohammed", role="Data Analyst", slot_key="AFTERNOON")
    with h.ctx.db.session() as s:
        k_cand = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == karthik_id, EmailOutbox.to_addr == "karthik@example.org")
            .order_by(EmailOutbox.created_at.asc(), EmailOutbox.id.asc())
        ).all()
        k_rec = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == karthik_id, EmailOutbox.to_addr == ADMIN)
            .order_by(EmailOutbox.created_at.asc(), EmailOutbox.id.asc())
        ).all()
        m_cand = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == mohammed_id, EmailOutbox.to_addr == "mohammed@example.org")
            .order_by(EmailOutbox.created_at.asc(), EmailOutbox.id.asc())
        ).all()
        m_rec = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == mohammed_id, EmailOutbox.to_addr == ADMIN)
            .order_by(EmailOutbox.created_at.asc(), EmailOutbox.id.asc())
        ).all()

        assert len(k_cand) >= 5
        assert len(k_rec) >= 3
        assert len(m_cand) >= 5
        assert len(m_rec) >= 3

        # One thread per candidate & recipient (consistent subject, email_thread_id, thread_id, and chained headers)
        for group in (k_cand, k_rec, m_cand, m_rec):
            assert len({m.email_thread_id for m in group}) == 1
            assert len({m.subject for m in group}) == 1
            assert len({m.thread_id for m in group if m.thread_id}) == 1
            msg_ids = {m.rfc822_message_id for m in group}
            in_thread_replies = [m for m in group if m.in_reply_to in msg_ids]
            assert len(in_thread_replies) == len(group) - 1
            assert all(m.in_reply_to in (m.references or "") for m in in_thread_replies)

        # Separate threads across different candidates and between candidate vs recruiter
        assert len({k_cand[0].email_thread_id, k_rec[0].email_thread_id, m_cand[0].email_thread_id, m_rec[0].email_thread_id}) == 4
        assert len({k_cand[0].thread_id, k_rec[0].thread_id, m_cand[0].thread_id, m_rec[0].thread_id}) == 4


def test_candidate_outbound_thread_does_not_attach_to_recruiter_inbox_thread(make_harness):
    """Candidate emails (Application Received, Shortlisted, etc.) must go only to the candidate
    and must NOT attach to the initial inbound application email thread in the recruiter's Inbox.
    """
    from app.db.models import EmailMessage

    h = make_harness(
        recruitment_mailbox="vitabsquare@gmail.com",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        scheduling_enabled=True,
        scheduling_recruiter_confirmation=True,
        meeting_provider="jitsi",
    )
    app_id = _run_candidate_lifecycle(
        h, sender="vtabmigrationtool123@gmail.com", name="Vtab Dev", role="Data Analyst", slot_key="MORNING"
    )
    with h.ctx.db.session() as s:
        inbound = s.scalar(
            select(EmailMessage).where(EmailMessage.application_id == app_id, EmailMessage.direction == "IN")
            .order_by(EmailMessage.received_at.asc(), EmailMessage.id.asc())
        )
        assert inbound is not None
        cand_out = s.scalars(
            select(EmailOutbox).where(
                EmailOutbox.application_id == app_id,
                EmailOutbox.to_addr == "vtabmigrationtool123@gmail.com",
            ).order_by(EmailOutbox.created_at.asc(), EmailOutbox.id.asc())
        ).all()
        assert len(cand_out) >= 2
        # Candidate-facing emails (acknowledgement, shortlist, etc.) never target the recruiter mailbox
        recruiter_cand_mails = s.scalars(
            select(EmailOutbox).where(
                EmailOutbox.application_id == app_id,
                EmailOutbox.to_addr == "vitabsquare@gmail.com",
                EmailOutbox.template_key.in_(["acknowledgement", "shortlist", "sched_candidate_offer"]),
            )
        ).all()
        assert recruiter_cand_mails == []
        # First candidate email starts a clean outbound thread (no In-Reply-To/References to the inbound Inbox email)
        first = cand_out[0]
        assert not first.in_reply_to
        assert inbound.rfc822_message_id not in (first.references or "")
        if inbound.thread_id:
            assert first.thread_id != inbound.thread_id


def test_gmail_rewritten_message_id_propagates_to_thread_and_pending_siblings(make_harness):
    """When Gmail assigns its own Message-ID (<...@mail.gmail.com>) on send, subsequent and
    already-queued emails in the same thread must chain onto Gmail's real Message-ID so
    candidate and recruiter inboxes group them into one thread.
    """
    from app.agents.communication import dispatch_outbox, enqueue_email
    from app.db.models import EmailThread
    from app.domain.schemas import SendResult

    h = make_harness(
        recruitment_mailbox="vitabsquare@gmail.com",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
    )
    resume = simtools.DEMO_RESUME.replace("Priya Raman", "Arjun Rao").replace("priya.raman@example.org", "arjun@example.org")
    h.apply(resume_text=resume, sender="arjun@example.org", sender_name="Arjun Rao", subject="Apply Data Analyst", body="Resume attached")
    h.run()

    with h.ctx.db.session() as s:
        app_obj = s.scalar(select(Application).where(Application.reply_to_addr == "arjun@example.org"))
        assert app_obj is not None
        app_id = app_obj.id

        # Queue two emails before dispatching the first, simulating Gmail rewriting Message-ID
        r1 = enqueue_email(
            s, h.ctx, template_key="acknowledgement", to_addr="arjun@example.org",
            variables={}, idempotency_key=f"gw-1:{app_id}", category="CANDIDATE_INFO",
            application=app_obj, subject_override="Application Received", body_override="We received your application.",
        )
        r2 = enqueue_email(
            s, h.ctx, template_key="shortlist", to_addr="arjun@example.org",
            variables={}, idempotency_key=f"gw-2:{app_id}", category="CANDIDATE_OUTCOME",
            application=app_obj, subject_override="Shortlisted", body_override="You have been shortlisted.",
        )
        assert r1 is not None and r2 is not None
        r1_id, r2_id = r1.id, r2.id

    orig_send = h.ctx.mail.send
    call_num = {"n": 0}

    def fake_gmail_send(msg):
        res = orig_send(msg)
        call_num["n"] += 1
        return SendResult(
            provider_message_id=res.provider_message_id,
            thread_id="gmail-thread-arjun-1",
            rfc822_message_id=f"<CAF_REAL_{call_num['n']}@mail.gmail.com>",
        )

    h.ctx.mail.send = fake_gmail_send
    try:
        sent = dispatch_outbox(h.ctx, limit=10)
        assert sent >= 2
    finally:
        h.ctx.mail.send = orig_send

    with h.ctx.db.session() as s:
        row1 = s.get(EmailOutbox, r1_id)
        row2 = s.get(EmailOutbox, r2_id)
        assert row1.rfc822_message_id == "<CAF_REAL_1@mail.gmail.com>"
        assert row2.in_reply_to == "<CAF_REAL_1@mail.gmail.com>"
        assert "<CAF_REAL_1@mail.gmail.com>" in (row2.references or "")
        assert row1.thread_id
        assert row2.thread_id == row1.thread_id
        eth = s.get(EmailThread, row1.email_thread_id)
        assert eth.last_message_id == "<CAF_REAL_2@mail.gmail.com>"
