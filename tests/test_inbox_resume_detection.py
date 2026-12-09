"""Tests for automatic Gmail Inbox resume detection (no labels required) across all 10 cases."""
from __future__ import annotations

import base64
import json
from email.parser import BytesParser
from email import policy

import pytest
from sqlalchemy import select

from app import simtools
from app.config import PROJECT_ROOT, Mode, Settings
from app.context import build_context
from app.db.models import Application, Candidate, ScreeningResult
from app.documents.processing import OLE_MAGIC
from app.integrations.gmail_client import GmailProvider
from app.integrations.llm import LLMClient
from app.logging_setup import setup_logging
from app.orchestrator import Orchestrator


class _TrackingLLM(LLMClient):
    active = True

    def __init__(self):
        self.prompts: list[str] = []

    def generate_structured(self, prompt_name, untrusted_content, schema):
        self.prompts.append(prompt_name)
        return None


class _MockReq:
    def __init__(self, result):
        self._result = result

    def execute(self, num_retries=0):
        return self._result


class _FakeGmailInboxService:
    """Simulates Gmail Inbox API: metadata vs raw fetch tracking."""

    def __init__(self, raw_by_id: dict[str, bytes]):
        self.raw_by_id = raw_by_id
        self.raw_fetches: list[str] = []
        self.metadata_fetches: list[str] = []

    def users(self):
        return self

    def getProfile(self, userId="me"):
        return _MockReq({"emailAddress": "careers@vtab-test.example", "historyId": "100"})

    def messages(self):
        return self

    def history(self):
        return self

    def list(self, userId="me", q=None, startHistoryId=None, **kw):
        if startHistoryId is not None:
            return _MockReq({"history": [], "historyId": "101"})
        return _MockReq({"messages": [{"id": mid} for mid in self.raw_by_id]})

    def get(self, userId="me", id="", format="raw", metadataHeaders=None):
        raw = self.raw_by_id[id]
        if format == "metadata":
            self.metadata_fetches.append(id)
            msg = BytesParser(policy=policy.default).parsebytes(raw)
            hdrs = [{"name": k, "value": str(v)} for k, v in msg.items()]
            parts = []
            for p in msg.walk():
                if not p.is_multipart() and p.get_filename():
                    parts.append({"filename": p.get_filename()})
            return _MockReq({"id": id, "payload": {"headers": hdrs, "parts": parts}})
        self.raw_fetches.append(id)
        return _MockReq({"id": id, "threadId": f"thr-{id}", "labelIds": ["INBOX"],
                          "raw": base64.urlsafe_b64encode(raw).decode()})

    def send(self, userId="me", body=None):
        return _MockReq({"id": "sent-1", "threadId": (body or {}).get("threadId", "t1")})


def _make_fake_doc(text: str) -> bytes:
    """Build a minimal OLE .doc payload with UTF-16-LE text runs for testing."""
    return OLE_MAGIC + b"WordDocument".decode("latin1").encode("utf-16-le") + b"\x00" * 32 + text.encode("utf-16-le")


def test_no_gmail_label_required_in_config(tmp_path):
    cred = tmp_path / "creds.json"
    cred.write_text("{}", encoding="utf-8")
    st = Settings(
        mode=Mode.TEST,
        recruitment_mailbox="careers@vtab-test.example",
        approver_allowlist=["hr@example.com"],
        test_recipient_allowlist=["hr@example.com"],
        approval_secret="x" * 40,
        gmail_credentials_file=cred,
        gmail_required_label="",
        scheduling_enabled=False,  # calendar token requirement is covered by Phase 2 config tests
    )
    assert st.validate_for_mode() == []


