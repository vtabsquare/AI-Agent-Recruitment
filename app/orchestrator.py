"""Master Orchestrator: routes durable tasks to agents, runs the background loop, recovers after
restarts/outages, enforces retries and dead-lettering, and runs periodic maintenance."""
from __future__ import annotations

import time
from datetime import timedelta
from typing import Callable

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from app.agents import pipeline
from app.agents import evaluation, followup, recovery  # Phase 4 (import registers outbox hooks)
from app.agents.communication import dispatch_outbox, operator_alert, recover_stale_sending
from app.scheduling import agent as scheduling
from app.agents.job_agent import sync_jobs
from app.integrations import officehub
from app.context import AppContext
from app.db.models import AgentTask, Application, ApprovalRequest, CandidateDocument, EmailAttachment, utcnow
from app.db.session import run_migrations
from app.domain.states import AppState, is_allowed
from app.logging_setup import emit_activity, get_logger, log_context, start_cross_process_tailer
from app.services.workflow import (
    ConcurrentModification, audit, backoff_seconds, enqueue_task, record_event, transition,
)

log = get_logger("orchestrator")

HANDLERS: dict[str, Callable[[AppContext, Session, AgentTask], None]] = {
    "PROCESS_INBOUND_EMAIL": pipeline.handle_inbound,
    "PROCESS_DOCUMENTS": pipeline.handle_documents,
    "EXTRACT_PROFILE": pipeline.handle_profile,
    "MATCH_JOB": pipeline.handle_match,
    "SCREEN_APPLICATION": pipeline.handle_screen,
    "REQUEST_APPROVAL": pipeline.handle_request_approval,
    # Phase 2 - Scheduling Agent
    "START_SCHEDULING": scheduling.handle_start_scheduling,
    "BOOK_INTERVIEW": scheduling.handle_book_interview,
    "CANCEL_INTERVIEW": scheduling.handle_cancel_interview,
    # Phase 4 - Evaluation / Follow-up agents
    "EVALUATE_INTERVIEW": evaluation.handle_evaluate,
    "GENERATE_EVALUATION_PDF": evaluation.handle_generate_pdf,
    "SEND_ONBOARDING_INVITATION": followup.handle_send_invitation,
    # Accepted internship offer -> intern in OfficeAgent360
    officehub.TASK_TYPE: officehub.handle_sync_intern,
}
# Post-interview tasks: when they fail for good the application is NOT moved to PROCESSING_FAILED
# (the candidate's own progress is unaffected); the Recovery Agent raises the incident instead.
PHASE4_TASKS = {"EVALUATE_INTERVIEW", "GENERATE_EVALUATION_PDF", "SEND_ONBOARDING_INVITATION", officehub.TASK_TYPE}
AGENT_OF = {
    "PROCESS_INBOUND_EMAIL": "intake", "PROCESS_DOCUMENTS": "document_agent", "EXTRACT_PROFILE": "document_agent",
    "MATCH_JOB": "job_agent", "SCREEN_APPLICATION": "screening_agent", "REQUEST_APPROVAL": "approval_agent",
    "START_SCHEDULING": "scheduling_agent", "BOOK_INTERVIEW": "scheduling_agent", "CANCEL_INTERVIEW": "scheduling_agent",
    "EVALUATE_INTERVIEW": "evaluation_agent", "GENERATE_EVALUATION_PDF": "evaluation_agent",
    "SEND_ONBOARDING_INVITATION": "followup_agent",
    officehub.TASK_TYPE: "officehub_sync",
}


