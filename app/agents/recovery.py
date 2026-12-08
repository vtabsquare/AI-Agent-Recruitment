"""Phase 4 - Recovery Agent (application-wide).

detect -> classify -> (known safe transient?) bounded safe recovery -> verify -> resolve OR escalate to admin.

Safety boundaries (enforced here, not by prompts):
* Never edits code, runs generated shell commands, drops/recreates tables or deletes candidate data.
* Never changes hiring / evaluation / onboarding decisions and never bypasses approvals or auth.
* Retries only idempotent work, and checks prior outcome first (e.g. asks the mail provider whether a message already
  left before re-queueing the SAME outbox row). Bounded by RECOVERY_MAX_ATTEMPTS.
* Corrupted/inconsistent data is quarantined (flagged) and escalated, never rewritten.
* Alert e-mails carry sanitized summaries only (``p4_common.redact``). An alert is not a resolution.
* ``--pause-recovery`` kill switch stops automatic recovery actions (detection + escalation continue).
"""
from __future__ import annotations

import os
import shutil
import traceback
from datetime import datetime, timedelta
from typing import Callable

from sqlalchemy import func, select, text, update
from sqlalchemy.orm import Session

from app.agents.p4_common import log, p4_event, redact, redact_dict
from app.context import AppContext
from app.db.models import (
    AdminAlert, AgentTask, CodeExecutionRun, EmailOutbox, InterviewReport, InterviewSession, OnboardingReminder,
    OnboardingRequest, RecoveryAttempt, RecoveryIncident, new_id, utcnow,
)
from app.domain.phase4_states import INCIDENT_OPEN, IncidentState as S
from app.logging_setup import emit_activity
from app.services.settings_store import OUTBOUND_PAUSED, get_setting, get_state, set_setting, set_state

RECOVERY_PAUSED = "recovery_actions_paused"
RESTART_CIRCUIT = "recovery_restart_circuit_open"
SEV_RANK = {"SEV-1": 1, "SEV-2": 2, "SEV-3": 3, "SEV-4": 4}
# Task types that are idempotent (durable state + idempotent outbox keys) and therefore safe to re-queue.
SAFE_RETRY_TASKS = {"EVALUATE_INTERVIEW", "GENERATE_EVALUATION_PDF", "SEND_ONBOARDING_INVITATION",
                    "PROCESS_DOCUMENTS", "EXTRACT_PROFILE", "MATCH_JOB", "SCREEN_APPLICATION"}
TRANSIENT_MARKERS = ("timeout", "transient", "timed out", "temporar", "unavailable", "connection reset", "connection refused",
                     "connecterror", "readerror", "429", "rate limit", "ratelimit", "quota", "503", "502", "504",
                     "try again", "geminiunavailable", "evidencenotready", "operationalerror", "network",
                     "service unavailable", "remotedisconnected")
AUTH_MARKERS = ("invalid_grant", "unauthorized", "401", "token has been expired", "token expired", "refresherror",
                "mailautherror", "oauth")
DATA_MARKERS = ("integrityerror", "invalidtransition", "corrupt", "inconsistent", "constraint failed",
                "check constraint", "unique constraint", "foreign key")
CONFIG_MARKERS = ("not configured", "missing configuration", "environment variable", "no such file", "filenotfound",
                  "rubric_missing", "templateerror")
SECURITY_TYPES = {"SECURITY_EVENT_THRESHOLD", "UNAUTHORIZED_ADMIN_RECIPIENT", "SUSPECTED_UNAUTHORIZED_ACCESS"}
NEXT_STEP = {
    "TRANSIENT": "Check the provider/network status page; the agent retried with backoff. If it persists, verify "
                 "connectivity and quotas, then use --retry-task / --retry-email.",
    "AUTH": "Re-authorize the integration (python run.py --auth / --auth-calendar) and verify the token files.",
    "DATA_INTEGRITY": "Inspect the quarantined records referenced above. Do NOT edit data blindly; restore from the "
                      "audit trail / backup after review.",
    "SECURITY": "Review /activity-logs for the source of the failed/unauthorized requests; rotate APPROVAL_SECRET if "
                "a token leak is suspected.",
    "CONFIG": "Fix the configuration in .env / config/*.json and run python run.py --check.",
    "CODE_DEFECT": "Reproduce with the correlation ID in agent.log; fix in code review and redeploy. The agent will "
                   "not patch code autonomously.",
    "RESOURCE": "Free disk space / scale resources, then verify health on the dashboard.",
    "PROCESS": "Check the process supervisor and recent logs for the crash cause before restarting the worker.",
    "UNKNOWN": "Inspect agent.log around the first/last occurrence using the correlation ID.",
}
_WEB_ERRORS: list[datetime] = []


# --------------------------------------------------------------------------- switches
def recovery_paused(s: Session) -> bool:
    return bool(get_setting(s, RECOVERY_PAUSED, False))


def set_recovery_paused(s: Session, paused: bool, actor: str = "cli") -> None:
    set_setting(s, RECOVERY_PAUSED, bool(paused), actor)