def test_automatic_inbox_resume_detection_all_10_cases(tmp_path, capsys):
    setup_logging("INFO", "pretty", log_file=None, mask_pii=True)
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})

    # 1. Genuine PDF resume (NO label)
    m1, _ = simtools.build_eml(
        sender="cand1.pdf@example.org", sender_name="Cand PDF", to="careers@vtab-test.example",
        subject="Application - Data Analyst", body="Applying for Data Analyst.",
        attachments=[("Cand1_Resume.pdf", simtools.make_pdf(simtools.DEMO_RESUME.replace("priya.raman.demo@example.org", "cand1.pdf@example.org")))],
    )
    # 2. Genuine DOCX resume (NO label)
    m2, _ = simtools.build_eml(
        sender="cand2.docx@example.org", sender_name="Cand DOCX", to="careers@vtab-test.example",
        subject="Data Analyst profile", body="Sharing my CV for Data Analyst.",
        attachments=[("Cand2_CV.docx", simtools.make_docx(simtools.DEMO_RESUME.replace("priya.raman.demo@example.org", "cand2.docx@example.org")))],
    )
    # 3. Genuine DOC resume (NO label)
    m3, _ = simtools.build_eml(
        sender="cand3.doc@example.org", sender_name="Cand DOC", to="careers@vtab-test.example",
        subject="Application for Data Analyst", body="Please find my DOC resume.",
        attachments=[("Cand3_Resume.doc", _make_fake_doc(simtools.DEMO_RESUME.replace("priya.raman.demo@example.org", "cand3.doc@example.org")))],
    )
    # 4. LinkedIn notification
    m4, _ = simtools.build_eml(
        sender="messages-noreply@linkedin.com", sender_name="LinkedIn", to="careers@vtab-test.example",
        subject="Someone viewed your profile", body="LinkedIn notification.",
    )
    # 5. Brevo verification email
    m5, _ = simtools.build_eml(
        sender="no-reply@brevosend.com", sender_name="Brevo", to="careers@vtab-test.example",
        subject="[Brevo] Verification code", body="Code: 999888",
    )
    # 6. Google security alert
    m6, _ = simtools.build_eml(
        sender="no-reply@accounts.google.com", sender_name="Google", to="careers@vtab-test.example",
        subject="Security alert", body="New sign-in detected.",
    )
    # 7. Personal email
    m7, _ = simtools.build_eml(
        sender="friend@example.org", sender_name="Best Friend", to="careers@vtab-test.example",
        subject="Dinner this Friday?", body="Hey, let's meet up.",
    )
    # 8. Unrelated PDF attachment (invoice)
    m8, _ = simtools.build_eml(
        sender="billing@vendor.example", sender_name="Vendor Billing", to="careers@vtab-test.example",
        subject="Monthly Invoice #9981", body="Attached is your invoice.",
        attachments=[("Invoice_9981.pdf", simtools.make_pdf("Invoice #9981\nAmount Due: $120.00\nElectricity charges."))],
    )
    # 9. Application message with NO attachment
    m9, _ = simtools.build_eml(
        sender="cand9.noatt@example.org", sender_name="Cand NoAtt", to="careers@vtab-test.example",
        subject="Application for Data Analyst", body="I would like to apply for Data Analyst.",
    )
    # 10. Unrelated attachment with misleading filename
    m10, _ = simtools.build_eml(
        sender="alerts@bank.example", sender_name="Bank", to="careers@vtab-test.example",
        subject="Monthly Summary", body="Please see attached.",
        attachments=[("Resume_Statement.pdf", simtools.make_pdf("Account Statement Summary\nOpening Balance: 5000\nClosing Balance: 4200"))],
    )

    fake_svc = _FakeGmailInboxService({
        "m1": m1, "m2": m2, "m3": m3, "m4": m4, "m5": m5,
        "m6": m6, "m7": m7, "m8": m8, "m9": m9, "m10": m10,
    })

    settings = Settings(
        mode=Mode.SIMULATION,
        recruitment_mailbox="careers@vtab-test.example",
        database_url=f"sqlite:///{(tmp_path / 'inbox.db').as_posix()}",
        local_storage_dir=tmp_path / "storage",
        approver_allowlist=reviewers,
        approval_secret="x" * 40,
        log_file=None,
        scheduling_enabled=False,  # Phase 1 boundary test (Phase 2 scheduling covered in test_phase2_*)
    )
    gmail = GmailProvider(settings)
    gmail._service = fake_svc
    gmail._profile_email = "careers@vtab-test.example"

    llm = _TrackingLLM()
    ctx = build_context(settings, mail=gmail, llm=llm)
    orch = Orchestrator(ctx)
    orch.startup()
    orch.run_until_idle()

    # Unrelated emails (m4 LinkedIn, m5 Brevo, m6 Google, m7 Personal) were NEVER raw-fetched!
    for mid in ("m4", "m5", "m6", "m7"):
        assert mid not in fake_svc.raw_fetches

    with ctx.db.session() as s:
        apps = {a.reply_to_addr: a for a in s.scalars(select(Application)).all()}
        # Genuine PDF, DOCX, DOC resumes processed & screened
        assert apps["cand1.pdf@example.org"].state == "SHORTLISTED_AWAITING_SCHEDULING"
        assert apps["cand2.docx@example.org"].state == "SHORTLISTED_AWAITING_SCHEDULING"
        assert apps["cand3.doc@example.org"].state in ("SHORTLISTED_AWAITING_SCHEDULING", "SCREENING_REVIEW")
        # Application without attachment waits at DOCUMENTS_PENDING
        assert apps["cand9.noatt@example.org"].state == "DOCUMENTS_PENDING"
        # Unrelated PDF and misleading-filename PDF never created candidates or applications
        assert "billing@vendor.example" not in apps
        assert "alerts@bank.example" not in apps
        assert s.scalar(select(Candidate).where(Candidate.email == "billing@vendor.example")) is None
        assert s.scalar(select(Candidate).where(Candidate.email == "alerts@bank.example")) is None
        assert "intent_v1" not in llm.prompts

    out = capsys.readouterr().out
    assert "Unrelated email skipped (4)" in out
    assert "LinkedIn" not in out
    assert "Brevo" not in out
    assert "Dinner this Friday" not in out


def test_ingest_mailbox_skips_404_deleted_message_and_advances_checkpoint(h, monkeypatch):
    """Deleted Gmail messages (404 Requested entity was not found) must be skipped so mail_checkpoint advances."""
    from app.agents.pipeline import ingest_mailbox
    from app.db.models import IntegrationState
    from app.integrations.mail_base import MailTransientError

    monkeypatch.setattr(h.ctx.mail, "fetch_new", lambda cp: (["deleted-mid-404"], {"history_id": "99999"}))
    monkeypatch.setattr(
        h.ctx.mail,
        "should_fetch",
        lambda mid: (_ for _ in ()).throw(
            MailTransientError('Gmail API error 404: <HttpError 404 returned "Requested entity was not found.">')
        ),
    )

    stored = ingest_mailbox(h.ctx)
    assert stored == 0
    with h.ctx.db.session() as s:
        row = s.get(IntegrationState, "mail_checkpoint")
        assert row is not None and row.value == {"history_id": "99999"}
