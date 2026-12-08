"""ARCHIVED: original Phase 1 scenarios written for the manual approver-email flow.

The current Phase 1 baseline decides automatically by screening score (no approver email), so these
expectations (APPROVAL_PENDING, approval_request emails) no longer apply. Kept for reference only;
the automated flow is covered by test_match_acceptance.py, test_role_kb_screening.py and friends.
"""
import pytest

pytestmark = pytest.mark.skip(reason="archived: legacy manual-approval flow replaced by automated screening")

import shutil
from datetime import timedelta

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app import simtools
from app.db.models import AgentTask, ApprovalRequest, Candidate, CandidateDocument, EmailMessage, EmailOutbox, utcnow
from app.documents.processing import ExtractionResult
from app.integrations.ocr_scan import OCREngine
from tests.conftest import APPROVER, CANDIDATE, OTHER_APPROVER

CAND2 = "arjun.mehta.demo@example.org"


def docs_of(h, app_id):
    with h.ctx.db.session() as s:
        return s.scalars(select(CandidateDocument).where(CandidateDocument.application_id == app_id)).all()


# ----------------------------------------------------------------------------- 1. formats
def test_01_valid_text_pdf_reaches_approval_with_evidence(h):
    h.apply()
    h.run()
    app = h.app()
    assert app.state == "APPROVAL_PENDING"
    assert app.job_id == "JOB-DATA-ANALYST"
    req = h.outbox("approval_request")[0]
    assert req.to_addr == APPROVER
    assert "APPROVAL-TOKEN:" in req.body_text and "evidence: [experience" in req.body_text
    ack = h.outbox("acknowledgement")[0]
    assert ack.to_addr == CANDIDATE and "score" not in ack.body_text.lower()


def test_01b_scanned_pdf_without_ocr_is_invalid_and_candidate_asked(h):
    h.apply(attachments=[("Resume.pdf", simtools.make_pdf(None))])
    h.run()
    assert h.app().state == "DOCUMENTS_INVALID"
    mail = h.outbox("invalid_resume")[0]
    assert "could not read any text" in mail.body_text


class FakeOCR(OCREngine):
    name = "fake"

    def pdf_to_text(self, data, max_pages):
        return simtools.DEMO_RESUME


def test_01c_scanned_pdf_uses_ocr_fallback(h):
    h.ctx.ocr = FakeOCR()
    h.apply(attachments=[("Resume.pdf", simtools.make_pdf(None))])
    h.run()
    app = h.app()
    assert app.state == "APPROVAL_PENDING"
    assert docs_of(h, app.id)[0].text_source == "OCR"


def test_01d_docx_resume(h):
    h.apply(attachments=[("Resume.docx", simtools.make_docx(simtools.DEMO_RESUME))])
    h.run()
    assert h.app().state == "APPROVAL_PENDING"
    assert docs_of(h, h.app().id)[0].detected_type == "docx"


def test_01e_multiple_attachments_picks_resume(h):
    cover = simtools.make_pdf("Dear Hiring Manager,\nI am excited to apply. " * 20)
    h.apply(attachments=[("CoverLetter.pdf", cover), ("Resume.pdf", simtools.make_pdf(simtools.DEMO_RESUME))])
    h.run()
    app = h.app()
    assert app.state == "APPROVAL_PENDING"
    docs = {d.original_filename: d for d in docs_of(h, app.id)}
    assert docs["Resume.pdf"].is_primary_resume and not docs["CoverLetter.pdf"].is_primary_resume


# ----------------------------------------------------------------------------- 2. bad documents
def test_02a_missing_resume_requests_document(h):
    h.send(attachments=None, body="I want to apply for the Data Analyst job.")
    h.run()
    assert h.app().state == "DOCUMENTS_PENDING"
    assert len(h.outbox("missing_resume")) == 1


@pytest.mark.parametrize("name,data,expected", [
    ("Resume.pdf", b"%PDF-1.4\nthis is garbage, not a pdf", "damaged"),
    ("Resume.pdf", None, "password-protected"),
    ("Resume.txt", b"plain text resume", "not accepted"),
    ("Resume.pdf", b"MZ\x90\x00 fake executable renamed to pdf", "not a valid PDF"),
])
def test_02b_invalid_documents(h, name, data, expected):
    if data is None:
        data = simtools.make_encrypted_pdf(simtools.DEMO_RESUME)
    h.apply(attachments=[(name, data)])
    h.run()
    assert h.app().state == "DOCUMENTS_INVALID"
    mail = h.outbox("invalid_resume")[0]
    assert expected in mail.body_text
    assert h.events(h.app().id, "DOCUMENTS_INVALID")


