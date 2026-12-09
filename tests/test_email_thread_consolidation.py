"""Email Thread Consolidation tests: one continuous Candidate thread + one continuous Recruiter thread per application."""
from __future__ import annotations

import re
from email import policy
from email.parser import BytesParser

from fastapi.testclient import TestClient
from sqlalchemy import select

from app import simtools
from app.agents.communication import dispatch_outbox, enqueue_email
from app.agents.onboarding_workflow import (
    DOC_LABELS,
    approve_and_send_onboarding,
    select_candidate,
    submit_candidate_documents,
    update_joining_status,
    upload_candidate_document,
    verify_candidate_documents,
)
from app.db.models import Application, EmailOutbox, EmailThread
from app.web import create_app
from tests.live_helpers import ADMIN, weekday


def _run_candidate_lifecycle(h, *, sender: str, name: str, role: str, slot_key: str = "MORNING"):
    """Run Ram / Rahul through application, scheduling, confirmation, selection, docs & onboarding."""
    resume = (
        simtools.DEMO_RESUME.replace("Priya Raman", name)
        .replace("priya.raman@example.org", sender)
    )
    if "python" in role.lower():
        resume += "\nSkills: Python, Django, Flask, FastAPI, REST APIs, PostgreSQL, SQL, Git, Docker, Backend Development\n"
    h.apply(
        resume_text=resume,
        sender=sender,
        sender_name=name,
        subject=f"Application - {role}",
        body=f"Applying for {role}.",
    )
    h.run()

    with h.ctx.db.session() as s:
        app_obj = s.scalar(select(Application).where(Application.reply_to_addr == sender))
        assert app_obj is not None
        app_id = app_obj.id

    # Shortlist approval (if still awaiting approval)
    ap_mails = [m for m in h.outbox("approval_request", to=ADMIN) if m.application_id == app_id]
    if ap_mails:
        atoken = re.search(r"token=([^\"&\s<]+)", ap_mails[-1].body_text).group(1)
        client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
        client.post(f"/approve/{atoken}", data={"decision": "SHORTLIST", "note": "Good match"})
    else:
        client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    h.run()

    # Schedule via default slots -> candidate Yes -> recruiter Confirm (with resume attachment)
    admin_avail = [m for m in h.outbox("sched_admin_availability", to=ADMIN) if m.application_id == app_id]
    assert admin_avail
    tok = re.search(r"/scheduling/admin\?token=([^\"&\s<]+)", admin_avail[-1].body_html).group(1)
    client.post("/scheduling/admin", data={"token": tok, "mode": "default_slots", "slot_date": weekday(4), "slot_keys": [slot_key]})

    cand_offer = [m for m in h.outbox("sched_candidate_offer", to=sender) if m.application_id == app_id][-1]
    ctok = re.search(r"/scheduling/candidate\?token=([^\"&\s<]+)", cand_offer.body_html).group(1)
    client.post("/scheduling/candidate", data={"token": ctok, "selection": "option_1"})

    admin_sel = [m for m in h.outbox("sched_admin_candidate_selected", to=ADMIN) if m.application_id == app_id][-1]
    conf_tok = re.search(r"/scheduling/admin/confirm\?token=([^\"&\s<]+)", admin_sel.body_html).group(1)
    client.post("/scheduling/admin/confirm", data={"token": conf_tok, "action": "confirm"})
    dispatch_outbox(h.ctx)

    # Selection + Doc upload & verification + Onboarding + Joined notifications
    with h.ctx.db.session() as s:
        select_candidate(s, h.ctx, app_id, actor=ADMIN, note="Selected after interview")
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


