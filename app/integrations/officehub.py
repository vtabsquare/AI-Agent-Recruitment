"""Send accepted internship offers to OfficeAgent360, where they become interns with the four-phase cycle.

Flow: the candidate clicks ACCEPT OFFER -> ``queue_intern_sync`` adds an ``OFFICEHUB_SYNC_INTERN`` task in the
same database transaction -> the orchestrator runs ``handle_sync_intern``, which sends one signed request to
OfficeAgent360's ``/api/integrations/onboarding/intern`` and stores the employee and intern IDs it answers with.

* Signed with OFFICEHUB_SYNC_SECRET (HMAC-SHA256 over "<unix time>.<body>"); OfficeAgent360 refuses anything
  else and anything older than five minutes.
* Safe to repeat: OfficeAgent360 keys the intern on the offer ID, so a retry returns the intern it already made.
* Network errors and 5xx answers raise, so the orchestrator retries with backoff; a 4xx answer (the request
  itself is wrong) is recorded as FAILED without retrying, and shown on the dashboard with a Retry button.
* Only what OfficeAgent360 needs is sent: name, email, phone, role, joining date, manager, location and the
  internship terms. Identity documents stay here.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import AgentTask, Application, Candidate, CandidateOfferLetter, utcnow
from app.logging_setup import emit_activity, get_logger
from app.services.workflow import audit, enqueue_task, record_event

log = get_logger("officehub_sync")

TASK_TYPE = "OFFICEHUB_SYNC_INTERN"
SYNC_PATH = "/api/integrations/onboarding/intern"
SIGNATURE_HEADER = "X-Onboarding-Signature"
TIMESTAMP_HEADER = "X-Onboarding-Timestamp"
TIMEOUT_SECONDS = 30.0
MAX_ATTEMPTS = 10
TERM_KEYS = (
    "internship_months", "internship_compensation", "training_months", "stipend",
    "probation_months", "probation_salary", "post_probation_months", "post_probation_salary",
)


class PermanentSyncError(Exception):
    """OfficeAgent360 refused the request itself; retrying the same request won't help."""


def is_enabled(ctx: AppContext) -> bool:
    st = ctx.settings
    return bool(st.officehub_sync_url) and len(st.officehub_sync_secret or "") >= 32


def sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _clean(value: Any) -> str:
    return str(value or "").strip()


def _sync_state(app: Application) -> dict[str, Any]:
    from app.agents.onboarding_workflow import get_workflow_state

    return dict(get_workflow_state(app).get("officehub_sync") or {})


def _save_sync_state(s: Session, app: Application, **fields: Any) -> dict[str, Any]:
    from app.agents.onboarding_workflow import _save_workflow_state, get_workflow_state

    wf = get_workflow_state(app)
    state = dict(wf.get("officehub_sync") or {})
    state.update(fields)
    state["updated_at"] = utcnow().strftime("%Y-%m-%d %H:%M UTC")
    wf["officehub_sync"] = state
    _save_workflow_state(s, app, wf)
    return state


def employment_type_for(s: Session, app: Application, offer: CandidateOfferLetter) -> str:
    from app.agents.policy_agreement import get_active_policy_agreement

    pa = get_active_policy_agreement(s, app.id)
    terms = dict(pa.terms_json or {}) if pa else {}
    return _clean(terms.get("employment_type")) or _clean((offer.details_json or {}).get("employment_type"))


