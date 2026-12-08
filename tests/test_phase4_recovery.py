"""Phase 4 - Recovery Agent (spec 11.3, tests 38-58)."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError

from app.agents import recovery
from app.db.models import (
    AdminAlert, AgentTask, EmailOutbox, OnboardingRequest, RecoveryAttempt, RecoveryIncident, utcnow,
)
from app.services.settings_store import OUTBOUND_PAUSED, set_setting, set_state
from tests.phase4_helpers import (
    ADMIN, HARNESS_KW, OPS, FakeGemini, approved_and_invited, client, complete_interview, incidents, run_of,
)


@pytest.fixture
def h(make_harness):
    return make_harness(**HARNESS_KW)


def _inc(h, inc_id) -> RecoveryIncident:
    with h.ctx.db.session() as s:
        return s.get(RecoveryIncident, inc_id)


def _attempts(h, inc_id):
    with h.ctx.db.session() as s:
        return s.scalars(select(RecoveryAttempt).where(RecoveryAttempt.incident_id == inc_id)
                         .order_by(RecoveryAttempt.attempt_number)).all()


def _alerts(h, inc_id=None):
    with h.ctx.db.session() as s:
        rows = s.scalars(select(AdminAlert).order_by(AdminAlert.created_at)).all()
    return [a for a in rows if inc_id is None or a.incident_id == inc_id]


def _alert_mails(h):
    return h.outbox("p4_incident_alert", to=OPS)


def _capture(h, **kw):
    with h.ctx.db.session() as s:
        inc = recovery.capture_incident(s, h.ctx, **kw)
        return inc.id


def _due(h, inc_id):
    with h.ctx.db.session() as s:
        s.get(RecoveryIncident, inc_id).verify_after = utcnow() - timedelta(seconds=1)


def _dead_task(h, err: str, task_type: str = "GENERATE_EVALUATION_PDF", payload=None) -> tuple[int, str]:
    with h.ctx.db.session() as s:
        t = AgentTask(task_type=task_type, payload=payload or {"evaluation_run_id": "EVR-UNKNOWN"}, status="DEAD",
                      attempts=6, max_attempts=6, idempotency_key=f"test:{err[:20]}:{utcnow().timestamp()}",
                      last_error=err)
        s.add(t)
        s.flush()
        recovery.on_task_dead(s, h.ctx, t, err)
        tid = t.id
    inc = [i for i in incidents(h, "TASK_DEAD_LETTERED") if i.task_id == tid][0]
    return tid, inc.id


# 38 -----------------------------------------------------------------------------------------------------------------
def test_38_fastapi_unhandled_exception_and_restart(h):
    app = __import__("app.web", fromlist=["create_app"]).create_app(h.ctx, h.orch, enable_background_sync=False)

    @app.get("/boom-test")
    def boom():
        raise RuntimeError("unexpected None in handler")

    r = TestClient(app, raise_server_exceptions=False).get("/boom-test")
    assert r.status_code == 500
    inc = incidents(h, "UNHANDLED_WEB_EXCEPTION")
    assert inc and inc[0].service == "web" and inc[0].failure_class == "CODE_DEFECT"
    assert "RuntimeError: unexpected None in handler" in inc[0].context["trace"]
    h.run()
    assert _alert_mails(h) and _inc(h, inc[0].id).status == "ADMIN_NOTIFIED"
    # a process restart is recorded and allowed (no loop)
    assert recovery.record_process_start(h.ctx, "web") is True


# 39 -----------------------------------------------------------------------------------------------------------------
def test_39_worker_heartbeat_loss_then_verified_recovery(h):
    with h.ctx.db.session() as s:
        set_state(s, "heartbeat:worker:w-crashed", {"ts": (utcnow() - timedelta(minutes=20)).isoformat(), "pid": 1})
    recovery.recovery_maintenance(h.ctx)
    inc = incidents(h, "WORKER_HEARTBEAT_LOST")[0]
    assert inc.failure_class == "PROCESS" and inc.status == "RECOVERY_VERIFICATION_PENDING"
    assert [a.action for a in _attempts(h, inc.id)] == ["AWAIT_SUPERVISOR_RESTART"]
    with h.ctx.db.session() as s:  # the supervisor restarted the worker: fresh heartbeat
        set_state(s, "heartbeat:worker:w-crashed", {"ts": utcnow().isoformat(), "pid": 2})
    _due(h, inc.id)
    recovery.recovery_maintenance(h.ctx)
    assert _inc(h, inc.id).status == "RESOLVED" and _attempts(h, inc.id)[-1].verification == "PASSED"
    assert not _alert_mails(h)  # recovered and verified: no alert noise


# 40 / 41 / 56 -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("err", ["TimeoutError: The read operation timed out",
                                 "ClientError: 429 RESOURCE_EXHAUSTED rate limit exceeded"])
def test_40_41_56_transient_failure_safe_retry_and_verification(h, err):
    tid, inc_id = _dead_task(h, err)
    inc = _inc(h, inc_id)
    assert inc.failure_class == "TRANSIENT" and inc.severity == "SEV-3"
    assert inc.status == "RECOVERY_VERIFICATION_PENDING"
    att = _attempts(h, inc_id)
    assert [a.action for a in att] == ["REQUEUE_IDEMPOTENT_TASK"] and att[0].verification == "PENDING"
    with h.ctx.db.session() as s:
        t = s.get(AgentTask, tid)
        assert t.status == "PENDING" and t.max_attempts == t.attempts + 2  # bounded
    h.run()
    _due(h, inc_id)
    recovery.recovery_maintenance(h.ctx)
    assert _inc(h, inc_id).status == "RESOLVED" and _attempts(h, inc_id)[-1].verification == "PASSED"
    assert h.events(None, "RECOVERY_VERIFIED") and not _alert_mails(h)


# 42 -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("refresh_ok", [True, False])
def test_42_oauth_refresh(h, refresh_ok):
    h.ctx.flags["oauth_refresher"] = lambda ctx: refresh_ok
    h.ctx.mail_auth_ok = False
    inc_id = _capture(h, incident_type="OAUTH_TOKEN_EXPIRED", service="gmail",
                      summary="Gmail token refresh failed", error="RefreshError: invalid_grant")
    assert _inc(h, inc_id).failure_class == "AUTH"
    att = _attempts(h, inc_id)
    if refresh_ok:
        assert att[0].action == "OAUTH_REFRESHED" and h.ctx.mail_auth_ok
        _due(h, inc_id)
        recovery.recovery_maintenance(h.ctx)
        assert _inc(h, inc_id).status == "RESOLVED"
    else:
        assert att[0].action == "OAUTH_REFRESH_FAILED" and att[0].result == "FAILED"
        h.run()
        mail = _alert_mails(h)
        assert mail and mail[0].status == "SENT" and "--auth" in mail[0].body_text
        # the alert went out first; the incident only resolves once the mailbox is verifiably healthy again
        i = _inc(h, inc_id)
        assert i.status in ("ADMIN_NOTIFIED", "RESOLVED")
        assert i.status == "ADMIN_NOTIFIED" or "verified healthy after escalation" in i.resolution_note


# 43 -----------------------------------------------------------------------------------------------------------------
def test_43_database_outage_detected_and_recorded_after_reconnect(h, monkeypatch):
    from app import orchestrator as orch_mod
    calls = {"n": 0}

    def fake_cycle(force_poll=False):
        calls["n"] += 1
        if calls["n"] <= 2:
            raise OperationalError("SELECT 1", {}, Exception("could not connect: password=hunter2 host=db"))
        h.orch._stop = True
        return {"ingested": 0, "tasks": 0, "sent": 0}

    monkeypatch.setattr(h.orch, "cycle", fake_cycle)
    monkeypatch.setattr(orch_mod.time, "sleep", lambda s: None)
    monkeypatch.setattr(orch_mod, "start_cross_process_tailer", lambda *a, **k: None)
    h.orch.run_forever()
    inc = incidents(h, "DATABASE_UNAVAILABLE")
    assert len(inc) == 1 and inc[0].context["failures"] == 2
    assert "hunter2" not in inc[0].summary + str(inc[0].context)
    h.run()
    assert _alert_mails(h) or inc[0].severity == "SEV-3"


# 44 -----------------------------------------------------------------------------------------------------------------
def test_44_storage_outage_escalated_then_verified_healthy(h):
    inc_id = _capture(h, incident_type="STORAGE_UNAVAILABLE", service="storage",
                      summary="Private storage writes failing", error="OSError: storage unavailable")
    h.run()  # alert delivered, then the storage health probe passes
    assert len(_alert_mails(h)) == 1 and _alert_mails(h)[0].status == "SENT"
    assert _alerts(h, inc_id)[0].status == "SENT"
    recovery.recovery_maintenance(h.ctx)
    i = _inc(h, inc_id)
    assert i.status == "RESOLVED" and "verified healthy" in i.resolution_note
    # the probe object is removed again; no other stored object is ever deleted by the Recovery Agent
    assert not (h.settings.local_storage_dir / "healthcheck" / f"recovery_{inc_id}.txt").exists()


# 45 -----------------------------------------------------------------------------------------------------------------
def test_45_gemini_outage_dead_letter_is_safely_requeued(h):
    app, sid = complete_interview(h)
    h.settings.evaluation_task_max_attempts = 1
    with h.ctx.db.session() as s:
        s.execute(update(AgentTask).where(AgentTask.task_type == "EVALUATE_INTERVIEW").values(max_attempts=1))
    h.ctx.llm = FakeGemini("unavailable")
    h.run()
    inc = incidents(h, "TASK_DEAD_LETTERED")[0]
    assert inc.failure_class == "TRANSIENT" and inc.status == "RECOVERY_VERIFICATION_PENDING"
    assert h.app(app.id).state != "PROCESSING_FAILED"  # Phase 4 never moves the application state
    h.ctx.llm = FakeGemini("valid")
    h.release_retries()
    h.run()
    h.run()
    assert run_of(h, sid).status == "ADMIN_REVIEW_PENDING"
    _due(h, inc.id)
    recovery.recovery_maintenance(h.ctx)
    assert _inc(h, inc.id).status == "RESOLVED"


# 46 -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("already_delivered", [False, True])
def test_46_email_provider_outage_retries_same_row_without_duplicates(h, already_delivered):
    from app.agents.communication import enqueue_email
    with h.ctx.db.session() as s:
        row = enqueue_email(s, h.ctx, template_key="p4_admin_notice", to_addr=ADMIN, category="EVALUATION",
                            variables={"title": "t", "body": "b"}, idempotency_key="outage-test")
        oid = row.id
    h.ctx.mail.fail_next_sends = 1  # provider outage during the only allowed attempt
    with h.ctx.db.session() as s:
        s.get(EmailOutbox, oid).max_attempts = 1
    if already_delivered:  # provider reports the message actually left before the failure was recorded
        h.ctx.mail.was_sent = lambda mid: True
    h.run()
    inc = incidents(h, "EMAIL_DELIVERY_FAILED")[0]
    assert inc.outbox_id == oid and inc.failure_class == "TRANSIENT"
    acts = [a.action for a in _attempts(h, inc.id)]
    assert acts == (["VERIFIED_ALREADY_DELIVERED"] if already_delivered else ["RETRY_SAME_OUTBOX_ROW"])
    rows = h.outbox("p4_admin_notice")
    assert len(rows) == 1 and rows[0].id == oid and rows[0].status == "SENT"
    sent_files = list(h.settings.sim_outbox_dir.glob(f"*_{oid}.eml"))
    assert len(sent_files) == (0 if already_delivered else 1)


# 47 (PDF generation error) is covered end-to-end by test_phase4_evaluation.py::test_13.

# 48 -----------------------------------------------------------------------------------------------------------------
def test_48_repeated_failure_dead_letter_escalated_not_retried(h):
    with h.ctx.db.session() as s:
        s.add(AgentTask(task_type="EVALUATE_INTERVIEW", payload={}, max_attempts=2, idempotency_key="broken-eval"))
    h.run()
    h.release_retries()
    h.run()
    inc = incidents(h, "TASK_DEAD_LETTERED")[0]
    assert inc.failure_class == "CODE_DEFECT" and not _attempts(h, inc.id)  # a bug is never blindly retried
    h.run()
    assert _alert_mails(h) and not h.outbox("operator_alert")  # one escalation path, no duplicate alert
    with h.ctx.db.session() as s:
        for i in range(3):
            s.add(AgentTask(task_type="SCREEN_APPLICATION", payload={}, status="DEAD", idempotency_key=f"d{i}"))
    recovery.recovery_maintenance(h.ctx)
    assert incidents(h, "DEAD_LETTER_GROWTH")


# 49 -----------------------------------------------------------------------------------------------------------------
def test_49_duplicate_event_delivery_aggregates_one_incident(h):
    kw = dict(incident_type="SANDBOX_UNAVAILABLE", service="coding_sandbox", summary="sandbox down",
              error="ConnectionRefusedError: connection refused", fingerprint="sandbox:dup")
    a, b, c = _capture(h, **kw), _capture(h, **kw), _capture(h, **kw)
    assert a == b == c and _inc(h, a).occurrence_count == 3
    h.run()
    assert len(_alert_mails(h)) == 1 and len(_alerts(h, a)) == 1


# 50 -----------------------------------------------------------------------------------------------------------------
def test_50_migration_failure_is_escalated_and_startup_refused(h, monkeypatch):
    from app import orchestrator as orch_mod
    from app.orchestrator import Orchestrator

    def bad_migrate(db):
        raise RuntimeError("migration 0011 failed: column already exists")

    monkeypatch.setattr(orch_mod, "run_migrations", bad_migrate)
    with pytest.raises(RuntimeError):
        Orchestrator(h.ctx).startup()
    inc = incidents(h, "MIGRATION_FAILED")
    assert inc and inc[0].severity == "SEV-1" and inc[0].failure_class == "CONFIG"
    assert not _attempts(h, inc[0].id)  # never auto-repaired
    assert _alert_mails(h) and _alert_mails(h)[0].status == "SENT"


# 51 -----------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("itype,service", [("SANDBOX_UNAVAILABLE", "coding_sandbox"), ("JITSI_UNAVAILABLE", "jitsi")])
def test_51_sandbox_or_jitsi_outage_escalated(h, itype, service):
    inc_id = _capture(h, incident_type=itype, service=service, summary=f"{service} unreachable",
                      error="ConnectError: [Errno 111] Connection refused")
    i = _inc(h, inc_id)
    assert i.failure_class == "TRANSIENT" and i.status == "ESCALATION_PENDING"  # no safe automatic action exists
    h.run()
    assert _inc(h, inc_id).status == "ADMIN_NOTIFIED"


# 52 -----------------------------------------------------------------------------------------------------------------
def test_52_restart_loop_opens_circuit_breaker(h):
    results = [recovery.record_process_start(h.ctx, "worker") for _ in range(6)]
    assert results[:4] == [True] * 4 and results[4:] == [False, False]
    inc = incidents(h, "RESTART_LOOP")
    assert len(inc) == 1 and inc[0].occurrence_count == 2 and "--reset-restart-circuit" in inc[0].summary


# 53 -----------------------------------------------------------------------------------------------------------------
def test_53_data_corruption_detected_quarantined_not_deleted(h):
    app, sid, onb = approved_and_invited(h)
    with h.ctx.db.session() as s:
        s.get(OnboardingRequest, onb.id).state = "REMINDER_SENT"  # inconsistent: no reminder was ever sent
    recovery.recovery_maintenance(h.ctx)
    inc = incidents(h, "DATA_INCONSISTENCY")[0]
    assert inc.severity == "SEV-1" and inc.failure_class == "DATA_INTEGRITY" and inc.quarantined
    assert not _attempts(h, inc.id)
    with h.ctx.db.session() as s:
        o = s.get(OnboardingRequest, onb.id)
        assert o is not None and o.state == "REMINDER_SENT" and o.reminder_count == 0  # untouched
    h.run()
    assert "quarantined" in _alert_mails(h)[0].body_text


# 54 -----------------------------------------------------------------------------------------------------------------
def test_54_unknown_bug_escalated_without_executing_commands(h, monkeypatch):
    import os
    import subprocess

    def forbidden(*a, **k):
        raise AssertionError("Recovery Agent must never execute shell commands")

    for mod, name in ((subprocess, "run"), (subprocess, "Popen"), (subprocess, "call"), (os, "system")):
        monkeypatch.setattr(mod, name, forbidden)
    exc = RuntimeError("worker state machine crashed; suggested fix: `rm -rf var/storage && pip install x`")
    inc_id = recovery.capture_exception(h.ctx, incident_type="UNHANDLED_EXCEPTION", service="worker", exc=exc)
    i = _inc(h, inc_id)
    assert i.failure_class == "CODE_DEFECT" and not _attempts(h, inc_id)
    h.run()
    body = _alert_mails(h)[0].body_text
    assert "will not patch code autonomously" in body


# 55 -----------------------------------------------------------------------------------------------------------------
def test_55_alert_delivery_failure_is_never_reported_as_notified(h):
    h.ctx.mail.fail_next_sends = 100
    inc_id = _capture(h, incident_type="SANDBOX_UNAVAILABLE", service="coding_sandbox", summary="down",
                      error="ConnectionRefusedError")
    with h.ctx.db.session() as s:
        s.execute(update(EmailOutbox).where(EmailOutbox.category == "INCIDENT").values(max_attempts=1))
    h.run()
    assert _alert_mails(h)[0].status == "DEAD"
    assert _inc(h, inc_id).status == "ESCALATION_PENDING" and _alerts(h, inc_id)[0].status == "FAILED"
    fallback = incidents(h, "ALERT_DELIVERY_FAILED")
    assert fallback and fallback[0].context.get("alertable") is False
    # provider recovers: after the short cooldown the alert is retried and delivery is confirmed
    h.ctx.mail.fail_next_sends = 0
    with h.ctx.db.session() as s:
        s.execute(update(AdminAlert).values(created_at=utcnow() - timedelta(minutes=20)))
    recovery.recovery_maintenance(h.ctx)
    h.run()
    assert _inc(h, inc_id).status == "ADMIN_NOTIFIED"
    assert [a.status for a in _alerts(h, inc_id)] == ["FAILED", "SENT"]


def test_55b_outbound_kill_switch_falls_back_to_log(h):
    with h.ctx.db.session() as s:
        set_setting(s, OUTBOUND_PAUSED, True, "test")
    inc_id = _capture(h, incident_type="SANDBOX_UNAVAILABLE", service="coding_sandbox", summary="down",
                      error="ConnectionRefusedError")
    assert _alerts(h, inc_id)[0].status == "FALLBACK_LOGGED" and _inc(h, inc_id).status == "ESCALATION_PENDING"
    assert not _alert_mails(h)


# 57 -----------------------------------------------------------------------------------------------------------------
def test_57_recovery_fails_verification_then_escalates(h):
    h.settings.recovery_max_attempts = 1
    tid, inc_id = _dead_task(h, "ReadTimeout: timed out")
    with h.ctx.db.session() as s:  # the re-queued task failed again
        s.get(AgentTask, tid).status = "DEAD"
    _due(h, inc_id)
    recovery.recovery_maintenance(h.ctx)
    assert _attempts(h, inc_id)[0].verification == "FAILED"
    h.run()
    mail = _alert_mails(h)
    assert len(mail) == 1 and "recovery failed verification" in mail[0].body_text
    assert "REQUEUE_IDEMPOTENT_TASK=SUCCEEDED/FAILED" in mail[0].body_text
    assert _inc(h, inc_id).status == "ADMIN_NOTIFIED"


# 58 -----------------------------------------------------------------------------------------------------------------
def test_58_sensitive_data_redacted_from_alert_email(h):
    secrets = ["AIzaSyA1234567890abcdefghijklmnopqrstu", "ya29.a0AfH6SMBxSECRET", "hunter2",
               "supersecretdbpw", "INT-abcdefghijklmnopqrstuvwxyz012345", "kavya.iyer@example.org"]
    inc_id = _capture(h, incident_type="UNHANDLED_EXCEPTION", service="worker", summary=(
        "ValueError while sending: api_key=AIzaSyA1234567890abcdefghijklmnopqrstu Authorization: Bearer "
        "ya29.a0AfH6SMBxSECRET password=hunter2 db=postgresql://u:supersecretdbpw@db.internal/prod "
        "candidate kavya.iyer@example.org link /interview?token=INT-abcdefghijklmnopqrstuvwxyz012345"),
        context={"resume_text": "Full resume of the candidate", "transcript": "answer text", "path": "/x"})
    i = _inc(h, inc_id)
    stored = i.summary + str(i.context)
    h.run()
    body = _alert_mails(h)[0].body_text + _alert_mails(h)[0].subject
    for sec in secrets:
        assert sec not in stored and sec not in body, sec
    assert "Full resume" not in stored and "k***@example.org" in body


def test_kill_switch_pauses_automatic_recovery(h):
    with h.ctx.db.session() as s:
        recovery.set_recovery_paused(s, True)
    tid, inc_id = _dead_task(h, "TimeoutError: timed out")
    assert not _attempts(h, inc_id)
    with h.ctx.db.session() as s:
        assert s.get(AgentTask, tid).status == "DEAD"  # nothing re-queued while paused
    h.run()
    assert "Processing paused     : yes" in _alert_mails(h)[0].body_text or "paused" in _alert_mails(h)[0].body_text


def test_incident_acknowledgement_link_and_listing(h):
    inc_id = _capture(h, incident_type="SANDBOX_UNAVAILABLE", service="coding_sandbox", summary="down",
                      error="ConnectionRefusedError")
    h.run()
    tok = re.search(r"/phase4/incident\?token=([^\s\"&<]+)", _alert_mails(h)[0].body_text).group(1)
    c = client(h)
    assert c.get(f"/phase4/incident?token={tok}").status_code == 200
    assert _inc(h, inc_id).status == "ADMIN_NOTIFIED"
    r = c.post("/phase4/incident", data={"token": tok, "action": "ack"})
    assert r.status_code == 200 and _inc(h, inc_id).status == "ACKNOWLEDGED"
    assert _inc(h, inc_id).acknowledged_by == OPS
    listing = c.get("/recovery/incidents?status=all&fmt=json").json()
    assert any(x["id"] == inc_id for x in listing["incidents"]) and listing["recovery_paused"] is False
    r = c.post("/phase4/incident", data={"token": tok, "action": "resolve", "note": "sandbox restarted"})
    assert _inc(h, inc_id).status == "RESOLVED"


def test_security_event_threshold_raises_sev1(h):
    with h.ctx.db.session() as s:
        for _ in range(h.settings.recovery_security_threshold):
            recovery.note_security_event(s, h.ctx, "INVALID_DECISION_TOKEN", "bad token")
    inc = incidents(h, "SECURITY_EVENT_THRESHOLD")
    assert inc and inc[0].severity == "SEV-1" and inc[0].processing_paused
    h.run()
    assert _alert_mails(h)
