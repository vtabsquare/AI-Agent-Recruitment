"""Candidate-Wise Email Grouping tests: 1 consolidated email per candidate batch, separate emails across candidates."""
from __future__ import annotations

from email import policy
from email.parser import BytesParser

from sqlalchemy import select

from app import simtools
from app.agents.communication import dispatch_outbox, enqueue_email
from app.db.models import Application, EmailOutbox
from tests.live_helpers import ADMIN


def _apply_cand(h, *, sender: str, name: str, role: str) -> Application:
    resume = (
        simtools.DEMO_RESUME.replace("Priya Raman", name)
        .replace("priya.raman@example.org", sender)
    )
    if "python" in role.lower():
        resume += "\nSkills: Python, Django, Flask, FastAPI, REST APIs, PostgreSQL, SQL, Git\n"
    h.apply(resume_text=resume, sender=sender, sender_name=name, subject=f"Application - {role}", body=f"Applying {role}")
    h.run()
    with h.ctx.db.session() as s:
        app_obj = s.scalar(select(Application).where(Application.reply_to_addr == sender))
        assert app_obj is not None
        return app_obj


def test_same_candidate_multiple_updates_grouped_into_one_email(make_harness):
    """Scenario 1: 4 updates for the same candidate in one batch -> 1 consolidated email with 4 sections."""
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        email_thread_unify_subject=True,
    )
    app_obj = _apply_cand(h, sender="cand.one@example.org", name="Cand One", role="Python Developer")
    before_eml = set(h.settings.sim_outbox_dir.glob("*.eml"))

    with h.ctx.db.session() as s:
        a = s.get(Application, app_obj.id)
        for idx, (tpl, subj, body) in enumerate([
            ("sched_candidate_confirmation_live", "Interview Scheduled", "Your interview is scheduled for Friday 11:00 AM."),
            ("candidate_onboarding_status", "Interview Status Updated", "Your interview status is now Live Ready."),
            ("candidate_selected", "Evaluation Completed", "Your interview evaluation is completed."),
            ("candidate_officially_onboarded", "Interview Result Updated", "Congratulations! You are selected for onboarding."),
        ], 1):
            enqueue_email(
                s, h.ctx, template_key=tpl, to_addr="cand.one@example.org",
                variables={}, idempotency_key=f"grp-same-{idx}", category="CANDIDATE_ONBOARDING",
                application=a, subject_override=subj, body_override=body,
            )

    sent_count = dispatch_outbox(h.ctx, limit=20)
    assert sent_count == 4

    new_emls = sorted(set(h.settings.sim_outbox_dir.glob("*.eml")) - before_eml)
    # Exactly ONE consolidated email was sent for this candidate's 4 updates
    assert len(new_emls) == 1
    msg = BytesParser(policy=policy.default).parsebytes(new_emls[0].read_bytes())
    body = msg.get_body(preferencelist=("plain",)).get_content()
    assert "Update 1:" in body and "Interview Scheduled" in body
    assert "Update 2:" in body and "Interview Status Updated" in body
    assert "Update 3:" in body and "Evaluation Completed" in body
    assert "Update 4:" in body and "Interview Result Updated" in body

    with h.ctx.db.session() as s:
        rows = s.scalars(select(EmailOutbox).where(EmailOutbox.idempotency_key.like("grp-same-%"))).all()
        assert len(rows) == 4 and all(r.status == "SENT" for r in rows)


def test_different_candidates_receive_separate_emails(make_harness):
    """Scenario 2: Updates for Candidate A, B, and C -> 3 completely separate emails (never mixed)."""
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
        email_thread_unify_subject=True,
    )
    app_a = _apply_cand(h, sender="cand.a@example.org", name="Cand A", role="Data Analyst")
    app_b = _apply_cand(h, sender="cand.b@example.org", name="Cand B", role="Python Developer")
    app_c = _apply_cand(h, sender="cand.c@example.org", name="Cand C", role="Data Analyst")
    before_eml = set(h.settings.sim_outbox_dir.glob("*.eml"))

    with h.ctx.db.session() as s:
        for app_row, email, tag in [
            (s.get(Application, app_a.id), "cand.a@example.org", "ALPHA-UPDATE"),
            (s.get(Application, app_b.id), "cand.b@example.org", "BETA-UPDATE"),
            (s.get(Application, app_c.id), "cand.c@example.org", "GAMMA-UPDATE"),
        ]:
            enqueue_email(
                s, h.ctx, template_key="candidate_onboarding_status", to_addr=email,
                variables={}, idempotency_key=f"grp-diff-{tag}", category="CANDIDATE_ONBOARDING",
                application=app_row, subject_override=tag, body_override=f"Update for {tag}",
            )

    sent_count = dispatch_outbox(h.ctx, limit=20)
    assert sent_count == 3

    new_emls = sorted(set(h.settings.sim_outbox_dir.glob("*.eml")) - before_eml)
    assert len(new_emls) == 3
    by_to = {}
    for p in new_emls:
        m = BytesParser(policy=policy.default).parsebytes(p.read_bytes())
        by_to[str(m["To"]).strip().lower()] = m.get_body(preferencelist=("plain",)).get_content()

    assert "ALPHA-UPDATE" in by_to["cand.a@example.org"] and "BETA-UPDATE" not in by_to["cand.a@example.org"]
    assert "BETA-UPDATE" in by_to["cand.b@example.org"] and "GAMMA-UPDATE" not in by_to["cand.b@example.org"]
    assert "GAMMA-UPDATE" in by_to["cand.c@example.org"] and "ALPHA-UPDATE" not in by_to["cand.c@example.org"]
