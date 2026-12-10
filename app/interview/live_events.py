"""In-process real-time pub/sub hub for the live Jitsi interview (Candidate, Recruiter Screen 1 & 2).

Events are published only AFTER the state change has been committed to the database. Each session keeps
a short ring buffer so a reconnecting SSE client (``Last-Event-ID``) receives what it missed; clients
also re-hydrate from ``/live/state`` on load, so the database stays the source of truth.

Audience filtering keeps recruiter-only data (scores, reference answers, audit trail) away from the
candidate stream.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import queue
import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any, AsyncIterator

CANDIDATE = "candidate"
RECRUITER = "recruiter"

# which audiences receive each event type
EVENT_AUDIENCE: dict[str, set[str]] = {
    "MEETING_STATUS_CHANGED": {CANDIDATE, RECRUITER},
    "QUESTION_LAUNCHED": {CANDIDATE, RECRUITER},
    "ANSWER_RECEIVED": {CANDIDATE},  # candidate-side acknowledgement only (no score)
    "ANSWER_SUBMITTED": {RECRUITER},
    "ANSWER_EVALUATED": {RECRUITER},
    "ANSWER_REVIEWED": {RECRUITER},
    "QUESTION_CHECKED": {RECRUITER},
    "QUESTION_ADDED": {RECRUITER},  # recruiter custom question (carries the expected answer: never to candidate)
    "PROCTOR_ALERT": {RECRUITER},
    "PROCTOR_WARNING": {CANDIDATE},
    "HAND_RAISED": {CANDIDATE, RECRUITER},
    "PARTICIPANT_PRESENCE": {RECRUITER},
    "AUDIT_EVENT": {RECRUITER},
    "REPORT_READY": {RECRUITER},
}


class SessionEventBroker:
    def __init__(self, replay_size: int = 300):
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._subs: dict[str, list[tuple[str, queue.Queue[dict]]]] = {}
        self._replay: dict[str, deque[dict]] = {}
        self._replay_size = replay_size

    def publish(self, session_id: str, event: str, data: dict[str, Any] | None = None) -> dict:
        msg = {
            "id": next(self._ids),
            "event": event,
            "session_id": session_id,
            "data": data or {},
            "ts": datetime.now(timezone.utc).isoformat(),
            "audience": sorted(EVENT_AUDIENCE.get(event, {RECRUITER})),
        }
        with self._lock:
            self._replay.setdefault(session_id, deque(maxlen=self._replay_size)).append(msg)
            subs = list(self._subs.get(session_id, []))
        for role, q in subs:
            if role in msg["audience"]:
                try:
                    q.put_nowait(msg)
                except queue.Full:  # pragma: no cover - slow consumer; it will re-hydrate
                    pass
        return msg

    def subscribe(self, session_id: str, role: str, last_event_id: int | None = None) -> queue.Queue[dict]:
        q: queue.Queue[dict] = queue.Queue(maxsize=1000)
        with self._lock:
            self._subs.setdefault(session_id, []).append((role, q))
            backlog = list(self._replay.get(session_id, [])) if last_event_id is not None else []
        for msg in backlog:
            if msg["id"] > (last_event_id or 0) and role in msg["audience"]:
                q.put_nowait(msg)
        return q

    def unsubscribe(self, session_id: str, q: queue.Queue[dict]) -> None:
        with self._lock:
            lst = self._subs.get(session_id, [])
            self._subs[session_id] = [(r, x) for r, x in lst if x is not q]
            if not self._subs[session_id]:
                self._subs.pop(session_id, None)

    def recent(self, session_id: str, role: str) -> list[dict]:
        with self._lock:
            return [m for m in self._replay.get(session_id, []) if role in m["audience"]]

    def subscriber_count(self, session_id: str) -> int:
        with self._lock:
            return len(self._subs.get(session_id, []))


BROKER = SessionEventBroker()


def format_sse(msg: dict) -> str:
    return f"id: {msg['id']}\nevent: {msg['event']}\ndata: {json.dumps(msg, default=str)}\n\n"


async def sse_stream(
    session_id: str,
    role: str,
    *,
    last_event_id: int | None = None,
    is_disconnected=None,
    broker: SessionEventBroker | None = None,
    heartbeat_seconds: float = 15.0,
    max_seconds: float | None = None,
) -> AsyncIterator[str]:
    """Async SSE generator (non-blocking: polls the subscriber queue every 100 ms)."""
    b = broker or BROKER
    q = b.subscribe(session_id, role, last_event_id)
    loop = asyncio.get_running_loop()
    started = last_beat = loop.time()
    try:
        yield "retry: 2000\n\n"
        while True:
            sent = False
            while True:
                try:
                    msg = q.get_nowait()
                except queue.Empty:
                    break
                sent = True
                yield format_sse(msg)
            now = loop.time()
            if not sent and now - last_beat >= heartbeat_seconds:
                last_beat = now
                yield ": keep-alive\n\n"
            if max_seconds is not None and now - started >= max_seconds:
                return
            if is_disconnected is not None and await is_disconnected():
                return
            await asyncio.sleep(0.1)
    finally:
        b.unsubscribe(session_id, q)