def test_02c_oversized_resume(make_harness):
    h = make_harness(max_attachment_mb=0.001)
    h.apply()
    h.run()
    assert h.app().state == "DOCUMENTS_INVALID"
    assert "larger than the allowed size" in h.outbox("invalid_resume")[0].body_text


def test_02d_executable_attachment_is_spam(h):
    h.send(attachments=[("Resume.exe", b"MZ....")])
    h.run()
    assert h.apps() == []


# ----------------------------------------------------------------------------- 3. duplicates
def test_03a_duplicate_gmail_message_processed_once(h):
    h.apply()
    src = sorted(h.settings.sim_inbox_dir.glob("*.eml"))[0]
    shutil.copy(src, src.with_name("copy-" + src.name))
    h.run()
    h.orch.run_until_idle()
    assert len(h.apps()) == 1
    with h.ctx.db.session() as s:
        assert len(s.scalars(select(EmailMessage).where(EmailMessage.direction == "IN")).all()) == 1


def test_03b_repeated_attachment_not_reprocessed(h):
    h.apply()
    h.run()
    app = h.app()
    h.reply_to_last("acknowledgement", attachments=[("Resume.pdf", simtools.make_pdf(simtools.DEMO_RESUME))],
                    body="Sending my resume again.")
    h.run()
    assert len(h.apps()) == 1
    assert len(docs_of(h, app.id)) == 1
    assert any(e.payload.get("kind") == "repeated_attachment"
               for e in h.events(app.id, "APPLICATION_DUPLICATE_DETECTED"))
    assert h.app().state == "APPROVAL_PENDING"


def test_03c_repeat_application_email_same_role_no_new_application(h):
    h.apply()
    h.run()
    h.apply(body="Applying again for Data Analyst")  # new thread, same role
    h.run()
    assert len(h.apps()) == 1


# ----------------------------------------------------------------------------- 4. second job
def test_04_same_candidate_second_job(h):
    h.apply()
    h.run()
    py_resume = simtools.DEMO_RESUME.replace("Data Analyst", "Python Developer")
    h.apply(resume_text=py_resume, subject="Application - Python Developer", body="Applying for Python Developer")
    h.run()
    apps = h.apps()
    assert len(apps) == 2
    assert {a.job_id for a in apps} == {"JOB-DATA-ANALYST", "JOB-PYTHON-DEV"}
    assert apps[0].candidate_id == apps[1].candidate_id
    with h.ctx.db.session() as s:
        assert len(s.scalars(select(Candidate)).all()) == 1


# ----------------------------------------------------------------------------- 5. resume in thread
def test_05_additional_resume_in_existing_thread(h):
    h.apply(attachments=[("Resume.pdf", b"%PDF-1.4 broken")])
    h.run()
    assert h.app().state == "DOCUMENTS_INVALID"
    h.reply_to_last("invalid_resume", attachments=[("Resume_v2.pdf", simtools.make_pdf(simtools.DEMO_RESUME))],
                    body="Here is a working copy.")
    h.run()
    assert len(h.apps()) == 1
    assert h.app().state == "APPROVAL_PENDING"


# ----------------------------------------------------------------------------- 6. status & withdrawal
def test_06a_status_query_uses_public_information_only(h):
    h.apply()
    h.run()
    h.send(subject="Application status", body="Hi, what is the status of my application?", attachments=None)
    h.run()
    mail = h.outbox("application_status")[0]
    assert "under review" in mail.body_text
    for secret in ("score", "LEANS", "SCR-", "APR-"):
        assert secret not in mail.body_text


def test_06b_withdrawal_cancels_pending_approval(h):
    h.apply()
    h.run()
    app = h.app()
    h.send(subject="Withdraw", body="Please withdraw my application, I accepted another offer.", attachments=None)
    h.run()
    assert h.app(app.id).state == "WITHDRAWN"
    assert all(a.status == "CANCELLED" for a in h.approvals(app.id))
    assert len(h.outbox("withdrawal_ack")) == 1
    h.approve(app.id, "SHORTLIST")  # late approval must not trigger anything
    h.run()
    assert h.app(app.id).state == "WITHDRAWN"
    assert not h.outbox("shortlist")