class Orchestrator:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self._last_poll = 0.0
        self._last_reconcile = 0.0
        self._last_maint = 0.0
        self._last_purge = 0.0
        self._stop = False
        self._db_failures = 0
        self._db_outage_started = None
        self._db_last_error = ""
        self._last_heartbeat = 0.0

    # ------------------------------------------------------------------ startup
    def startup(self) -> None:
        try:
            applied = run_migrations(self.ctx.db)
        except Exception as e:
            # never auto-repair a schema: record (if the DB accepts writes), alert, and refuse to start
            log.critical("Database migration failed: %s", e)
            if self.ctx.settings.recovery_enabled:
                recovery.capture_exception(self.ctx, incident_type="MIGRATION_FAILED", service="database", exc=e)
                try:
                    from app.agents.communication import dispatch_outbox
                    dispatch_outbox(self.ctx)  # deliver the SEV-1 alert before stopping
                except Exception:
                    pass
            raise
        if applied:
            log.info("Migrations applied: %s", applied)
        if self.ctx.settings.sync_jobs_on_start:
            with self.ctx.db.session() as s:
                sync_jobs(s, self.ctx.settings)
                from app.services.role_kb import ensure_kb_seeded
                ensure_kb_seeded(s, settings=self.ctx.settings)
        if self.ctx.settings.evaluation_enabled:
            try:
                with self.ctx.db.session() as s:
                    evaluation.ensure_rubrics_seeded(s, self.ctx)
            except Exception as e:  # invalid rubric config -> incident; evaluations go to review, nothing else stops
                log.error("Evaluation rubric seeding failed: %s", e)
                recovery.capture_exception(self.ctx, incident_type="RUBRIC_CONFIG_INVALID", service="evaluation_agent",
                                           exc=e)
        self.recover()

    def recover(self) -> None:
        """Restart recovery: release tasks a crashed worker held; verify half-sent emails."""
        with self.ctx.db.session() as s:
            n = s.execute(update(AgentTask).where(AgentTask.status == "RUNNING")
                          .values(status="PENDING", locked_by=None, locked_at=None,
                                  next_run_at=utcnow())).rowcount
        if n:
            log.warning("Recovered %d task(s) left RUNNING by a previous process", n)
        recover_stale_sending(self.ctx, older_than_minutes=0)

    # ------------------------------------------------------------------ tasks
    def run_due_tasks(self, limit: int = 25) -> int:
        with self.ctx.db.session() as s:
            ids = s.scalars(select(AgentTask.id).where(AgentTask.status == "PENDING", AgentTask.next_run_at <= utcnow())
                            .order_by(AgentTask.next_run_at, AgentTask.id).limit(limit)).all()
        done = 0
        for tid in ids:
            if self._run_task(tid):
                done += 1
        return done

    def _run_task(self, tid: int) -> bool:
        ctx = self.ctx
        with ctx.db.session() as s:
            claimed = s.execute(update(AgentTask).where(AgentTask.id == tid, AgentTask.status == "PENDING")
                                .values(status="RUNNING", locked_by=ctx.settings.worker_id, locked_at=utcnow(),
                                        attempts=AgentTask.attempts + 1)).rowcount
            if claimed != 1:
                return False
            t = s.get(AgentTask, tid)
            ttype, corr, app_id, attempts = t.task_type, t.correlation_id, t.application_id, t.attempts
        handler = HANDLERS.get(ttype)
        t0 = time.monotonic()
        with log_context(correlation_id=corr or f"task{tid}", application_id=app_id, task_id=str(tid)):
            try:
                if handler is None:
                    raise RuntimeError(f"No handler for task type {ttype}")
                with ctx.db.session() as s:
                    task = s.get(AgentTask, tid)
                    handler(ctx, s, task)
                    task.status = "DONE"
                    task.locked_by = None
                    task.last_error = None
                    audit(s, AGENT_OF.get(ttype, "orchestrator"), ttype, "OK", application_id=app_id, task_id=tid,
                          duration_ms=int((time.monotonic() - t0) * 1000))
                return True
            except OperationalError:
                raise  # database outage: handled by the main loop; task is recovered on next start/cycle
            except Exception as e:
                self._task_failed(tid, ttype, app_id, attempts, e, t0)
                return False

    def _task_failed(self, tid: int, ttype: str, app_id: str | None, attempts: int, e: Exception, t0: float) -> None:
        err = f"{type(e).__name__}: {e}"
        with self.ctx.db.session() as s:
            task = s.get(AgentTask, tid)
            task.last_error = err[:2000]
            task.locked_by = None
            audit(s, AGENT_OF.get(ttype, "orchestrator"), ttype, "ERROR", application_id=app_id, task_id=tid,
                  duration_ms=int((time.monotonic() - t0) * 1000), error=err)
            if isinstance(e, ConcurrentModification) or attempts < task.max_attempts:
                delay = backoff_seconds(attempts, base=5 if isinstance(e, ConcurrentModification) else 15)
                task.status = "PENDING"
                task.next_run_at = utcnow() + timedelta(seconds=delay)
                emit_activity("WORKFLOW", f"Task {ttype} #{tid} failed (retry {attempts}/{task.max_attempts})", "FAILED",
                              level="WARNING", app_id=app_id or "-")
                return
            task.status = "DEAD"
            emit_activity("WORKFLOW", f"Task {ttype} #{tid} moved to DEAD-LETTER: {err[:120]}", "FAILED",
                          level="ERROR", app_id=app_id or "-")
            record_event(s, "TASK_DEAD_LETTERED", application_id=app_id,
                         payload={"task_id": tid, "task_type": ttype, "error": err[:500]})
            app = s.get(Application, app_id) if app_id else None
            if ttype not in PHASE4_TASKS and app and is_allowed(AppState(app.state), AppState.PROCESSING_FAILED):
                transition(s, app, AppState.PROCESSING_FAILED, reason=f"{ttype} failed permanently")
            # Recovery Agent: classify, maybe safely re-queue (idempotent task types only), verify or escalate.
            # Phase 1-3 tasks keep their existing operator alert, so their incident is not e-mailed twice.
            recovery.on_task_dead(s, self.ctx, task, err, alertable=ttype in PHASE4_TASKS)
            if ttype in PHASE4_TASKS and self.ctx.settings.recovery_enabled:
                return
            operator_alert(s, self.ctx, f"Task {ttype} failed permanently",
                           f"Task #{tid} for application {app_id} failed {attempts} times.\nLast error: {err[:800]}\n"
                           f"Retry with: python run.py --retry-task {tid}", key=f"dead:task:{tid}")

    # ------------------------------------------------------------------ maintenance
    def maintenance(self) -> None:
        ctx = self.ctx
        now = utcnow()
        with ctx.db.session() as s:
            # stale RUNNING tasks (worker crashed mid-task in another process)
            s.execute(update(AgentTask).where(AgentTask.status == "RUNNING",
                                              AgentTask.locked_at < now - timedelta(minutes=15))
                      .values(status="PENDING", locked_by=None, next_run_at=now))
            # expired approvals
            for apr in s.scalars(select(ApprovalRequest).where(ApprovalRequest.status == "PENDING",
                                                               ApprovalRequest.expires_at < now)).all():
                apr.status = "EXPIRED"
                app = s.get(Application, apr.application_id)
                with log_context(application_id=app.id):
                    record_event(s, "APPROVAL_EXPIRED", application=app, payload={"approval_request_id": apr.id})
                    if app.state != AppState.APPROVAL_PENDING.value:
                        continue
                    transition(s, app, AppState.SCREENING_REVIEW, reason=f"approval {apr.id} expired")
                    if apr.reissue_count < ctx.settings.approval_max_reissues:
                        enqueue_task(s, "REQUEST_APPROVAL", {"application_id": app.id,
                                                             "screening_result_id": apr.screening_result_id,
                                                             "reissue_count": apr.reissue_count + 1},
                                     idempotency_key=f"approval:{apr.screening_result_id}:reissue:{apr.id}",
                                     application_id=app.id)
                        log.warning("Approval %s expired - reissuing (%d/%d)", apr.id, apr.reissue_count + 1,
                                    ctx.settings.approval_max_reissues)
                    else:
                        operator_alert(s, ctx, "Approval expired without decision",
                                       f"{app.id}: approval {apr.id} expired and reissue limit reached. "
                                       f"Reissue with COMMAND: REISSUE_APPROVAL {app.id}", key=f"expired:{apr.id}")
        recover_stale_sending(ctx)
        # Phase 2: reminders, escalations, offer expiry, paused jobs, calendar sync, scheduling kick-off
        scheduling.maintenance(ctx)
        # Phase 4: evaluation sweep + decision expiry, single onboarding reminder / no-response escalation, recovery
        for name, fn in (("evaluation", evaluation.evaluation_maintenance), ("followup", followup.followup_maintenance),
                         ("recovery", recovery.recovery_maintenance)):
            try:
                fn(ctx)
            except OperationalError:
                raise
            except Exception as e:  # one agent's maintenance failure never blocks the others
                log.exception("Phase 4 %s maintenance failed: %s", name, e)
                recovery.capture_exception(ctx, incident_type="MAINTENANCE_FAILED", service=f"{name}_maintenance", exc=e)

    def purge_retention(self) -> int:
        """Delete stored documents/extracted text of closed applications older than RETENTION_DAYS."""
        ctx = self.ctx
        cutoff = utcnow() - timedelta(days=ctx.settings.retention_days)
        closed = [AppState.REJECTED.value, AppState.WITHDRAWN.value, AppState.CLOSED.value]
        purged = 0
        with ctx.db.session() as s:
            apps = s.scalars(select(Application).where(Application.state.in_(closed),
                                                       Application.updated_at < cutoff)).all()
            for app in apps:
                docs = s.scalars(select(CandidateDocument).where(CandidateDocument.application_id == app.id,
                                                                 CandidateDocument.storage_path != "")).all()
                for d in docs:
                    shared = s.scalar(select(CandidateDocument.id).where(
                        CandidateDocument.sha256 == d.sha256, CandidateDocument.application_id != app.id,
                        CandidateDocument.storage_path != ""))
                    if not shared:
                        ctx.storage.delete(d.storage_path)
                        s.execute(update(EmailAttachment).where(EmailAttachment.sha256 == d.sha256)
                                  .values(storage_path=""))
                    d.storage_path = ""
                    d.extracted_text = ""
                    purged += 1
                if docs:
                    record_event(s, "DATA_RETENTION_PURGE", application=app, payload={"documents": len(docs)})
        if purged:
            log.info("Retention purge removed %d document(s)", purged)
        return purged

    # ------------------------------------------------------------------ loop
    def cycle(self, force_poll: bool = False) -> dict:
        st = self.ctx.settings
        now = time.monotonic()
        stats = {"ingested": 0, "tasks": 0, "sent": 0}
        poll_due = force_poll or (now - self._last_poll) >= st.gmail_poll_interval_seconds
        if poll_due:
            reconcile = (now - self._last_reconcile) >= st.gmail_reconcile_interval_seconds
            stats["ingested"] = pipeline.ingest_mailbox(self.ctx, reconcile=reconcile and self._last_reconcile > 0)
            self._last_poll = now
            if reconcile:
                self._last_reconcile = now
        for _ in range(10):  # drain the queue in bursts
            n = self.run_due_tasks()
            stats["tasks"] += n
            if n == 0:
                break
        stats["sent"] = dispatch_outbox(self.ctx)
        if self.ctx.settings.recovery_enabled and now - self._last_heartbeat >= 30:
            recovery.write_heartbeat(self.ctx)
            self._last_heartbeat = now
        if now - self._last_maint >= 60:
            self.maintenance()
            self._last_maint = now
        if now - self._last_purge >= 86400:
            self.purge_retention()
            self._last_purge = now
        return stats

    def run_forever(self) -> None:
        import threading
        st = self.ctx.settings
        stop_tail = threading.Event()
        start_cross_process_tailer(st.log_file, stop_tail)
        log.info("Agent running in %s mode - monitoring %s every %ss. Press Ctrl+C to stop.",
                 st.mode.value.upper(), st.mailbox if st.mode.value != "simulation" else st.sim_inbox_dir,
                 st.gmail_poll_interval_seconds)
        if self.ctx.settings.recovery_enabled and not recovery.record_process_start(self.ctx):
            log.critical("Restart-loop circuit breaker is open - worker not starting. Investigate, then run "
                         "python run.py --reset-restart-circuit")
            stop_tail.set()
            return
        try:
            while not self._stop:
                try:
                    stats = self.cycle()
                    if self._db_failures:
                        log.info("Database connection restored")
                        if self.ctx.settings.recovery_enabled and self._db_outage_started is not None:
                            try:
                                recovery.record_db_outage(self.ctx, self._db_outage_started, self._db_failures,
                                                          self._db_last_error)
                            except Exception:
                                log.exception("could not record database outage incident")
                        self._db_outage_started = None
                        self._db_failures = 0
                        self.recover()
                    if any(stats.values()):
                        log.debug("cycle: %s", stats)
                    else:
                        time.sleep(st.loop_sleep_seconds)
                except OperationalError as e:
                    self._db_failures += 1
                    if self._db_outage_started is None:
                        self._db_outage_started = utcnow()
                    self._db_last_error = f"{type(e).__name__}: {str(e)[:300]}"
                    log.error("Database unavailable (%d): %s", self._db_failures, self._db_last_error[:200])
                    delay = min(300, 5 * 2 ** min(self._db_failures, 6))
                    emit_activity("DATABASE", f"Database unavailable (retry in {delay}s)", "FAILED", level="ERROR")
                    time.sleep(delay)
                except KeyboardInterrupt:
                    break
        finally:
            stop_tail.set()
        log.info("Agent stopped.")

    def run_until_idle(self, max_cycles: int = 50) -> None:
        """Process everything currently available, then return (used by --once, demo and tests)."""
        idle = 0
        for i in range(max_cycles):
            stats = self.cycle(force_poll=True)
            if not any(stats.values()):
                idle += 1
                if idle >= 2:
                    return
            else:
                idle = 0