def test_candidate_and_recruiter_email_thread_consolidation(make_harness):
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        scheduling_enabled=True,
        scheduling_recruiter_confirmation=True,
        meeting_provider="jitsi",
        email_thread_unify_subject=True,
    )

    ram_id = _run_candidate_lifecycle(h, sender="ram@example.org", name="Ram Kumar", role="Python Developer", slot_key="MORNING")
    rahul_id = _run_candidate_lifecycle(h, sender="rahul@example.org", name="Rahul Sharma", role="Data Analyst", slot_key="AFTERNOON")

    with h.ctx.db.session() as s:
        threads = s.scalars(select(EmailThread)).all()
        ram_cand_th = [t for t in threads if t.application_id == ram_id and t.role_scope == "CANDIDATE"]
        ram_rec_th = [t for t in threads if t.application_id == ram_id and t.role_scope == "RECRUITER"]
        rahul_cand_th = [t for t in threads if t.application_id == rahul_id and t.role_scope == "CANDIDATE"]
        rahul_rec_th = [t for t in threads if t.application_id == rahul_id and t.role_scope == "RECRUITER"]

        assert len(ram_cand_th) == 1 and len(ram_rec_th) == 1
        assert len(rahul_cand_th) == 1 and len(rahul_rec_th) == 1

        # All 4 threads must be strictly distinct
        thread_ids = {
            ram_cand_th[0].id, ram_rec_th[0].id, rahul_cand_th[0].id, rahul_rec_th[0].id,
        }
        provider_tids = {
            ram_cand_th[0].provider_thread_id, ram_rec_th[0].provider_thread_id,
            rahul_cand_th[0].provider_thread_id, rahul_rec_th[0].provider_thread_id,
        }
        assert len(thread_ids) == 4
        assert None not in provider_tids and len(provider_tids) == 4

        # Verify Ram candidate outbox messages all share one thread, subject, and In-Reply-To / References
        ram_cand_mails = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == ram_id, EmailOutbox.to_addr == "ram@example.org")
            .order_by(EmailOutbox.created_at, EmailOutbox.id)
        ).all()
        assert len(ram_cand_mails) >= 5
        assert {m.email_thread_id for m in ram_cand_mails} == {ram_cand_th[0].id}
        assert {m.thread_id for m in ram_cand_mails} == {ram_cand_th[0].provider_thread_id}
        assert all("Ram Kumar" in m.subject and "Python Developer" in m.subject for m in ram_cand_mails)
        assert all(m.in_reply_to and m.references for m in ram_cand_mails)

        # Verify Ram recruiter outbox messages all share one separate thread + resume attachment preserved
        ram_rec_mails = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == ram_id, EmailOutbox.to_addr == ADMIN)
            .order_by(EmailOutbox.created_at, EmailOutbox.id)
        ).all()
        assert len(ram_rec_mails) >= 3
        assert {m.email_thread_id for m in ram_rec_mails} == {ram_rec_th[0].id}
        assert {m.thread_id for m in ram_rec_mails} == {ram_rec_th[0].provider_thread_id}
        rec_mids = {m.rfc822_message_id for m in ram_rec_mails}
        root_mails = [m for m in ram_rec_mails if m.in_reply_to == ""]
        assert len(root_mails) == 1
        assert root_mails[0].rfc822_message_id == ram_rec_th[0].root_message_id
        for m in ram_rec_mails:
            if m is not root_mails[0]:
                assert m.in_reply_to in rec_mids
                assert ram_rec_th[0].root_message_id in m.references
                assert m.subject.startswith("Re: Recruitment Process – Ram Kumar – Python Developer")
        assert any(m.attachment_paths for m in ram_rec_mails)
        # Candidate never receives recruiter-only resume attachment or evaluation notices
        assert all(not m.attachment_paths for m in ram_cand_mails)

        # Verify Rahul's threads are completely separate from Ram's
        rahul_cand_mails = s.scalars(
            select(EmailOutbox).where(EmailOutbox.application_id == rahul_id, EmailOutbox.to_addr == "rahul@example.org")
        ).all()
        assert {m.email_thread_id for m in rahul_cand_mails} == {rahul_cand_th[0].id}
        assert all("Rahul Sharma" in m.subject and "Data Analyst" in m.subject for m in rahul_cand_mails)


def test_queued_batch_inherits_provider_thread_id_and_mime_headers(make_harness):
    """When multiple emails are queued before dispatch, email #2 inherits email #1's provider thread_id and MIME headers."""
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        email_thread_unify_subject=True,
    )
    h.apply(sender="ram2@example.org", sender_name="Ram Two", subject="Application - Python Developer", body="Python dev")
    h.run()

    with h.ctx.db.session() as s:
        app_obj = s.scalar(select(Application).where(Application.reply_to_addr == "ram2@example.org"))
        assert app_obj is not None
        o1 = enqueue_email(
            s, h.ctx, template_key="candidate_selected", to_addr="ram2@example.org",
            variables={}, idempotency_key="batch-1", category="CANDIDATE_ONBOARDING", application=app_obj,
            subject_override="Congratulations! You Have Been Selected", body_override="You have been selected.",
        )
        assert o1 is not None
        id1 = o1.id

    dispatch_outbox(h.ctx)

    with h.ctx.db.session() as s:
        app_obj = s.scalar(select(Application).where(Application.reply_to_addr == "ram2@example.org"))
        o2 = enqueue_email(
            s, h.ctx, template_key="candidate_officially_onboarded", to_addr="ram2@example.org",
            variables={}, idempotency_key="batch-2", category="CANDIDATE_ONBOARDING", application=app_obj,
            subject_override="Congratulations! You Are Officially Onboarded", body_override="You are onboarded.",
        )
        assert o2 is not None
        id2 = o2.id

    dispatch_outbox(h.ctx)

    with h.ctx.db.session() as s:
        r1 = s.get(EmailOutbox, id1)
        r2 = s.get(EmailOutbox, id2)
        assert r1.status == "SENT" and r2.status == "SENT"
        assert r1.thread_id and r2.thread_id == r1.thread_id
        assert r2.in_reply_to == r1.rfc822_message_id
        assert r1.rfc822_message_id in r2.references

    eml_files = sorted(h.settings.sim_outbox_dir.glob("*.eml"))
    parsed = [BytesParser(policy=policy.default).parsebytes(p.read_bytes()) for p in eml_files]
    by_mid = {str(m["Message-ID"]).strip(): m for m in parsed}
    m1 = by_mid[r1.rfc822_message_id]
    m2 = by_mid[r2.rfc822_message_id]
    assert str(m2["In-Reply-To"]).strip() == str(m1["Message-ID"]).strip()
    assert str(m1["Message-ID"]).strip() in str(m2["References"])