def queue_intern_sync(ctx: AppContext, s: Session, app: Application, offer: CandidateOfferLetter,
                      *, attempt: int = 0) -> AgentTask | None:
    """Queue the sync for an accepted internship offer. Returns None (and records why) when it isn't wanted."""
    if employment_type_for(s, app, offer).lower() != "internship":
        return None
    if not is_enabled(ctx):
        _save_sync_state(s, app, status="NOT_CONFIGURED", offer_id=offer.id,
                         error="OFFICEHUB_SYNC_URL / OFFICEHUB_SYNC_SECRET are not set.")
        log.warning("OfficeAgent360 sync is not configured; offer %s was not sent", offer.id)
        return None
    key = f"officehub-intern:{offer.id}" + (f":retry{attempt}" if attempt else "")
    task = enqueue_task(s, TASK_TYPE, {"application_id": app.id, "offer_id": offer.id}, idempotency_key=key,
                        application_id=app.id, max_attempts=MAX_ATTEMPTS)
    _save_sync_state(s, app, status="QUEUED", offer_id=offer.id, task_id=task.id, error="")
    return task


def build_request(s: Session, app: Application, offer: CandidateOfferLetter) -> dict[str, Any]:
    from app.agents.policy_agreement import get_active_policy_agreement

    details = dict(offer.details_json or {})
    pa = get_active_policy_agreement(s, app.id)
    terms = dict(pa.terms_json or {}) if pa else {}
    cand = s.get(Candidate, app.candidate_id) if app.candidate_id else None
    return {
        "offer_id": offer.id,
        "application_id": app.id,
        "employment_type": _clean(terms.get("employment_type")) or _clean(details.get("employment_type")),
        "candidate": {
            "name": _clean(details.get("candidate_name")) or _clean(cand.full_name if cand else ""),
            "email": _clean(details.get("candidate_email")) or _clean(cand.email if cand else "") or _clean(app.reply_to_addr),
            "phone": _clean(cand.phone if cand else ""),
        },
        "designation": _clean(details.get("designation")) or _clean(terms.get("designation")),
        "joining_date": _clean(details.get("joining_date")),
        "reporting_manager": _clean(details.get("reporting_manager")),
        "work_location": _clean(details.get("work_location")) or _clean(terms.get("work_location")),
        "terms": {k: terms.get(k) for k in TERM_KEYS if k in terms},
    }


def send(ctx: AppContext, payload: dict[str, Any], *, client: httpx.Client | None = None) -> dict[str, Any]:
    """POST the signed request. Returns OfficeAgent360's answer; raises PermanentSyncError on a 4xx answer and
    RuntimeError (retried by the orchestrator) on network errors and 5xx answers."""
    st = ctx.settings
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    timestamp = str(int(time.time()))
    headers = {
        "Content-Type": "application/json",
        TIMESTAMP_HEADER: timestamp,
        SIGNATURE_HEADER: sign(st.officehub_sync_secret, timestamp, body),
    }
    url = st.officehub_sync_url.rstrip("/") + SYNC_PATH
    own_client = client is None
    http = client or httpx.Client(timeout=TIMEOUT_SECONDS)
    try:
        resp = http.post(url, content=body, headers=headers)
    except httpx.HTTPError as exc:
        raise RuntimeError(f"OfficeAgent360 unreachable: {type(exc).__name__}: {exc}") from exc
    finally:
        if own_client:
            http.close()
    try:
        answer = resp.json()
    except ValueError:
        answer = {}
    if resp.status_code >= 500 or resp.status_code in (408, 429):
        raise RuntimeError(f"OfficeAgent360 answered {resp.status_code}: {answer.get('error') or resp.text[:200]}")
    if resp.status_code >= 400 or not answer.get("success"):
        raise PermanentSyncError(f"OfficeAgent360 refused the intern ({resp.status_code}): "
                                 f"{answer.get('error') or resp.text[:200]}")
    return answer