# --------------------------------------------------------------------------- classification
def classify_failure(incident_type: str, error: str = "") -> tuple[str, str]:
    """Return (failure_class, severity) from the incident type and the (sanitized) error text."""
    e = (error or "").lower()
    t = incident_type.upper()
    if t in SECURITY_TYPES:
        return "SECURITY", "SEV-1"
    if t in ("DATABASE_UNAVAILABLE", "MIGRATION_FAILED"):
        return ("TRANSIENT" if t == "DATABASE_UNAVAILABLE" else "CONFIG"), "SEV-1"
    if t in ("DATA_INCONSISTENCY",):
        return "DATA_INTEGRITY", "SEV-1"
    if t in ("WORKER_HEARTBEAT_LOST", "RESTART_LOOP", "WORKER_CRASH"):
        return "PROCESS", "SEV-2"
    if t in ("STORAGE_CAPACITY_LOW",):
        return "RESOURCE", "SEV-2"
    if t in ("DEAD_LETTER_GROWTH", "OUTBOX_BACKLOG", "WEB_5XX_THRESHOLD", "SANDBOX_FAILURES"):
        return "TRANSIENT" if "backlog" in t.lower() else "UNKNOWN", "SEV-2"
    if any(m in e for m in AUTH_MARKERS):
        return "AUTH", "SEV-2"
    if any(m in e for m in DATA_MARKERS):
        return "DATA_INTEGRITY", "SEV-2"
    if any(m in e for m in CONFIG_MARKERS):
        return "CONFIG", "SEV-2"
    if any(m in e for m in TRANSIENT_MARKERS):
        return "TRANSIENT", "SEV-3"
    if any(m in e for m in ("keyerror", "typeerror", "attributeerror", "valueerror", "indexerror", "nameerror",
                            "zerodivision", "assertionerror", "notimplemented", "runtimeerror")):
        return "CODE_DEFECT", "SEV-2"
    return "UNKNOWN", "SEV-3"


# --------------------------------------------------------------------------- capture
def capture_incident(s: Session, ctx: AppContext, *, incident_type: str, service: str, summary: str,
                     severity: str | None = None, failure_class: str | None = None, error: str | None = None,
                     application_id: str | None = None, interview_session_id: str | None = None,
                     task_id: int | None = None, outbox_id: str | None = None, fingerprint: str | None = None,
                     context: dict | None = None, correlation_id: str | None = None, trace: str | None = None,
                     escalate_now: bool = True, alertable: bool = True) -> RecoveryIncident | None:
    """Persist (or aggregate into an open) incident. Everything stored is sanitized."""
    if not ctx.settings.recovery_enabled:
        log.error("[recovery disabled] %s/%s: %s", service, incident_type, redact(summary, 300))
        return None
    from app.logging_setup import correlation_id_var
    fp = (fingerprint or f"{incident_type}:{service}:{task_id or outbox_id or application_id or ''}")[:255]
    now = utcnow()
    inc = s.scalar(select(RecoveryIncident).where(RecoveryIncident.fingerprint == fp,
                                                  RecoveryIncident.status.in_([x.value for x in INCIDENT_OPEN]))
                   .order_by(RecoveryIncident.first_seen_at.desc()))
    if inc is not None:
        inc.occurrence_count += 1
        inc.last_seen_at = now
        if severity and SEV_RANK[severity] < SEV_RANK[inc.severity]:
            inc.severity = severity  # escalate severity, never downgrade automatically
        return inc
    klass, sev = classify_failure(incident_type, f"{error or ''} {summary}")
    corr = correlation_id or (correlation_id_var.get() if correlation_id_var.get() != "-" else "")
    ctx_clean = redact_dict(context)
    if trace:
        ctx_clean["trace"] = redact(trace, 3000)
    if error:
        ctx_clean["error"] = redact(error, 800)
    if not alertable:
        ctx_clean["alertable"] = False
    inc = RecoveryIncident(id=new_id("INC"), fingerprint=fp, incident_type=incident_type[:64],
                           failure_class=failure_class or klass, severity=severity or sev,
                           status=S.INCIDENT_DETECTED.value, service=service[:64],
                           environment=ctx.settings.mode.value, summary=redact(summary, 1500), context=ctx_clean,
                           correlation_id=corr[:64], application_id=application_id,
                           interview_session_id=interview_session_id, task_id=task_id, outbox_id=outbox_id,
                           quarantined=(failure_class or klass) == "DATA_INTEGRITY",
                           first_seen_at=now, last_seen_at=now)
    s.add(inc)
    s.flush()
    p4_event(s, "INCIDENT_DETECTED", application_id=application_id, agent="recovery_agent",
             payload={"incident_id": inc.id, "type": inc.incident_type, "service": inc.service},
             message=f"Incident {inc.id} detected: {inc.incident_type} ({inc.service})", level="WARNING")
    inc.status = S.INCIDENT_CLASSIFIED.value
    p4_event(s, "INCIDENT_CLASSIFIED", application_id=application_id, agent="recovery_agent",
             payload={"incident_id": inc.id, "severity": inc.severity, "failure_class": inc.failure_class},
             message=f"Incident {inc.id}: {inc.severity} {inc.failure_class}", level="WARNING")
    if escalate_now:
        process_incident(s, ctx, inc)
    return inc