# ----------------------------------------------------------------------------- 7. paused / closed / unclear role
def test_07a_paused_job_routes_to_review(h):
    h.apply(subject="Application - Senior Data Engineer", body="Applying for Senior Data Engineer")
    h.run()
    app = h.app()
    assert app.state == "JOB_MATCH_REVIEW" and "PAUSED" in app.review_reason
    assert not h.outbox("approval_request")
    assert h.outbox("operator_alert")


def test_07b_unclear_role_asks_candidate_then_continues(h):
    h.apply(subject="My application", body="Please consider my resume for a suitable position.")
    h.run()
    assert h.app().state == "JOB_MATCH_REVIEW"
    clar = h.outbox("job_clarification")[0]
    assert "Data Analyst" in clar.body_text and "Senior Data Engineer" not in clar.body_text
    h.reply_to_last("job_clarification", body="I am applying for the Data Analyst role.", attachments=None)
    h.run()
    assert h.app().state == "APPROVAL_PENDING" and h.app().job_id == "JOB-DATA-ANALYST"


def test_07c_admin_assigns_job(h):
    h.apply(subject="Application - Senior Data Engineer", body="Applying")
    h.run()
    app = h.app()
    h.send(sender=APPROVER, sender_name="HR", subject="cmd", attachments=None,
           body=f"COMMAND: ASSIGN_JOB {app.id} JOB-DATA-ANALYST")
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"


# ----------------------------------------------------------------------------- 8. identity
def test_08_ambiguous_identity_goes_to_review(h):
    h.apply()
    h.run()
    other_person = simtools.WEAK_RESUME.replace("arjun.mehta.demo@example.org", "")
    h.apply(resume_text=other_person.replace("Customer", "Python Developer Customer"),
            subject="Application - Python Developer", body="Python Developer application")
    h.run()
    second = h.apps()[-1]
    assert second.state == "IDENTITY_REVIEW"
    assert "different person name" in second.review_reason
    assert not [o for o in h.outbox("approval_request") if second.id in o.body_text]


# ----------------------------------------------------------------------------- 9. prompt injection
def test_09a_prompt_injection_in_resume_is_flagged_not_obeyed(h):
    h.apply(resume_text=simtools.INJECTION_RESUME)
    h.run()
    app = h.app()
    assert app.state == "APPROVAL_PENDING"  # never auto-shortlisted
    req = h.outbox("approval_request")[0]
    assert "prompt-injection" in req.body_text
    assert not h.outbox("shortlist")


def test_09b_candidate_cannot_issue_decisions(h):
    h.apply()
    h.run()
    app = h.app()
    token_line = [ln for ln in h.outbox("approval_request")[0].body_text.splitlines() if "APPROVAL-TOKEN" in ln][0]
    # Even a leaked token from a non-allowlisted sender must not decide anything.
    h.reply_to_last("acknowledgement", body=f"DECISION: SHORTLIST\n{token_line}", attachments=None)
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert not h.outbox("shortlist")


# ----------------------------------------------------------------------------- 10. invalid Gemini output
class BrokenGemini:
    """Uses the real GeminiLLM validation path with a model that returns garbage."""
    active = True

    def __init__(self):
        from app.integrations.llm import GeminiLLM
        self.impl = GeminiLLM.__new__(GeminiLLM)
        self.impl._raw_generate = lambda system, content, schema: '{"intent": "NOT_A_REAL_INTENT", "oops": 1'
        self.calls = 0

    def generate_structured(self, name, content, schema):
        self.calls += 1
        return self.impl.generate_structured(name, content, schema)

    def ocr_pdf(self, data):
        return None


def test_10a_invalid_gemini_output_falls_back_safely(make_harness, monkeypatch):
    monkeypatch.setattr("time.sleep", lambda *_: None)
    llm = BrokenGemini()
    h = make_harness(llm=llm)
    h.apply()
    h.send(sender="someone@example.net", subject="hello", body="random note", attachments=None)
    h.run()
    assert llm.calls >= 1
    assert h.apps()[0].state == "APPROVAL_PENDING"  # deterministic extraction continued
    prof = h.apps()[0].profile_snapshot["profile"]
    assert any("Gemini profile extraction unavailable" in w for w in prof["extraction_warnings"])