def handle_sync_intern(ctx: AppContext, s: Session, task: AgentTask, *, client: httpx.Client | None = None) -> None:
    app_id = task.payload.get("application_id")
    offer_id = task.payload.get("offer_id")
    app = s.get(Application, app_id)
    offer = s.get(CandidateOfferLetter, offer_id)
    if app is None or offer is None or offer.application_id != app.id:
        raise PermanentSyncError(f"Offer {offer_id} for application {app_id} no longer exists.")
    if offer.status != "ACCEPTED":
        _save_sync_state(s, app, status="SKIPPED", error=f"Offer is {offer.status}, not ACCEPTED.")
        return
    if not is_enabled(ctx):
        raise RuntimeError("OfficeAgent360 sync is not configured (OFFICEHUB_SYNC_URL / OFFICEHUB_SYNC_SECRET).")

    try:
        answer = send(ctx, build_request(s, app, offer), client=client)
    except PermanentSyncError as exc:
        _save_sync_state(s, app, status="FAILED", error=str(exc)[:500], attempts=task.attempts)
        record_event(s, "OFFICEHUB_SYNC_FAILED", application_id=app.id, payload={"offer_id": offer.id, "error": str(exc)[:500]})
        audit(s, "officehub_sync", TASK_TYPE, "REFUSED", application_id=app.id, task_id=task.id, error=str(exc)[:500])
        emit_activity("WORKFLOW", f"OfficeAgent360 refused intern for {app.id}: {str(exc)[:120]}", "FAILED",
                      level="ERROR", app_id=app.id)
        return  # retrying the same request won't help; the dashboard offers Retry once it's fixed
    except Exception as exc:
        _save_sync_state(s, app, status="RETRYING", error=str(exc)[:500], attempts=task.attempts)
        s.commit()  # keep the status visible while the orchestrator schedules the retry
        raise

    _save_sync_state(
        s, app, status="SYNCED", error="", attempts=task.attempts,
        employee_id=answer.get("employee_id"), intern_id=answer.get("intern_id"),
        office_email_pending=bool(answer.get("office_email_pending")),
        salaries_to_enter=answer.get("salaries_to_enter") or [],
        synced_at=utcnow().strftime("%Y-%m-%d %H:%M UTC"),
    )
    record_event(s, "OFFICEHUB_INTERN_SYNCED", application_id=app.id,
                 payload={"offer_id": offer.id, "employee_id": answer.get("employee_id"), "intern_id": answer.get("intern_id")},
                 idempotency_key=f"officehub-synced:{offer.id}")
    emit_activity("WORKFLOW", f"Added to OfficeAgent360 as {answer.get('intern_id')} ({answer.get('employee_id')})",
                  "OK", app_id=app.id)


def retry(ctx: AppContext, s: Session, app: Application) -> AgentTask | None:
    """Queue a fresh sync for this application's accepted offer (dashboard Retry button)."""
    from app.agents.offer_letter import get_active_offer_letter

    offer = get_active_offer_letter(s, app.id)
    if offer is None or offer.status != "ACCEPTED":
        raise ValueError("This application has no accepted offer to sync.")
    state = _sync_state(app)
    if state.get("status") == "SYNCED":
        return None
    retries = int(state.get("retries") or 0) + 1
    task = queue_intern_sync(ctx, s, app, offer, attempt=retries)
    if task is not None:
        _save_sync_state(s, app, retries=retries)
    return task


def sync_view(s: Session, app: Application) -> dict[str, Any] | None:
    """What the recruiter dashboard shows about this application's OfficeAgent360 sync (None: nothing to show)."""
    state = _sync_state(app)
    if not state:
        return None
    status = state.get("status") or ""
    error = state.get("error") or ""
    if status in ("QUEUED", "RETRYING") and state.get("task_id"):
        task = s.get(AgentTask, state["task_id"])
        if task is not None and task.status == "DEAD":
            status, error = "FAILED", task.last_error or error
    return {
        "status": status,
        "error": error,
        "employee_id": state.get("employee_id") or "",
        "intern_id": state.get("intern_id") or "",
        "office_email_pending": bool(state.get("office_email_pending")),
        "salaries_to_enter": state.get("salaries_to_enter") or [],
        "synced_at": state.get("synced_at") or "",
        "updated_at": state.get("updated_at") or "",
        "can_retry": status in ("FAILED", "NOT_CONFIGURED"),
    }