def note_security_event(s: Session, ctx: AppContext, kind: str, detail: str) -> None:
    """Count security-relevant events (invalid/replayed tokens, unauthorized decisions, repeated 403s)."""
    now = utcnow()
    st = get_state(s, "recovery:security_events")
    window = [t for t in st.get("ts", []) if datetime.fromisoformat(t) > now - timedelta(minutes=10)]
    window.append(now.isoformat())
    set_state(s, "recovery:security_events", {"ts": window[-200:], "last_kind": kind})
    emit_activity("SECURITY", f"Security event: {kind}", "FAILED", level="WARNING")
    if len(window) >= ctx.settings.recovery_security_threshold:
        capture_incident(s, ctx, incident_type="SECURITY_EVENT_THRESHOLD", service="security",
                         summary=f"{len(window)} security events (latest: {kind} - {detail}) within 10 minutes. "
                                 "Possible unauthorized access attempt.",
                         fingerprint="security:threshold", context={"latest_kind": kind, "count": len(window)})


def on_task_dead(s: Session, ctx: AppContext, task: AgentTask, err: str, *, alertable: bool = True) -> None:
    capture_incident(s, ctx, incident_type="TASK_DEAD_LETTERED", service=_service_for(task.task_type),
                     summary=f"Task {task.task_type} #{task.id} failed {task.attempts} time(s) and was dead-lettered: "
                             f"{err[:300]}",
                     error=err, application_id=task.application_id, task_id=task.id,
                     fingerprint=f"task:{task.id}", context={"task_type": task.task_type, "attempts": task.attempts},
                     correlation_id=task.correlation_id, alertable=alertable)


def on_outbox_dead(s: Session, ctx: AppContext, row: EmailOutbox, permanent: bool) -> None:
    if row.category in ("INCIDENT", "ALERT"):
        _alert_delivery_failed(s, ctx, row)
        return
    capture_incident(s, ctx, incident_type="EMAIL_DELIVERY_FAILED", service="communication_agent",
                     summary=f"Email '{row.template_key}' ({row.id}) {'rejected permanently' if permanent else 'failed'}"
                             f" after {row.attempts} attempt(s): {(row.last_error or '')[:300]}",
                     error=row.last_error, application_id=row.application_id, outbox_id=row.id,
                     fingerprint=f"outbox:{row.id}", context={"template": row.template_key, "permanent": permanent,
                                                              "category": row.category},
                     severity="SEV-3" if permanent else None,
                     alertable=row.category in ("EVALUATION", "CANDIDATE_ONBOARDING"))


def capture_exception(ctx: AppContext, *, incident_type: str, service: str, exc: BaseException,
                      application_id: str | None = None, context: dict | None = None) -> str | None:
    """Capture from outside a transaction (web middleware, main loop). Never raises."""
    try:
        err = f"{type(exc).__name__}: {exc}"
        with ctx.db.session() as s:
            inc = capture_incident(s, ctx, incident_type=incident_type, service=service, summary=err[:500],
                                   error=err, application_id=application_id, context=context,
                                   trace="".join(traceback.format_exception(type(exc), exc, exc.__traceback__))[-3000:],
                                   fingerprint=f"{incident_type}:{service}:{type(exc).__name__}:"
                                               f"{(context or {}).get('path', '')}")
            return inc.id if inc else None
    except Exception as e:  # the incident store itself may be down: never mask the original failure
        log.critical("Recovery Agent could not persist incident (%s): %s | original: %s", e,
                     redact(str(e), 200), redact(f"{type(exc).__name__}: {exc}", 300))
        return None


def capture_web_exception(ctx: AppContext, path: str, exc: BaseException) -> str | None:
    now = utcnow()
    _WEB_ERRORS[:] = [t for t in _WEB_ERRORS if t > now - timedelta(minutes=10)] + [now]
    inc_id = capture_exception(ctx, incident_type="UNHANDLED_WEB_EXCEPTION", service="web",
                               exc=exc, context={"path": path[:120]})
    if len(_WEB_ERRORS) >= ctx.settings.recovery_5xx_threshold:
        try:
            with ctx.db.session() as s:
                capture_incident(s, ctx, incident_type="WEB_5XX_THRESHOLD", service="web",
                                 summary=f"{len(_WEB_ERRORS)} unhandled 5xx errors within 10 minutes.",
                                 fingerprint="web:5xx", severity="SEV-2")
        except Exception:
            pass
    return inc_id


def _service_for(task_type: str) -> str:
    from app.orchestrator import AGENT_OF
    return AGENT_OF.get(task_type, "orchestrator")


# --------------------------------------------------------------------------- recovery actions + verifiers
def _attempt(s: Session, inc: RecoveryIncident, action: str, result: str, detail: dict | None = None,
             verification: str = "PENDING") -> RecoveryAttempt:
    inc.recovery_attempts += 1
    att = RecoveryAttempt(incident_id=inc.id, attempt_number=inc.recovery_attempts, action=action, result=result,
                          verification=verification, detail=redact_dict(detail), finished_at=utcnow())
    s.add(att)
    s.flush()
    p4_event(s, "RECOVERY_ATTEMPTED", application_id=inc.application_id, agent="recovery_agent",
             payload={"incident_id": inc.id, "attempt": att.attempt_number, "action": action, "result": result},
             message=f"Recovery {action} for {inc.id}: {result}")
    return att


