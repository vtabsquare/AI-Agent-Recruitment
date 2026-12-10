"""Phase 2: Brevo adapter (spec 24.24), config validation, migration, state machine and parser unit tests."""
from __future__ import annotations

import json
from datetime import date

import httpx
import pytest

from app.config import Mode, Settings
from app.domain.schemas import OutgoingEmail
from app.domain.states import SCHED_TRANSITIONS, SchedState, sched_allowed
from app.integrations.brevo import BrevoMailSender, RoutedMailProvider
from app.integrations.mail_base import MailAuthError, MailPermanentError, MailTransientError
from app.scheduling.parsing import (
    CandidateKind, OfferOption, classify_candidate_reply, parse_admin_reply, sign_sched_token, verify_sched_token,
)
from app.scheduling.timeutil import TimeParseError, local_to_utc, resolve_tz


# ----------------------------------------------------------------------------------------- Brevo
def _brevo(handler, **kw) -> BrevoMailSender:
    st = Settings(mode=Mode.TEST, recruitment_mailbox="careers@vtab.example", brevo_api_key="xkeysib-test",
                  brevo_sender_email="noreply@vtab.example", **kw)
    return BrevoMailSender(st, client=httpx.Client(transport=httpx.MockTransport(handler)))


MSG = OutgoingEmail(to_addr="cand@example.org", subject="Interview options", body_text="Hello",
                    rfc822_message_id="<m1@vtab.example>", in_reply_to="<orig@example.org>",
                    references="<a@x> <orig@example.org>", outbox_id="OUT-1")


def test_brevo_request_auth_reply_to_and_threading_headers():
    seen = {}

    def handler(req: httpx.Request):
        seen["headers"] = dict(req.headers)
        seen["body"] = json.loads(req.content)
        seen["url"] = str(req.url)
        return httpx.Response(201, json={"messageId": "<brevo-123@smtp-relay.mailin.fr>"})
    res = _brevo(handler).send(MSG)
    assert seen["url"] == "https://api.brevo.com/v3/smtp/email"
    assert seen["headers"]["api-key"] == "xkeysib-test"
    b = seen["body"]
    assert b["replyTo"] == {"email": "careers@vtab.example"}  # replies return to the monitored inbox
    assert b["sender"]["email"] == "noreply@vtab.example" and b["to"] == [{"email": "cand@example.org"}]
    assert b["headers"]["In-Reply-To"] == "<orig@example.org>" and "<orig@example.org>" in b["headers"]["References"]
    assert b["headers"]["X-VTAB-Outbox-Id"] == "OUT-1"
    import uuid
    assert uuid.UUID(b["headers"]["idempotencyKey"]).version == 4
    assert res.provider_message_id == "<brevo-123@smtp-relay.mailin.fr>"


@pytest.mark.parametrize("status,exc", [(429, MailTransientError), (500, MailTransientError),
                                        (503, MailTransientError), (401, MailAuthError), (403, MailAuthError),
                                        (400, MailPermanentError)])
def test_brevo_error_mapping(status, exc):
    with pytest.raises(exc):
        _brevo(lambda r: httpx.Response(status, json={"message": "x"})).send(MSG)


def test_brevo_network_timeout_is_transient():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)
    with pytest.raises(MailTransientError):
        _brevo(handler).send(MSG)


def test_brevo_through_outbox_retry_kill_switch_and_test_allowlist(make_harness):
    """Dispatcher + Brevo: test-mode allowlist blocks, kill switch holds, 429 retried without duplicates."""
    calls = []

    def handler(req):
        calls.append(json.loads(req.content)["to"][0]["email"])
        return httpx.Response(429 if len(calls) == 1 else 201, json={"messageId": f"<b{len(calls)}@brevo>"})
    h = make_harness(test_recipient_allowlist=["priya.raman.demo@example.org"])
    sim = h.ctx.mail
    h.ctx.mail = RoutedMailProvider(sim, BrevoMailSender(h.settings.model_copy(update={"brevo_api_key": "k"}),
                                                        client=httpx.Client(transport=httpx.MockTransport(handler))))
    from app.services.settings_store import OUTBOUND_PAUSED, set_setting
    with h.ctx.db.session() as s:
        set_setting(s, OUTBOUND_PAUSED, True)
    h.settings.mode = Mode.TEST
    h.apply()
    h.run()
    assert calls == []  # kill switch: Brevo never called
    with h.ctx.db.session() as s:
        set_setting(s, OUTBOUND_PAUSED, False)
    h.run()
    for _ in range(3):
        h.release_retries()
        h.run()
    sent = h.outbox(status="SENT")
    assert sent and all(o.provider_message_id.startswith("<b") for o in sent)
    assert len(calls) == len(sent) + 1  # exactly one retry for the 429, no duplicate deliveries
    blocked = [o for o in h.outbox() if o.to_addr not in ("priya.raman.demo@example.org",)]
    assert all(o.status in ("BLOCKED", "CANCELLED") for o in blocked)


