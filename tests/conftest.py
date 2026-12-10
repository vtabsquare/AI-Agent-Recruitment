"""Test harness: isolated simulation environment per test (temp DB, temp mail folders, mocked integrations)."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
from sqlalchemy import select

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import simtools  # noqa: E402
from app.config import Mode, Settings  # noqa: E402
from app.context import build_context  # noqa: E402
from app.db.models import Application, ApprovalRequest, EmailOutbox, WorkflowEvent, utcnow  # noqa: E402
from app.integrations.llm import NullLLM  # noqa: E402
from app.logging_setup import setup_logging  # noqa: E402
from app.orchestrator import Orchestrator  # noqa: E402

MAILBOX = "careers@vtab-test.example"
APPROVER = "hr.manager@example.com"
OTHER_APPROVER = "other.manager@example.com"
CANDIDATE = "priya.raman.demo@example.org"


def _legacy_jobs_file(tmp: Path) -> Path:
    """config/jobs.json without the explicit per-round durations (legacy suites keep their 45-minute rounds)."""
    import json
    data = json.loads((ROOT / "config" / "jobs.json").read_text(encoding="utf-8"))
    for j in data.get("jobs", []):
        j.pop("interview_rounds", None)
    tmp.mkdir(parents=True, exist_ok=True)
    out = tmp / "jobs_legacy.json"
    out.write_text(json.dumps(data), encoding="utf-8")
    return out


class Harness:
    def __init__(self, tmp: Path, llm=None, **overrides):
        settings = Settings(
            mode=Mode.SIMULATION, recruitment_mailbox=MAILBOX,
            database_url=f"sqlite:///{(tmp / 'test.db').as_posix()}",
            local_storage_dir=tmp / "storage", sim_inbox_dir=tmp / "inbox", sim_outbox_dir=tmp / "outbox",
            sim_calendar_file=tmp / "calendar.json",
            # Phase 1 tests keep their Phase 1 boundary; Phase 2 tests pass scheduling_enabled=True.
            scheduling_enabled=False,
            # Legacy suites exercise the single-step booking path; Phase 1 slot tests enable recruiter confirmation.
            scheduling_recruiter_confirmation=False,
            # Existing suites exercise the manual "hold -> recruiter Confirm Interview" path; the Review Update
            # auto-confirm default is covered by tests/test_review_part1_*.py.
            scheduling_auto_confirm=False,
            # Existing suites assert the three legacy evaluation e-mails; the consolidated single e-mail (default)
            # is covered by tests/test_review_part2.py.
            consolidated_evaluation_email=False,
            interview_question_source="common_bank",
            live_timer_requires_both_participants=False,
            email_thread_unify_subject=False,
            # Legacy scheduling suites use 45-minute rounds / availability windows; the 120-minute product default
            # (config + config/jobs.json) is covered by tests/test_interview_duration_120.py.
            interview_duration_minutes=45, jobs_config_file=_legacy_jobs_file(tmp),
            approver_allowlist=[APPROVER, OTHER_APPROVER], operator_alert_email="ops@vtab-test.example",
            approval_secret="test-secret-" + "x" * 40, require_sender_auth=False, log_file=None,
            auto_reply_limit_per_day=50,
        )
        for k, v in overrides.items():
            setattr(settings, k, v)
        assert not settings.validate_for_mode()
        setup_logging("WARNING", log_file=None)
        self.settings = settings
        self.ctx = build_context(settings, llm=llm or NullLLM())
        self.orch = Orchestrator(self.ctx)
        self.orch.startup()

    # --------------------------------------------------------------- actions
    def send(self, *, sender=CANDIDATE, subject="Application – Data Analyst",
             body="Hello, please find my resume attached for the Data Analyst role.", attachments=None,
             in_reply_to="", references="", sender_name="Priya Raman", auth_pass=True, raw_override=None):
        raw, mid = simtools.build_eml(sender=sender, sender_name=sender_name, to=MAILBOX, subject=subject, body=body,
                                      attachments=attachments, in_reply_to=in_reply_to, references=references,
                                      auth_pass=auth_pass)
        simtools.drop_into_inbox(self.settings.sim_inbox_dir, raw_override or raw, subject)
        return mid

    def apply(self, resume_text=simtools.DEMO_RESUME, **kw):
        kw.setdefault("attachments", [("Resume.pdf", simtools.make_pdf(resume_text))])
        return self.send(**kw)

    def run(self):
        self.orch.run_until_idle()

    def reply_to_last(self, template_key: str, to: str = CANDIDATE, **kw):
        """Candidate replies in the thread of the last email of `template_key` sent to them."""
        o = self.outbox(template_key, to=to)[-1]
        return self.send(sender=to, subject="Re: " + o.subject, in_reply_to=o.rfc822_message_id,
                         references=o.references, **kw)

    def approve(self, app_id, decision, *, approver=APPROVER, question="", note=""):
        simtools.make_approver_reply(self.settings.sim_outbox_dir, self.settings.sim_inbox_dir, approver, decision,
                                     app_id, question=question, note=note)

    # --------------------------------------------------------------- queries
    def apps(self):
        with self.ctx.db.session() as s:
            return s.scalars(select(Application).order_by(Application.created_at)).all()

    def app(self, app_id=None):
        apps = self.apps()
        return next(a for a in apps if a.id == app_id) if app_id else apps[-1]

    def outbox(self, template_key=None, to=None, status=None):
        with self.ctx.db.session() as s:
            q = select(EmailOutbox).order_by(EmailOutbox.created_at)
            rows = s.scalars(q).all()
        return [r for r in rows if (template_key is None or r.template_key == template_key)
                and (to is None or r.to_addr == to) and (status is None or r.status == status)]

    def events(self, app_id=None, event_type=None):
        with self.ctx.db.session() as s:
            rows = s.scalars(select(WorkflowEvent).order_by(WorkflowEvent.id)).all()
        return [e for e in rows if (app_id is None or e.application_id == app_id)
                and (event_type is None or e.event_type == event_type)]

    def approvals(self, app_id):
        with self.ctx.db.session() as s:
            return s.scalars(select(ApprovalRequest).where(ApprovalRequest.application_id == app_id)
                             .order_by(ApprovalRequest.created_at)).all()

    def release_retries(self):
        """Fast-forward backoff timers."""
        from sqlalchemy import update
        from app.db.models import AgentTask
        with self.ctx.db.session() as s:
            s.execute(update(EmailOutbox).where(EmailOutbox.status == "PENDING").values(next_attempt_at=utcnow()))
            s.execute(update(AgentTask).where(AgentTask.status == "PENDING").values(next_run_at=utcnow()))


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.ctx.db.dispose()


@pytest.fixture
def make_harness(tmp_path):
    created = []

    def _make(**kw):
        sub = tmp_path / f"h{len(created)}"
        sub.mkdir()
        hh = Harness(sub, **kw)
        created.append(hh)
        return hh
    yield _make
    for hh in created:
        hh.ctx.db.dispose()