def _act_requeue_task(s: Session, ctx: AppContext, inc: RecoveryIncident) -> str | None:
    task = s.get(AgentTask, inc.task_id) if inc.task_id else None
    if task is None or task.task_type not in SAFE_RETRY_TASKS or inc.failure_class not in ("TRANSIENT",):
        return None
    if task.status != "DEAD":
        return "SKIPPED"
    task.status, task.next_run_at, task.locked_by = "PENDING", utcnow(), None
    task.max_attempts = task.attempts + 2  # bounded: two more tries per recovery attempt
    return "REQUEUE_IDEMPOTENT_TASK"


def _act_retry_email(s: Session, ctx: AppContext, inc: RecoveryIncident) -> str | None:
    row = s.get(EmailOutbox, inc.outbox_id) if inc.outbox_id else None
    if row is None or inc.failure_class != "TRANSIENT" or (row.last_error or "").startswith("permanent"):
        return None
    if row.status != "DEAD":
        return "SKIPPED"
    try:  # check the prior outcome first: never send the same message twice
        already = ctx.mail.was_sent(row.rfc822_message_id)
    except Exception:
        already = False
    if already:
        from app.agents.communication import _mark_sent
        _mark_sent(s, ctx, row, provider_message_id=row.provider_message_id or "recovered", thread_id=None)
        return "VERIFIED_ALREADY_DELIVERED"
    row.status, row.next_attempt_at, row.max_attempts = "PENDING", utcnow(), row.attempts + 2
    return "RETRY_SAME_OUTBOX_ROW"


def _act_oauth_refresh(s: Session, ctx: AppContext, inc: RecoveryIncident) -> str | None:
    if inc.failure_class != "AUTH":
        return None
    refresher: Callable[[AppContext], bool] | None = ctx.flags.get("oauth_refresher") or _refresh_google_token
    ok = False
    try:
        ok = bool(refresher(ctx))
    except Exception as e:
        log.warning("OAuth refresh failed: %s", redact(str(e), 200))
    if ok:
        ctx.mail_auth_ok = True
        return "OAUTH_REFRESHED"
    return "OAUTH_REFRESH_FAILED"


def _refresh_google_token(ctx: AppContext) -> bool:
    path = ctx.settings.gmail_token_file
    if not path.exists():
        return False
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    creds = Credentials.from_authorized_user_file(str(path))
    if not creds.refresh_token:
        return False
    creds.refresh(Request())
    try:
        path.write_text(creds.to_json(), encoding="utf-8")
    except OSError:
        try:
            cache_tf = Path("var/oauth_cache") / path.name
            cache_tf.parent.mkdir(parents=True, exist_ok=True)
            cache_tf.write_text(creds.to_json(), encoding="utf-8")
        except OSError:
            pass
    return True


def _act_wait_supervisor(s: Session, ctx: AppContext, inc: RecoveryIncident) -> str | None:
    return "AWAIT_SUPERVISOR_RESTART" if inc.incident_type == "WORKER_HEARTBEAT_LOST" else None


ACTIONS: dict[str, Callable[[Session, AppContext, RecoveryIncident], str | None]] = {
    "TASK_DEAD_LETTERED": _act_requeue_task,
    "EMAIL_DELIVERY_FAILED": _act_retry_email,
    "OAUTH_TOKEN_EXPIRED": _act_oauth_refresh,
    "WORKER_HEARTBEAT_LOST": _act_wait_supervisor,
}


