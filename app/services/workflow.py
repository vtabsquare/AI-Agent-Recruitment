"""Central, deterministic workflow services.

* `transition()` is the ONLY function allowed to change an application's state.
* `record_event()` writes the durable audit/event history.
* `enqueue_task()` adds idempotent background work to the durable queue.
"""
from __future__ import annotations

import random
from datetime import timedelta
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.db.models import AgentExecutionLog, AgentTask, Application, WorkflowEvent, utcnow
from app.domain.states import AppState, is_allowed
from app.logging_setup import correlation_id_var, get_logger

log = get_logger("workflow")


class InvalidTransition(Exception):
    pass


class ConcurrentModification(Exception):
    pass


def record_event(
    s: Session,
    event_type: str,
    *,
    application: Application | None = None,
    application_id: str | None = None,
    from_state: str | None = None,
    to_state: str | None = None,
    source: str = "SYSTEM",
    source_message_id: str | None = None,
    actor: str = "agent",
    payload: dict[str, Any] | None = None,
    idempotency_key: str | None = None,
) -> WorkflowEvent | None:
    if idempotency_key and s.scalar(select(WorkflowEvent.id).where(WorkflowEvent.idempotency_key == idempotency_key)):
        return None
    ev = WorkflowEvent(
        event_type=event_type,
        application_id=application.id if application else application_id,
        candidate_id=application.candidate_id if application else None,
        job_id=application.job_id if application else None,
        from_state=from_state,
        to_state=to_state,
        source=source,
        source_message_id=source_message_id,
        actor=actor,
        payload=payload or {},
        correlation_id=correlation_id_var.get() if correlation_id_var.get() != "-" else "",
        idempotency_key=idempotency_key,
    )
    s.add(ev)
    s.flush()
    return ev


def transition(
    s: Session,
    app: Application,
    target: AppState,
    *,
    reason: str,
    actor: str = "agent",
    event_type: str | None = None,
    source: str = "SYSTEM",
    source_message_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    current = AppState(app.state)
    if current == target:
        return
    if not is_allowed(current, target):
        raise InvalidTransition(f"{app.id}: {current.value} -> {target.value} is not an allowed transition")
    res = s.execute(
        update(Application)
        .where(Application.id == app.id, Application.version == app.version, Application.state == current.value)
        .values(state=target.value, version=app.version + 1, updated_at=utcnow())
    )
    if res.rowcount != 1:
        raise ConcurrentModification(f"{app.id} was modified concurrently (expected v{app.version}, {current.value})")
    s.refresh(app)
    body = {"reason": reason, **(payload or {})}
    record_event(s, event_type or "STATE_CHANGED", application=app, from_state=current.value, to_state=target.value,
                 source=source, source_message_id=source_message_id, actor=actor, payload=body)
    log.info("State %s -> %s (%s)", current.value, target.value, reason)


def enqueue_task(
    s: Session,
    task_type: str,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    application_id: str | None = None,
    delay_seconds: float = 0,
    max_attempts: int = 5,
) -> AgentTask:
    existing = s.scalar(select(AgentTask).where(AgentTask.idempotency_key == idempotency_key))
    if existing:
        return existing
    t = AgentTask(
        task_type=task_type,
        payload=payload,
        idempotency_key=idempotency_key,
        application_id=application_id,
        next_run_at=utcnow() + timedelta(seconds=delay_seconds),
        max_attempts=max_attempts,
        correlation_id=correlation_id_var.get() if correlation_id_var.get() != "-" else "",
    )
    s.add(t)
    s.flush()
    return t


def backoff_seconds(attempt: int, base: float = 15.0, cap: float = 3600.0) -> float:
    """Bounded exponential backoff with full jitter."""
    exp = min(cap, base * (2 ** max(0, attempt - 1)))
    return random.uniform(exp / 2, exp)


def audit(s: Session, agent: str, action: str, status: str = "OK", *, application_id: str | None = None,
          task_id: int | None = None, duration_ms: int | None = None, detail: dict | None = None,
          error: str | None = None) -> None:
    s.add(AgentExecutionLog(
        agent=agent, action=action, status=status, application_id=application_id, task_id=task_id,
        duration_ms=duration_ms, detail=detail or {}, error=(error or None) and error[:2000],
        correlation_id=correlation_id_var.get() if correlation_id_var.get() != "-" else "",
    ))