def test_simulation_never_uses_brevo():
    st = Settings(mode=Mode.SIMULATION, brevo_api_key="k", email_provider="brevo")
    assert st.outbound_provider == "simulation"
    assert Settings(mode=Mode.TEST, brevo_api_key="k").outbound_provider == "brevo"
    assert Settings(mode=Mode.TEST).outbound_provider == "gmail"


# ----------------------------------------------------------------------------------------- config
def test_config_requires_calendar_token_in_test_mode(tmp_path):
    cred = tmp_path / "c.json"
    cred.write_text("{}")
    base = dict(mode=Mode.TEST, recruitment_mailbox="c@x.org", approver_allowlist=["a@x.org"],
                test_recipient_allowlist=["a@x.org"], approval_secret="s" * 40, gmail_credentials_file=cred,
                calendar_token_file=tmp_path / "missing.json")
    assert any("Calendar token" in e for e in Settings(**base).validate_for_mode())
    assert not Settings(**base, scheduling_enabled=False).validate_for_mode()
    assert any("BREVO_API_KEY" in e for e in Settings(**base, scheduling_enabled=False,
                                                       email_provider="brevo").validate_for_mode())
    assert any("timezone" in e for e in Settings(**{**base, "scheduling_timezone": "Mars/Base"}).validate_for_mode())


# ----------------------------------------------------------------------------------------- states
def test_scheduling_state_machine_shape():
    assert set(SCHED_TRANSITIONS) == set(SchedState)
    # admin approval is mandatory: no path from a waiting state straight to slots-sent
    assert not sched_allowed(SchedState.AWAITING_ADMIN_AVAILABILITY, SchedState.CANDIDATE_SLOTS_SENT)
    assert not sched_allowed(SchedState.ADMIN_AVAILABILITY_RECEIVED, SchedState.CANDIDATE_SLOTS_SENT)
    assert sched_allowed(SchedState.ADMIN_SLOTS_APPROVED, SchedState.CANDIDATE_SLOTS_SENT)
    # acceptance, booking and invitation are separate facts
    assert not sched_allowed(SchedState.AWAITING_CANDIDATE_RESPONSE, SchedState.INTERVIEW_SCHEDULED)
    assert not sched_allowed(SchedState.CANDIDATE_ACCEPTED, SchedState.INTERVIEW_SCHEDULED)
    # closed/withdrawn requests cannot be reopened by stale replies
    for t in (SchedState.SCHEDULING_CLOSED, SchedState.CANDIDATE_WITHDRAWN, SchedState.CANDIDATE_REJECTED):
        assert SCHED_TRANSITIONS[t] == set()


# ----------------------------------------------------------------------------------------- parsing
def test_sched_token_sign_verify_tamper():
    from datetime import datetime, timedelta
    tok = sign_sched_token("s" * 40, "AAR-20261202-ABCDEF12", datetime.now() + timedelta(days=1))
    assert verify_sched_token("s" * 40, tok) == "AAR-20261202-ABCDEF12"
    assert verify_sched_token("t" * 40, tok) is None
    assert verify_sched_token("s" * 40, tok.replace("ABCDEF12", "ABCDEF13")) is None


def test_admin_reply_ignores_quoted_slots_and_parses_formats():
    r = parse_admin_reply("SLOT: 2026-12-10 11:00-11:45 IST\nSLOT: 11 Dec 2026 3pm Asia/Kolkata\n\n"
                          "On x wrote:\n> SLOT: 2026-12-12 10:00 IST", 45)
    assert len(r.slots) == 2 and all(s.error is None for s in r.slots)
    assert (r.slots[1].end_utc - r.slots[1].start_utc).seconds == 45 * 60
    assert parse_admin_reply("SLOT: 2026-12-10 11:00 IST\nDECLINE", 45).errors  # mutually exclusive


def test_dst_handling():
    ny = resolve_tz("America/New_York")
    with pytest.raises(TimeParseError, match="does not exist"):
        local_to_utc(__import__("datetime").datetime(2027, 3, 14, 2, 30), ny)
    with pytest.raises(TimeParseError, match="ambiguous"):
        local_to_utc(__import__("datetime").datetime(2027, 11, 7, 1, 30), ny)