def _verify_task(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    task = s.get(AgentTask, inc.task_id) if inc.task_id else None
    if task is None:
        return False
    return True if task.status == "DONE" else False if task.status in ("DEAD", "CANCELLED") else None


def _verify_email(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    row = s.get(EmailOutbox, inc.outbox_id) if inc.outbox_id else None
    if row is None:
        return False
    return True if row.status == "SENT" else False if row.status in ("DEAD", "CANCELLED", "BLOCKED") else None


def _verify_heartbeat(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    hb = get_state(s, (inc.context or {}).get("heartbeat_key") or "")
    if not hb.get("ts"):
        return None
    fresh = datetime.fromisoformat(hb["ts"]) > utcnow() - timedelta(seconds=ctx.settings.recovery_heartbeat_stale_seconds)
    return True if fresh else None


def _verify_db(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    s.execute(text("SELECT 1"))
    return True


def _verify_oauth(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    return True if ctx.mail_auth_ok else False


def _verify_storage(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    try:
        key = f"healthcheck/recovery_{inc.id}.txt"
        ctx.storage.put(key, b"ok", "text/plain")
        ok = ctx.storage.get(key) == b"ok"
        ctx.storage.delete(key)  # only our own health-check object is ever deleted
        return ok
    except Exception:
        return False


VERIFIERS = {"TASK_DEAD_LETTERED": _verify_task, "EMAIL_DELIVERY_FAILED": _verify_email,
             "WORKER_HEARTBEAT_LOST": _verify_heartbeat, "DATABASE_UNAVAILABLE": _verify_db,
             "OAUTH_TOKEN_EXPIRED": _verify_oauth, "STORAGE_UNAVAILABLE": _verify_storage}


# --------------------------------------------------------------------------- lifecycle
def attempt_safe_recovery(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool:
    """Run ONE bounded safe action. Returns True if an action was started (verification pending)."""
    if recovery_paused(s):
        inc.context = {**(inc.context or {}), "recovery_paused": True}
        return False
    if inc.recovery_attempts >= ctx.settings.recovery_max_attempts:
        return False
    fn = ACTIONS.get(inc.incident_type)
    action = fn(s, ctx, inc) if fn else None
    if action is None:
        return False
    inc.status = S.RECOVERY_IN_PROGRESS.value
    failed = action.endswith("FAILED")
    _attempt(s, inc, action, "FAILED" if failed else "SUCCEEDED" if action != "SKIPPED" else "SKIPPED")
    if failed:
        return False
    inc.status = S.RECOVERY_VERIFICATION_PENDING.value
    inc.verify_after = utcnow() + timedelta(seconds=ctx.settings.recovery_verify_delay_seconds)
    return True


def verify_recovery(s: Session, ctx: AppContext, inc: RecoveryIncident) -> bool | None:
    fn = VERIFIERS.get(inc.incident_type)
    if fn is None:
        return None
    try:
        ok = fn(s, ctx, inc)
    except Exception as e:
        log.warning("verification of %s raised %s", inc.id, redact(str(e), 200))
        ok = False
    last = s.scalar(select(RecoveryAttempt).where(RecoveryAttempt.incident_id == inc.id)
                    .order_by(RecoveryAttempt.attempt_number.desc()))
    if ok is not None and last is not None and last.verification == "PENDING":
        last.verification = "PASSED" if ok else "FAILED"
    if ok:
        p4_event(s, "RECOVERY_VERIFIED", application_id=inc.application_id, agent="recovery_agent",
                 payload={"incident_id": inc.id}, message=f"Recovery verified for {inc.id}")
    return ok


def _resolve(s: Session, inc: RecoveryIncident, note: str, actor: str = "recovery_agent") -> None:
    inc.status = S.RESOLVED.value
    inc.resolved_at, inc.resolution_note = utcnow(), note[:1000]
    p4_event(s, "INCIDENT_RESOLVED", application_id=inc.application_id, actor=actor, agent="recovery_agent",
             payload={"incident_id": inc.id, "note": note[:300]}, message=f"Incident {inc.id} resolved: {note[:80]}")


def _should_alert(ctx: AppContext, inc: RecoveryIncident) -> bool:
    if (inc.context or {}).get("alertable") is False:
        return False
    if SEV_RANK[inc.severity] <= SEV_RANK.get(ctx.settings.recovery_alert_min_severity, 3):
        return True
    return inc.occurrence_count >= ctx.settings.recovery_sev4_repeat_threshold


def process_incident(s: Session, ctx: AppContext, inc: RecoveryIncident) -> None:
    status = S(inc.status)
    if status == S.INCIDENT_CLASSIFIED:
        if inc.failure_class in ("TRANSIENT", "AUTH", "PROCESS") and attempt_safe_recovery(s, ctx, inc):
            return
        if inc.severity == "SEV-1" and inc.failure_class == "SECURITY":
            inc.processing_paused = True  # affected action stopped; evidence preserved in the incident record
        if _should_alert(ctx, inc):
            escalate_incident_to_admin(s, ctx, inc)
        return
    if status == S.RECOVERY_VERIFICATION_PENDING:
        if inc.verify_after and utcnow() < inc.verify_after:
            return
        ok = verify_recovery(s, ctx, inc)
        if ok:
            _resolve(s, inc, f"verified healthy after {inc.recovery_attempts} recovery attempt(s)")
        elif ok is False:
            inc.status = S.INCIDENT_CLASSIFIED.value
            if not attempt_safe_recovery(s, ctx, inc):
                escalate_incident_to_admin(s, ctx, inc, reason="recovery failed verification")
        elif inc.verify_after and utcnow() > inc.verify_after + timedelta(minutes=30):
            escalate_incident_to_admin(s, ctx, inc, reason="recovery not verified within 30 minutes")
        return
    if status in (S.ESCALATION_PENDING, S.ADMIN_NOTIFIED, S.ACKNOWLEDGED, S.RESOLUTION_IN_PROGRESS):
        ok = verify_recovery(s, ctx, inc) if inc.incident_type in VERIFIERS else None
        if ok and status != S.ESCALATION_PENDING:
            _resolve(s, inc, "service verified healthy after escalation")
        elif status == S.ESCALATION_PENDING:
            escalate_incident_to_admin(s, ctx, inc, reason="retrying alert delivery")


def escalate_incident_to_admin(s: Session, ctx: AppContext, inc: RecoveryIncident, *, reason: str = "") -> int:
    """Queue the sanitized alert. The incident becomes ADMIN_NOTIFIED only once delivery is confirmed."""
    from app.agents.communication import enqueue_email
    st = ctx.settings
    now = utcnow()
    last = s.scalar(select(AdminAlert).where(AdminAlert.incident_id == inc.id)
                    .order_by(AdminAlert.escalation_number.desc(), AdminAlert.created_at.desc()))
    if last is not None:
        if last.status == "PENDING":
            return 0  # an alert is already on its way
        if last.status == "SENT" and now - last.created_at < timedelta(minutes=st.recovery_alert_cooldown_minutes):
            return 0
        if last.status in ("FAILED", "FALLBACK_LOGGED") and \
                now - last.created_at < timedelta(minutes=min(15, st.recovery_alert_cooldown_minutes)):
            return 0
    n = (last.escalation_number + 1) if last else 1
    if n > st.recovery_max_attempts + 2:
        return 0  # bounded alert retries; incident stays visible on /recovery/incidents and in logs
    inc.status = S.ESCALATION_PENDING.value
    recipients = st.recovery_recipients
    outbound_paused = bool(get_setting(s, OUTBOUND_PAUSED, False)) or not st.outbound_email_enabled
    if not recipients or outbound_paused:
        why = "no recovery alert recipient configured" if not recipients else "outbound email paused (kill switch)"
        s.add(AdminAlert(id=new_id("ALR"), incident_id=inc.id, escalation_number=n, recipient="-", channel="LOG",
                         status="FALLBACK_LOGGED", last_error=why))
        log.critical("INCIDENT %s [%s] %s/%s NOT emailed (%s): %s", inc.id, inc.severity, inc.service,
                     inc.incident_type, why, inc.summary[:300])
        emit_activity("RECOVERY", f"Incident {inc.id} ({inc.severity}) could not be emailed: {why}", "FAILED",
                      level="ERROR", app_id=inc.application_id or "-")
        return 0
    actions = s.scalars(select(RecoveryAttempt).where(RecoveryAttempt.incident_id == inc.id)
                        .order_by(RecoveryAttempt.attempt_number)).all()
    headline = f"{inc.service.replace('_', ' ').title()} - {inc.incident_type.replace('_', ' ').lower()}"
    queued = 0
    for to in recipients:
        alert = AdminAlert(id=new_id("ALR"), incident_id=inc.id, escalation_number=n, recipient=to, status="PENDING")
        s.add(alert)
        s.flush()
        from app.agents.p4_common import link, p4_token
        ack = p4_token(ctx, "INC", inc.id, inc.application_id, to, "ANY", n, now + timedelta(days=14))
        row = enqueue_email(s, ctx, template_key="p4_incident_alert", to_addr=to, category="INCIDENT",
                            idempotency_key=f"p4-inc:{inc.id}:{n}:{to}", on_sent_action=f"P4_ALERT_SENT:{alert.id}",
                            variables={
                                "severity": inc.severity, "headline": headline[:90], "incident_ref": inc.id,
                                "environment": inc.environment, "service": inc.service,
                                "incident_type": inc.incident_type, "failure_class": inc.failure_class,
                                "first_seen": f"{inc.first_seen_at:%Y-%m-%d %H:%M:%S}",
                                "last_seen": f"{inc.last_seen_at:%Y-%m-%d %H:%M:%S}",
                                "occurrences": inc.occurrence_count, "correlation_id": inc.correlation_id or "-",
                                "workflow_ref": ", ".join(x for x in [
                                    f"application {inc.application_id}" if inc.application_id else "",
                                    f"session {inc.interview_session_id}" if inc.interview_session_id else "",
                                    f"task #{inc.task_id}" if inc.task_id else "",
                                    f"outbox {inc.outbox_id}" if inc.outbox_id else ""] if x) or "-",
                                "attempts": inc.recovery_attempts,
                                "actions": "; ".join(f"{a.action}={a.result}/{a.verification}" for a in actions) or "none (not a known safe transient failure)",
                                "impact": _impact(inc) + (f" ({reason})" if reason else ""),
                                "paused": "yes" if inc.processing_paused or recovery_paused(s) else "no",
                                "summary": redact(inc.summary, 1200),
                                "next_step": NEXT_STEP.get(inc.failure_class, NEXT_STEP["UNKNOWN"]),
                                "logs_url": f"{st.app_base_url}/activity-logs",
                                "ack_url": link(ctx, "/phase4/incident", ack),
                                "ack_required": "yes" if inc.requires_ack else "no"})
        if row is not None:
            alert.outbox_id, alert.message_id = row.id, row.rfc822_message_id
            queued += 1
    p4_event(s, "INCIDENT_ESCALATED", application_id=inc.application_id, agent="recovery_agent",
             payload={"incident_id": inc.id, "escalation": n, "recipients": len(recipients), "reason": reason},
             message=f"Incident {inc.id} escalated to admin ({inc.severity})", level="ERROR")
    return queued


def _impact(inc: RecoveryIncident) -> str:
    if inc.quarantined:
        return "Affected records quarantined (flagged, not modified); dependent automation may be blocked"
    if inc.processing_paused:
        return "Affected operation paused pending human review"
    return {"SEV-1": "Critical - service or data integrity at risk", "SEV-2": "Core workflow degraded",
            "SEV-3": "Single workflow affected; fallback/retry in place", "SEV-4": "Minor"}[inc.severity]


def _on_alert_sent(s: Session, ctx: AppContext, row: EmailOutbox) -> None:
    alert = s.get(AdminAlert, row.on_sent_action.split(":", 1)[1])
    if alert is None or alert.status == "SENT":
        return
    alert.status, alert.sent_at = "SENT", row.sent_at or utcnow()
    inc = s.get(RecoveryIncident, alert.incident_id)
    if inc.status == S.ESCALATION_PENDING.value:
        inc.status = S.ADMIN_NOTIFIED.value
    p4_event(s, "ADMIN_ALERT_SENT", application_id=inc.application_id, agent="recovery_agent",
             payload={"incident_id": inc.id, "alert_id": alert.id, "recipient": alert.recipient},
             message=f"Incident alert {inc.id} delivered")


def _alert_delivery_failed(s: Session, ctx: AppContext, row: EmailOutbox) -> None:
    alert = s.get(AdminAlert, (row.on_sent_action or ":").split(":", 1)[1])
    if alert is None:
        return
    alert.status, alert.last_error = "FAILED", (row.last_error or "")[:500]
    inc = s.get(RecoveryIncident, alert.incident_id)
    inc.status = S.ESCALATION_PENDING.value  # never silently "notified"
    log.critical("ALERT DELIVERY FAILED for incident %s [%s] %s: %s (fallback: log + /recovery/incidents)",
                 inc.id, inc.severity, inc.incident_type, inc.summary[:300])
    emit_activity("RECOVERY", f"Alert email for {inc.id} failed - incident remains ESCALATION_PENDING", "FAILED",
                  level="ERROR", app_id=inc.application_id or "-")
    capture_incident(s, ctx, incident_type="ALERT_DELIVERY_FAILED", service="recovery_agent",
                     summary=f"Alert email for {inc.id} could not be delivered: {(row.last_error or '')[:200]}",
                     fingerprint="alert-delivery", alertable=False, escalate_now=False)


def record_admin_incident_acknowledgement(s: Session, ctx: AppContext, incident_id: str, admin_id: str) -> str:
    admin = (admin_id or "").lower()
    inc = s.get(RecoveryIncident, incident_id)
    if inc is None:
        return "Incident not found."
    if admin not in ctx.settings.recovery_recipients and admin not in ctx.settings.approver_allowlist:
        note_security_event(s, ctx, "UNAUTHORIZED_INCIDENT_ACK", f"ack attempt on {incident_id}")
        return "Not authorized."
    if inc.status in (S.RESOLVED.value, S.CLOSED.value):
        return f"Incident is already {inc.status}."
    inc.status, inc.acknowledged_by, inc.acknowledged_at = S.ACKNOWLEDGED.value, admin, utcnow()
    s.execute(update(AdminAlert).where(AdminAlert.incident_id == inc.id, AdminAlert.acknowledged_at.is_(None))
              .values(acknowledged_by=admin, acknowledged_at=utcnow()))
    p4_event(s, "INCIDENT_ACKNOWLEDGED", application_id=inc.application_id, actor=admin, agent="recovery_agent",
             payload={"incident_id": inc.id})
    return f"Incident {inc.id} acknowledged by {admin}. It stays open until verified healthy or closed by an owner."


def resolve_incident(s: Session, ctx: AppContext, incident_id: str, admin_id: str, note: str = "",
                     close: bool = False) -> str:
    admin = (admin_id or "").lower()
    inc = s.get(RecoveryIncident, incident_id)
    if inc is None:
        return "Incident not found."
    if admin not in ctx.settings.recovery_recipients and admin not in ctx.settings.approver_allowlist:
        return "Not authorized."
    inc.status = S.CLOSED.value if close else S.RESOLVED.value
    inc.resolved_at, inc.resolution_note = utcnow(), f"{admin}: {note}"[:1000]
    p4_event(s, "INCIDENT_RESOLVED", application_id=inc.application_id, actor=admin, agent="recovery_agent",
             payload={"incident_id": inc.id, "closed": close})
    return f"Incident {inc.id} {inc.status.lower()} by {admin}."


# --------------------------------------------------------------------------- health monitors
def write_heartbeat(ctx: AppContext, role: str = "worker") -> None:
    with ctx.db.session() as s:
        set_state(s, f"heartbeat:{role}:{ctx.settings.worker_id}", {"ts": utcnow().isoformat(), "pid": os.getpid()})


def record_process_start(ctx: AppContext, role: str = "worker") -> bool:
    """Record a long-running process start. Returns False when a restart loop trips the circuit breaker."""
    with ctx.db.session() as s:
        now = utcnow()
        st = get_state(s, f"recovery:starts:{role}")
        starts = [t for t in st.get("ts", []) if datetime.fromisoformat(t) > now - timedelta(minutes=10)] + [now.isoformat()]
        set_state(s, f"recovery:starts:{role}", {"ts": starts[-50:]})
        if len(starts) >= ctx.settings.recovery_restart_loop_threshold:
            set_setting(s, RESTART_CIRCUIT, True, "recovery_agent")
            capture_incident(s, ctx, incident_type="RESTART_LOOP", service=role, severity="SEV-2",
                             summary=f"{len(starts)} {role} starts within 10 minutes - restart loop circuit breaker "
                                     "opened; processing stopped until an operator resets it "
                                     "(python run.py --reset-restart-circuit).",
                             fingerprint=f"restart-loop:{role}")
            return False
        return not get_setting(s, RESTART_CIRCUIT, False)


def record_db_outage(ctx: AppContext, started: datetime, failures: int, error: str) -> None:
    secs = int((utcnow() - started).total_seconds())
    with ctx.db.session() as s:
        capture_incident(s, ctx, incident_type="DATABASE_UNAVAILABLE", service="database",
                         summary=f"Database connection failed {failures} time(s) over ~{secs}s; reconnected and "
                                 "resumed from durable AgentTask state.", error=error,
                         fingerprint=f"db-outage:{started:%Y%m%d%H%M}", context={"failures": failures, "seconds": secs},
                         severity="SEV-1" if secs >= 120 else "SEV-3")


def _monitor(s: Session, ctx: AppContext) -> None:
    st = ctx.settings
    now = utcnow()
    # worker heartbeat
    from app.db.models import IntegrationState
    for row in s.scalars(select(IntegrationState).where(IntegrationState.key.like("heartbeat:%"))).all():
        ts = (row.value or {}).get("ts")
        if ts and datetime.fromisoformat(ts) < now - timedelta(seconds=st.recovery_heartbeat_stale_seconds):
            capture_incident(s, ctx, incident_type="WORKER_HEARTBEAT_LOST", service=row.key.split(":")[1],
                             summary=f"No heartbeat from {row.key} since {ts} UTC.", fingerprint=f"hb:{row.key}",
                             context={"heartbeat_key": row.key})
    # dead-letter growth
    dead = s.scalar(select(func.count()).select_from(AgentTask).where(
        AgentTask.status == "DEAD", AgentTask.updated_at >= now - timedelta(hours=1))) or 0
    if dead >= st.recovery_dead_task_threshold:
        capture_incident(s, ctx, incident_type="DEAD_LETTER_GROWTH", service="orchestrator", severity="SEV-2",
                         summary=f"{dead} tasks dead-lettered within the last hour.",
                         fingerprint=f"dead-growth:{now:%Y%m%d%H}")
    # outbox backlog (ignored while an operator deliberately paused outbound email)
    if not get_setting(s, OUTBOUND_PAUSED, False) and st.outbound_email_enabled:
        backlog = s.scalar(select(func.count()).select_from(EmailOutbox).where(
            EmailOutbox.status == "PENDING", EmailOutbox.created_at < now - timedelta(minutes=30))) or 0
        if backlog >= st.recovery_outbox_backlog_threshold:
            capture_incident(s, ctx, incident_type="OUTBOX_BACKLOG", service="communication_agent",
                             summary=f"{backlog} outbound emails pending for more than 30 minutes.",
                             fingerprint="outbox-backlog", severity="SEV-2")
    # sandbox failures / resource exhaustion
    errs = s.scalar(select(func.count()).select_from(CodeExecutionRun).where(
        CodeExecutionRun.status.in_(["ERROR", "BLOCKED"]), CodeExecutionRun.created_at >= now - timedelta(hours=1))) or 0
    if errs >= 3:
        capture_incident(s, ctx, incident_type="SANDBOX_FAILURES", service="coding_sandbox", severity="SEV-2",
                         summary=f"{errs} sandbox executions failed/blocked within the last hour.",
                         fingerprint=f"sandbox:{now:%Y%m%d%H}")
    # storage capacity
    if st.storage_backend == "local":
        try:
            free_mb = shutil.disk_usage(st.local_storage_dir).free // (1024 * 1024)
            if free_mb < st.recovery_min_free_disk_mb:
                capture_incident(s, ctx, incident_type="STORAGE_CAPACITY_LOW", service="storage",
                                 summary=f"Only {free_mb} MB free in private storage.", fingerprint="disk-low")
        except OSError:
            pass
    # data consistency (detect + quarantine only; never auto-rewrite)
    for onb in s.scalars(select(OnboardingRequest).where(OnboardingRequest.state == "REMINDER_SENT")).all():
        rem = s.scalar(select(OnboardingReminder).where(OnboardingReminder.onboarding_request_id == onb.id))
        if rem is None or rem.status != "SENT" or onb.reminder_count != 1:
            capture_incident(s, ctx, incident_type="DATA_INCONSISTENCY", service="followup_agent",
                             summary=f"Onboarding {onb.id} is REMINDER_SENT but its reminder record is inconsistent.",
                             application_id=onb.application_id, fingerprint=f"inconsistent:{onb.id}")
    stale = s.scalars(select(InterviewSession.id).where(
        InterviewSession.meeting_status == "LIVE_ENDED", InterviewSession.live_ended_at < now - timedelta(hours=1),
        InterviewSession.id.not_in(select(InterviewReport.interview_session_id)))).all()
    for sid in stale[:10]:
        capture_incident(s, ctx, incident_type="DATA_INCONSISTENCY", service="interview",
                         summary=f"Interview {sid} ended over an hour ago but no Phase 3 report is persisted.",
                         interview_session_id=sid, fingerprint=f"no-report:{sid}", severity="SEV-2")


def recovery_maintenance(ctx: AppContext) -> None:
    if not ctx.settings.recovery_enabled:
        return
    with ctx.db.session() as s:
        _monitor(s, ctx)
    with ctx.db.session() as s:
        ids = s.scalars(select(RecoveryIncident.id).where(
            RecoveryIncident.status.in_([x.value for x in INCIDENT_OPEN])).order_by(RecoveryIncident.first_seen_at)
            .limit(100)).all()
    for iid in ids:
        try:
            with ctx.db.session() as s:
                process_incident(s, ctx, s.get(RecoveryIncident, iid))
        except Exception as e:  # one bad incident never blocks the others
            log.error("Recovery processing of %s failed: %s", iid, redact(str(e), 200))


def register_hooks() -> None:
    from app.agents.communication import ON_DEAD_HOOKS, ON_SENT_HOOKS
    ON_SENT_HOOKS["P4_ALERT_SENT"] = _on_alert_sent
    if on_outbox_dead not in ON_DEAD_HOOKS:
        ON_DEAD_HOOKS.append(on_outbox_dead)


register_hooks()
