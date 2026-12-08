"""Thread-safe in-process live event bus for real-time SSE dashboard updates and unified status."""
from __future__ import annotations

import json
import queue
import threading
from datetime import datetime, timezone
from typing import Any, Iterator

_LOCK = threading.Lock()
_SUBSCRIBERS: list[queue.Queue[str]] = []
_RECENT_EVENTS: list[dict[str, Any]] = []
_MAX_RECENT = 40


SCHEDULING_STATUS_LABELS = {
    # application-level (Phase 2)
    "SCHEDULING_IN_PROGRESS": "Interview Scheduling",
    "INTERVIEW_SCHEDULED": "Interview Scheduled",
    "SCHEDULING_ON_HOLD": "Scheduling On Hold",
    # scheduling-request level
    "SCHEDULING_REQUIRED": "Scheduling Required",
    "SCHEDULING_REQUEST_CREATED": "Scheduling Request Created",
    "ADMIN_AVAILABILITY_REQUESTED": "Awaiting Admin Availability",
    "AWAITING_ADMIN_AVAILABILITY": "Awaiting Admin Availability",
    "ADMIN_REMINDER_PENDING": "Admin Reminded",
    "ADMIN_AVAILABILITY_RECEIVED": "Admin Availability Received",
    "ADMIN_APPROVAL_PENDING": "Admin Confirmation Pending",
    "ADMIN_SLOTS_APPROVED": "Admin Slots Approved",
    "ADMIN_SLOTS_DECLINED": "Admin Declined Dates",
    "ADMIN_UNAVAILABLE": "Admin Unavailable",
    "CANDIDATE_SLOTS_SENT": "Slots Sent to Candidate",
    "AWAITING_CANDIDATE_RESPONSE": "Awaiting Candidate Response",
    "CANDIDATE_ACCEPTED": "Candidate Accepted Slot",
    "CANDIDATE_RESCHEDULE_REQUESTED": "Candidate Requested Reschedule",
    "CANDIDATE_REJECTED": "Candidate Declined Slots",
    "CANDIDATE_WITHDRAWN": "Candidate Withdrew",
    "RESCHEDULE_PREFERENCE_CAPTURED": "Reschedule Preference Captured",
    "RESCHEDULE_ADMIN_AVAILABILITY_REQUESTED": "Reschedule: Awaiting Admin",
    "RESCHEDULE_ADMIN_APPROVAL_PENDING": "Reschedule: Admin Confirmation Pending",
    "REVISED_SLOTS_SENT": "Revised Slots Sent",
    "BOOKING_IN_PROGRESS": "Booking In Progress",
    "BOOKING_RETRY_PENDING": "Booking Retry Pending",
    "MEET_LINK_PENDING": "Meet Link Pending",
    "INVITATION_PENDING": "Sending Invitations",
    "NO_RESPONSE_ESCALATED": "No Response - Escalated",
    "SCHEDULING_CLOSED": "Scheduling Closed",
    "SCHEDULING_FAILED": "Scheduling Failed",
}


def unified_status(state: str, role_screening: dict | None = None) -> str:
    """Single source of truth for human-readable candidate status across terminal, dashboard, and logs."""
    if state in SCHEDULING_STATUS_LABELS:
        return SCHEDULING_STATUS_LABELS[state]
    if state == "SHORTLISTED_AWAITING_SCHEDULING":
        return "Approved – Next Stage"
    if state == "SHORTLIST_APPROVED":
        return "Approved"
    if state in ("REJECTED", "REJECTION_APPROVED"):
        return "Rejected"
    if state == "APPROVAL_PENDING":
        return "Pending Approval"
    if state in ("JOB_MATCH_REVIEW", "IDENTITY_REVIEW", "PROCESSING_FAILED"):
        return "Manual Review Required"
    if state in ("SCREENING_IN_PROGRESS", "PROFILE_EXTRACTION_PENDING", "DOCUMENTS_PENDING", "JOB_MATCH_PENDING"):
        return "Processing"
    if role_screening and role_screening.get("screening_status"):
        return str(role_screening["screening_status"])
    return state


def publish_status(
    *,
    stage: str,
    message: str,
    level: str = "INFO",
    application_id: str | None = None,
    candidate_name: str | None = None,
    status: str | None = None,
    score: float | None = None,
    duration_ms: int | None = None,
) -> None:
    payload = {
        "ts": datetime.now(timezone.utc).strftime("%H:%M:%S"),
        "stage": stage,
        "message": message,
        "level": level,
        "application_id": application_id or "",
        "candidate_name": candidate_name or "",
        "status": status or "",
        "score": score,
        "duration_ms": duration_ms,
    }
    encoded = json.dumps(payload, ensure_ascii=False)
    with _LOCK:
        _RECENT_EVENTS.append(payload)
        if len(_RECENT_EVENTS) > _MAX_RECENT:
            del _RECENT_EVENTS[: len(_RECENT_EVENTS) - _MAX_RECENT]
        dead: list[queue.Queue[str]] = []
        for q in _SUBSCRIBERS:
            try:
                q.put_nowait(encoded)
            except queue.Full:
                dead.append(q)
        for q in dead:
            if q in _SUBSCRIBERS:
                _SUBSCRIBERS.remove(q)


def recent_events(limit: int = 15) -> list[dict[str, Any]]:
    with _LOCK:
        return list(_RECENT_EVENTS[-limit:])


def subscribe_stream() -> Iterator[str]:
    q: queue.Queue[str] = queue.Queue(maxsize=100)
    with _LOCK:
        _SUBSCRIBERS.append(q)
    try:
        while True:
            try:
                data = q.get(timeout=15.0)
                yield f"data: {data}\n\n"
            except queue.Empty:
                yield ": keepalive\n\n"
    finally:
        with _LOCK:
            if q in _SUBSCRIBERS:
                _SUBSCRIBERS.remove(q)