@pytest.mark.parametrize("text,kind,opt", [
    ("2", CandidateKind.ACCEPT_SLOT, 2),
    ("Option 1 works for me", CandidateKind.ACCEPT_SLOT, 1),
    ("Thursday works, but Wednesday doesn't.", CandidateKind.RESCHEDULE_REQUEST, None),
    ("Wednesday 3pm is perfect", CandidateKind.ACCEPT_SLOT, 2),
    ("Could we do Wednesday at 5pm?", CandidateKind.RESCHEDULE_REQUEST, None),
    ("I want to withdraw my application", CandidateKind.WITHDRAW_APPLICATION, None),
    ("DECLINE", CandidateKind.REJECT_ALL_SLOTS, None),
    ("What should I prepare?", CandidateKind.ASK_QUESTION, None),
    ("ok", CandidateKind.AMBIGUOUS_RESPONSE, None),
])
def test_candidate_reply_classification(text, kind, opt):
    opts = [OfferOption(1, "S1", date(2026, 12, 9), "wed", "11:00"), OfferOption(2, "S2", date(2026, 12, 9), "wed", "15:00")]
    d = classify_candidate_reply(text, opts)
    assert d.kind == kind and d.option == opt


# ----------------------------------------------------------------------------------------- migration
def test_migration_0003_preserves_phase1_data(tmp_path):
    from sqlalchemy import text
    from app.db import models
    from app.db.session import Database, run_migrations
    url = f"sqlite:///{(tmp_path / 'old.db').as_posix()}"
    db = Database(url)
    # Build a Phase-1-only database: old CHECK constraint, no Phase 2 tables, no new outbox column.
    old_states = ",".join(f"'{s.value}'" for s in models.AppState if s.value not in
                          ("SCHEDULING_IN_PROGRESS", "INTERVIEW_SCHEDULED", "SCHEDULING_ON_HOLD"))
    phase1 = [t for t in models.Base.metadata.sorted_tables if t.name not in (
        "interview_rounds", "scheduling_requests", "scheduling_attempts", "admin_availability_requests",
        "admin_availability_slots", "candidate_slot_offers", "interviews", "interview_attendees", "calendar_events",
        "meeting_links", "scheduling_reminders", "scheduling_events")]
    models.Base.metadata.create_all(db.engine, tables=phase1)
    with db.engine.begin() as c:
        c.execute(text("DROP TABLE applications"))
        ddl = str(__import__("sqlalchemy").schema.CreateTable(models.Application.__table__).compile(db.engine))
        c.execute(text(ddl.replace("'SCHEDULING_IN_PROGRESS',", "").replace("'INTERVIEW_SCHEDULED',", "")
                       .replace(",'SCHEDULING_ON_HOLD'", "")))
        c.execute(text("INSERT INTO applications (id, state, version, source, source_message_id, reply_to_addr, job_hint,"
                       " profile_snapshot, created_at, updated_at) VALUES ('APP-X', 'SHORTLISTED_AWAITING_SCHEDULING', 1,"
                       " 'GMAIL', 'm', 'c@x.org', '', '{}', '2026-01-01', '2026-01-01')"))
        c.execute(text("INSERT INTO schema_migrations VALUES ('0001','x','2026-01-01'),('0002','x','2026-01-01')"))
        c.execute(text("ALTER TABLE email_outbox DROP COLUMN scheduling_request_id"))
    assert old_states  # sanity
    assert run_migrations(db) == ["0003", "0004", "0005", "0006", "0007", "0008", "0009", "0010", "0011", "0012", "0013",
                                 "0014"]
    with db.session() as s:
        a = s.get(models.Application, "APP-X")
        assert a.state == "SHORTLISTED_AWAITING_SCHEDULING"
        a.state = "INTERVIEW_SCHEDULED"