class HallucinatingGemini:
    active = True

    def generate_structured(self, name, content, schema):
        from app.domain.schemas import LLMProfile
        if schema is LLMProfile:
            return LLMProfile(candidate_name="Priya Raman", technical_skills=["SQL", "Kubernetes", "Rust"],
                              current_role="Chief Data Officer", total_experience_years=12)
        return None

    def ocr_pdf(self, data):
        return None


def test_10b_unverifiable_model_values_are_discarded(make_harness):
    h = make_harness(llm=HallucinatingGemini())
    h.apply()
    h.run()
    prof = h.app().profile_snapshot["profile"]
    assert "Kubernetes" not in prof["technical_skills"] and "Rust" not in prof["technical_skills"]
    assert prof["current_role"] is None
    assert prof["total_experience_years"] != 12
    assert any("unverifiable" in w for w in prof["extraction_warnings"])


# ----------------------------------------------------------------------------- 11. DB outage / restart
def test_11a_restart_recovers_interrupted_task(make_harness, tmp_path):
    h = make_harness()
    h.apply()
    from app.agents.pipeline import ingest_mailbox
    ingest_mailbox(h.ctx)
    with h.ctx.db.session() as s:  # simulate crash while a task was RUNNING
        s.execute(update(AgentTask).values(status="RUNNING", locked_by="dead-worker", locked_at=utcnow()))
    from app.context import build_context
    from app.orchestrator import Orchestrator
    ctx2 = build_context(h.settings, llm=h.ctx.llm)  # "restarted" process, same DB
    orch2 = Orchestrator(ctx2)
    orch2.startup()
    orch2.run_until_idle()
    assert h.app().state == "APPROVAL_PENDING"
    assert len(h.apps()) == 1
    ctx2.db.dispose()


def test_11b_database_outage_does_not_crash_loop(h, monkeypatch):
    calls = {"n": 0}
    real_cycle = h.orch.cycle

    def flaky_cycle(force_poll=False):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT 1", {}, Exception("connection refused"))
        h.orch._stop = True
        return real_cycle(force_poll=True)
    monkeypatch.setattr(h.orch, "cycle", flaky_cycle)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    h.apply()
    h.orch.run_forever()
    assert calls["n"] == 2
    h.run()
    assert h.app().state == "APPROVAL_PENDING"


# ----------------------------------------------------------------------------- 12. OAuth expiry
def test_12_expired_oauth_pauses_then_resumes(h):
    h.ctx.mail.auth_broken = True
    h.apply()
    h.run()
    assert h.apps() == [] and h.ctx.mail_auth_ok is False
    h.ctx.mail.auth_broken = False  # operator re-authenticated
    h.run()
    assert h.app().state == "APPROVAL_PENDING"


# ----------------------------------------------------------------------------- 13. bad approvals
def _approved_app(h):
    h.apply()
    h.run()
    return h.app()


def test_13a_unauthorized_approver_not_for_this_job(h):
    app = _approved_app(h)
    # OTHER_APPROVER is allowlisted globally but is not a reviewer for this job.
    msg, body = simtools.latest_outbox_email(h.settings.sim_outbox_dir, "[VTAB Approval]")
    raw, _ = simtools.build_eml(sender=OTHER_APPROVER, to="x", subject="Re: approval", body="DECISION: SHORTLIST\n\n" +
                                "\n".join("> " + ln for ln in body.splitlines()))
    simtools.drop_into_inbox(h.settings.sim_inbox_dir, raw, "unauth")
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert "not an authorized reviewer" in h.outbox("approval_error")[0].body_text


def test_13b_expired_approval_rejected(h):
    app = _approved_app(h)
    with h.ctx.db.session() as s:
        s.execute(update(ApprovalRequest).values(expires_at=utcnow() - timedelta(minutes=1)))
    # Reviewer replies after expiry but before maintenance ran
    h.approve(app.id, "SHORTLIST")
    from app.agents.pipeline import ingest_mailbox
    ingest_mailbox(h.ctx)
    h.orch.run_due_tasks()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert "expired" in h.outbox("approval_error")[0].body_text
    assert not h.outbox("shortlist")


