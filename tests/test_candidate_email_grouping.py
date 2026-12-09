"""Separate Recruitment Emails tests: every notification is sent as an independent email with its own subject."""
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


def test_multiple_updates_for_same_candidate_sent_as_separate_emails(make_harness):
    """Each recruitment notification for the same candidate must be dispatched as a separate independent email."""
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
    )
    app_obj = _apply_cand(h, sender="cand.sep@example.org", name="Cand Sep", role="Python Developer")
    before_eml = set(h.settings.sim_outbox_dir.glob("*.eml"))

    with h.ctx.db.session() as s:
        a = s.get(Application, app_obj.id)
        for idx, (tpl, subj, body) in enumerate([
            ("sched_candidate_confirmation_live", "Interview Scheduled – Python Developer", "Your interview is scheduled."),
            ("candidate_onboarding_status", "Interview Status Updated – Python Developer", "Interview status updated."),
            ("candidate_selected", "Congratulations! You Have Been Selected", "You have been selected."),
            ("candidate_officially_onboarded", "Congratulations! You Are Officially Onboarded", "You are onboarded."),
        ], 1):
            enqueue_email(
                s, h.ctx, template_key=tpl, to_addr="cand.sep@example.org",
                variables={}, idempotency_key=f"sep-same-{idx}", category="CANDIDATE_ONBOARDING",
                application=a, subject_override=subj, body_override=body,
            )

    sent_count = dispatch_outbox(h.ctx, limit=20)
    assert sent_count == 4

    new_emls = sorted(set(h.settings.sim_outbox_dir.glob("*.eml")) - before_eml)
    assert len(new_emls) == 4
    subjects = []
    for p in new_emls:
        m = BytesParser(policy=policy.default).parsebytes(p.read_bytes())
        subjects.append(str(m["Subject"]))
        assert not m["In-Reply-To"]
        assert not m["References"]
    assert len(set(subjects)) == 4

    with h.ctx.db.session() as s:
        rows = s.scalars(select(EmailOutbox).where(EmailOutbox.idempotency_key.like("sep-same-%"))).all()
        assert len(rows) == 4 and all(r.status == "SENT" and not r.in_reply_to and not r.references for r in rows)


def test_different_candidates_receive_separate_emails(make_harness):
    """Updates for Candidate A, B, and C dispatch as 3 separate emails with distinct subjects."""
    h = make_harness(
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=[ADMIN],
        scheduling_admin_allowlist=[ADMIN],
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
                variables={}, idempotency_key=f"sep-diff-{tag}", category="CANDIDATE_ONBOARDING",
                application=app_row, subject_override=tag, body_override=f"Update for {tag}",
            )

    sent_count = dispatch_outbox(h.ctx, limit=20)
    assert sent_count == 3
    new_emls = sorted(set(h.settings.sim_outbox_dir.glob("*.eml")) - before_eml)
    assert len(new_emls) == 3