def test_sched_admin_availability_allows_recruitment_mailbox_while_others_blocked(tmp_path):
    from app.agents.communication import enqueue_email
    from tests.conftest import Harness

    h = Harness(
        tmp_path,
        recruitment_mailbox="vitabsquare@gmail.com",
        approver_allowlist=["vitabsquare@gmail.com"],
        scheduling_admin_allowlist=["vitabsquare@gmail.com"],
        scheduling_enabled=True,
    )
    vars_avail = {
        "heading": "Interview availability needed",
        "application_ref": "APP-1",
        "candidate_name": "Arun Kumar",
        "job_title": "Data Analyst",
        "round_name": "Interview",
        "round_order": "1",
        "interview_type": "VIDEO",
        "duration": "45",
        "buffer": "15",
        "interviewers": "vitabsquare@gmail.com",
        "window": "next 10 days",
        "company_tz": "Asia/Kolkata",
        "candidate_tz": "Asia/Kolkata",
        "working_hours": "09:00-19:00",
        "working_days": "mon-fri",
        "min_notice": "12h",
        "preference_block": "",
        "request_ref": "SRQ-1",
        "attempt": "1",
        "expires_at": "2026-12-10 12:00 UTC",
        "token": "tok123",
    }
    with h.ctx.db.session() as s:
        # Allowed: sched_admin_availability to recruitment mailbox when it is in scheduling_admins
        out1 = enqueue_email(
            s, h.ctx, template_key="sched_admin_availability", to_addr="vitabsquare@gmail.com",
            variables=vars_avail, idempotency_key="schedavail:SRQ-1", category="SCHEDULING_ADMIN",
        )
        assert out1 is not None
        # Idempotent: duplicate key returns existing row without creating a second one
        out1_dup = enqueue_email(
            s, h.ctx, template_key="sched_admin_availability", to_addr="vitabsquare@gmail.com",
            variables=vars_avail, idempotency_key="schedavail:SRQ-1", category="SCHEDULING_ADMIN",
        )
        assert out1_dup is not None and out1_dup.id == out1.id

        # Allowed: sched_interviewer_confirmation to recruitment mailbox when it is in scheduling_admins
        out_conf = enqueue_email(
            s, h.ctx, template_key="sched_interviewer_confirmation", to_addr="vitabsquare@gmail.com",
            variables={
                "confirm_word": "confirmed", "candidate_name": "Arun Kumar", "application_ref": "APP-1",
                "job_title": "Data Analyst", "round_name": "Interview", "interview_type": "VIDEO",
                "duration": "45", "when": "Thu, 10 Dec 2026, 11:00-11:45 IST", "when_short": "10 Dec 11:00 IST",
                "meet_url": "https://meet.google.com/abc-defg-hij", "interviewers": "vitabsquare@gmail.com",
                "interview_ref": "INT-1", "confirm_title": "Confirmed", "timezone": "Asia/Kolkata",
                "candidate_email": "arun@example.org", "profile_block": "Candidate name: Arun Kumar",
                "resume_note": "Attached: Resume.pdf (original resume)",
            },
            idempotency_key="confirm:INT-1:vitabsquare@gmail.com", category="INTERVIEWER",
        )
        assert out_conf is not None

        # Still blocked: other email types to recruitment mailbox
        out_rem = enqueue_email(
            s, h.ctx, template_key="sched_admin_reminder", to_addr="vitabsquare@gmail.com",
            variables={"request_ref": "SRQ-1", "candidate_name": "Arun", "job_title": "Data Analyst",
                       "round_name": "Interview", "attempt_no": "1", "hours": "24", "token_line": "SCHED-TOKEN: t"},
            idempotency_key="schedrem:SRQ-1", category="SCHEDULING_ADMIN",
        )
        assert out_rem is None
        out_ack = enqueue_email(
            s, h.ctx, template_key="acknowledgement", to_addr="vitabsquare@gmail.com",
            variables={"candidate_name": "Arun", "job_title": "Data Analyst", "application_ref": "APP-1"},
            idempotency_key="ack:APP-1", category="CANDIDATE_INFO",
        )
        assert out_ack is None
    h.ctx.db.engine.dispose()


def test_gmail_send_retries_without_stale_thread_id_on_404(tmp_path):
    from app.domain.schemas import OutgoingEmail
    from app.integrations.gmail_client import GmailProvider
    from app.integrations.mail_base import MailTransientError

    st = Settings.from_env("simulation")
    gm = GmailProvider(st)
    calls = []

    class _FakeSend:
        def __init__(self, body):
            self.body = dict(body)

    class _FakeMsgs:
        def send(self, userId, body):
            return _FakeSend(body)

    class _FakeUsers:
        def messages(self):
            return _FakeMsgs()

    class _FakeSvc:
        def users(self):
            return _FakeUsers()

    def fake_call(req):
        calls.append(dict(req.body))
        if "threadId" in req.body:
            raise MailTransientError('Gmail API error 404: Requested entity was not found.')
        return {"id": "msg-ok", "threadId": "thr-new"}

    gm._svc = lambda: _FakeSvc()
    gm._call = fake_call
    res = gm.send(OutgoingEmail(
        to_addr="cand@example.org", subject="Test", body_text="Hello",
        rfc822_message_id="<1@test>", thread_id="stale-thread-id", outbox_id="OUT-1",
    ))
    assert res.provider_message_id == "msg-ok" and res.thread_id == "thr-new"
    assert len(calls) == 2 and "threadId" in calls[0] and "threadId" not in calls[1]