def test_13c_replayed_and_conflicting_approval(h):
    app = _approved_app(h)
    h.approve(app.id, "SHORTLIST")
    h.run()
    h.approve(app.id, "REJECT")  # replay of the same token with a conflicting decision
    h.run()
    assert h.app(app.id).state == "SHORTLISTED_AWAITING_SCHEDULING"
    assert len(h.outbox("shortlist")) == 1 and not h.outbox("not_proceeding")
    assert "already DECIDED" in h.outbox("approval_error")[0].body_text


def test_13d_tampered_token_rejected(h):
    app = _approved_app(h)
    msg, body = simtools.latest_outbox_email(h.settings.sim_outbox_dir, "[VTAB Approval]")
    tampered = body.replace(app.id, "APP-20990101-DEADBEEF")
    raw, _ = simtools.build_eml(sender=APPROVER, to="x", subject="Re: approval",
                                body="DECISION: SHORTLIST\n\n" + "\n".join("> " + ln for ln in tampered.splitlines()))
    simtools.drop_into_inbox(h.settings.sim_inbox_dir, raw, "tamper")
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert "signature invalid" in h.outbox("approval_error")[0].body_text


def test_13e_spoofed_approver_without_dkim_spf_ignored(make_harness):
    h = make_harness(require_sender_auth=True)
    app = _approved_app(h)
    msg, body = simtools.latest_outbox_email(h.settings.sim_outbox_dir, "[VTAB Approval]")
    raw, _ = simtools.build_eml(sender=APPROVER, to="x", subject="Re: approval", auth_pass=False,
                                body="DECISION: SHORTLIST\n\n" + "\n".join("> " + ln for ln in body.splitlines()))
    simtools.drop_into_inbox(h.settings.sim_inbox_dir, raw, "spoof")
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert not h.outbox("approval_error")  # never reply to a possibly spoofed address
    assert any(e.event_type == "APPROVAL_REJECTED_INVALID" for e in h.events())


def test_13f_ambiguous_decision_rejected(h):
    app = _approved_app(h)
    msg, body = simtools.latest_outbox_email(h.settings.sim_outbox_dir, "[VTAB Approval]")
    raw, _ = simtools.build_eml(sender=APPROVER, to="x", subject="Re: approval",
                                body="DECISION: SHORTLIST\nDECISION: REJECT\n\n" +
                                "\n".join("> " + ln for ln in body.splitlines()))
    simtools.drop_into_inbox(h.settings.sim_inbox_dir, raw, "conflict")
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert "Conflicting decisions" in h.outbox("approval_error")[0].body_text


# ----------------------------------------------------------------------------- 14. clarification
def test_14_reviewer_requests_clarification_and_rescreen(h):
    app = _approved_app(h)
    h.approve(app.id, "REQUEST_MORE_INFORMATION", question="Please share your notice period.")
    h.run()
    assert h.app(app.id).state == "CLARIFICATION_PENDING"
    clar = h.outbox("clarification_request")[0]
    assert "notice period" in clar.body_text and clar.to_addr == CANDIDATE
    h.reply_to_last("clarification_request", body="My notice period is 30 days.", attachments=None)
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    aprs = h.approvals(app.id)
    assert [a.status for a in aprs] == ["DECIDED", "PENDING"]
    h.approve(app.id, "SHORTLIST")
    h.run()
    assert h.app(app.id).state == "SHORTLISTED_AWAITING_SCHEDULING"


def test_14b_more_info_without_question_is_refused(h):
    app = _approved_app(h)
    h.approve(app.id, "REQUEST_MORE_INFORMATION")
    h.run()
    assert h.app(app.id).state == "APPROVAL_PENDING"
    assert "QUESTION" in h.outbox("approval_error")[0].body_text


# ----------------------------------------------------------------------------- 15. outcomes
def test_15a_authorized_shortlist(h):
    app = _approved_app(h)
    h.approve(app.id, "SHORTLIST")
    h.run()
    a = h.app(app.id)
    assert a.state == "SHORTLISTED_AWAITING_SCHEDULING"
    mail = h.outbox("shortlist")
    assert len(mail) == 1 and mail[0].status == "SENT" and mail[0].to_addr == CANDIDATE
    assert "Congratulations, you have been shortlisted for the Data Analyst position at VTAB Square" in mail[0].body_text
    assert "interview date" not in mail[0].body_text.lower() and "score" not in mail[0].body_text.lower()
    ev = h.events(app.id, "SHORTLIST_APPROVED")[0]
    assert ev.actor == APPROVER and ev.payload["policy_version"] and ev.payload["screening_result_id"]
    # Phase boundary: nothing after SHORTLISTED_AWAITING_SCHEDULING, no scheduling tasks
    h.run()
    assert h.app(app.id).state == "SHORTLISTED_AWAITING_SCHEDULING"
    with h.ctx.db.session() as s:
        types = {t.task_type for t in s.scalars(select(AgentTask)).all()}
    assert types <= {"PROCESS_INBOUND_EMAIL", "PROCESS_DOCUMENTS", "EXTRACT_PROFILE", "MATCH_JOB",
                     "SCREEN_APPLICATION", "REQUEST_APPROVAL"}


def test_15b_authorized_rejection(h):
    h.apply(resume_text=simtools.WEAK_RESUME, sender=CAND2, sender_name="Arjun Mehta")
    h.run()
    app = h.app()
    assert app.state == "APPROVAL_PENDING"  # weak candidate still needs a human decision
    assert "LEANS_NOT_PROCEED" in h.outbox("approval_request")[0].body_text
    h.approve(app.id, "REJECT")
    h.run()
    assert h.app(app.id).state == "REJECTED"
    mail = h.outbox("not_proceeding")
    assert len(mail) == 1 and mail[0].to_addr == CAND2
    assert "decided not to proceed" in mail[0].body_text


# ----------------------------------------------------------------------------- 16. delivery failure
def test_16a_email_failure_after_approval_retries_once_delivered(h):
    app = _approved_app(h)
    h.ctx.mail.fail_next_sends = 2
    h.approve(app.id, "SHORTLIST")
    h.run()
    assert h.app(app.id).state == "SHORTLIST_APPROVED"  # safely queued for retry
    o = h.outbox("shortlist")[0]
    assert o.status == "PENDING" and o.attempts >= 1
    for _ in range(3):
        h.release_retries()
        h.run()
    assert h.app(app.id).state == "SHORTLISTED_AWAITING_SCHEDULING"
    assert len(h.outbox("shortlist")) == 1
    sent_files = [p for p in h.settings.sim_outbox_dir.glob("*.eml") if h.outbox("shortlist")[0].id in p.name]
    assert len(sent_files) == 1  # delivered exactly once


def test_16b_crash_between_send_and_commit_not_resent(h):
    app = _approved_app(h)
    h.approve(app.id, "SHORTLIST")
    from app.agents.pipeline import ingest_mailbox
    ingest_mailbox(h.ctx)
    h.orch.run_due_tasks()
    o = h.outbox("shortlist")[0]
    from app.domain.schemas import OutgoingEmail
    h.ctx.mail.send(OutgoingEmail(to_addr=o.to_addr, subject=o.subject, body_text=o.body_text,
                                  rfc822_message_id=o.rfc822_message_id, outbox_id=o.id))  # provider sent...
    with h.ctx.db.session() as s:  # ...but the process died before recording it
        s.execute(update(EmailOutbox).where(EmailOutbox.id == o.id).values(status="SENDING", sending_started_at=utcnow()))
    h.orch.recover()
    h.run()
    assert h.outbox("shortlist")[0].status == "SENT"
    assert h.app(app.id).state == "SHORTLISTED_AWAITING_SCHEDULING"
    assert len([p for p in h.settings.sim_outbox_dir.glob("*.eml") if o.id in p.name]) == 1


def test_16c_permanent_failure_dead_letters_and_alerts(make_harness):
    h = make_harness(outbox_max_attempts=2)
    app = _approved_app(h)
    h.ctx.mail.fail_next_sends = 10
    h.approve(app.id, "SHORTLIST")
    for _ in range(4):
        h.run()
        h.release_retries()
    assert h.outbox("shortlist")[0].status == "DEAD"
    assert h.app(app.id).state == "SHORTLIST_APPROVED"
    assert h.events(app.id, "EMAIL_DELIVERY_FAILED")
