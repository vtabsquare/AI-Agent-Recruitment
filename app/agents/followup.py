"""Phase 4 - Follow-up Agent (onboarding invitation, response tracking, EXACTLY ONE reminder).

Business rules enforced in code AND in the database:
* No invitation without an explicit, authorized admin approval (``AdminDecision`` APPROVE_ONBOARDING).
* Only admin-approved details are ever sent; nothing is invented.
* The single reminder is due ``ONBOARDING_REMINDER_HOURS`` (48h) after the invitation's ``EmailOutbox.sent_at``.
  ``onboarding_requests.reminder_count`` has CHECK (reminder_count IN (0, 1)) and ``onboarding_reminders`` is UNIQUE per
  request, so a second automated reminder is impossible even under duplicate task delivery or concurrent workers.
* No reply after the reminder -> admin notified, request NO_RESPONSE_ESCALATED, no further reminders.
* A delivery failure/bounce is never treated as candidate silence.
"""
from __future__ import annotations

import re
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.agents.p4_common import link, log, notify_admins, p4_event, p4_token
from app.context import AppContext
from app.db.models import (
    AdminDecision, AgentTask, Application, Candidate, EmailMessage, EmailOutbox, EvaluationRun, OnboardingReminder,
    OnboardingRequest, OnboardingResponse, new_id, utcnow,
)
from app.domain.phase4_states import ONB_ADMIN_SIDE, ONB_TERMINAL, ONB_WAITING, OnboardingState as O
from app.domain.states import AppState, is_allowed
from app.services.approvals import split_reply
from app.services.workflow import enqueue_task, transition

INVITE_HOOK, REMINDER_HOOK, REPLY_HOOK = "P4_ONB_SENT", "P4_ONB_REMINDER_SENT", "P4_ONB_REPLY"
BOUNCE_SENDERS = ("mailer-daemon@", "postmaster@")


# --------------------------------------------------------------------------- helpers
def set_onb_state(s: Session, onb: OnboardingRequest, target: O, *, reason: str = "", actor: str = "followup_agent",
                  event: str | None = None) -> None:
    cur = onb.state
    if cur == target.value:
        return
    onb.state = target.value
    onb.updated_at = utcnow()
    p4_event(s, event or "ONBOARDING_STATE_CHANGED", application_id=onb.application_id, actor=actor,
             agent="followup_agent",
             payload={"onboarding_request_id": onb.id, "from": cur, "to": target.value, "reason": reason[:300]},
             message=f"Onboarding {onb.id}: {cur} -> {target.value}")


def open_requests(s: Session, application_id: str) -> list[OnboardingRequest]:
    return list(s.scalars(select(OnboardingRequest).where(
        OnboardingRequest.application_id == application_id,
        OnboardingRequest.state.not_in([x.value for x in ONB_TERMINAL]))).all())


def _details_vars(onb: OnboardingRequest, s: Session) -> dict:
    d = onb.approved_details or {}
    app = s.get(Application, onb.application_id)
    cand = s.get(Candidate, app.candidate_id) if app and app.candidate_id else None
    from app.agents.communication import safe_name
    docs = [x.strip(" -") for x in re.split(r"[;\n]", d.get("required_documents", "")) if x.strip(" -")]
    return {
        "candidate_name": safe_name(cand.full_name if cand else None), "onboarding_ref": onb.id,
        "role_title": d.get("role_title", ""), "start_date": d.get("start_date", ""),
        "work_location": d.get("work_location", ""), "reporting_contact": d.get("reporting_contact", ""),
        "required_documents": "\n".join(f"  - {x}" for x in docs) or "  - (none)",
        "onboarding_instructions": d.get("onboarding_instructions", ""),
        "document_submission_method": d.get("document_submission_method", ""),
        "contact_email": d.get("contact_email", ""),
        "deadline_line": (f"  Please respond by       : {d['response_deadline']}\n" if d.get("response_deadline") else ""),
    }


def _admin_links(ctx: AppContext, onb: OnboardingRequest, admin: str) -> str:
    exp = utcnow() + timedelta(hours=ctx.settings.evaluation_decision_expiry_hours)
    rev = p4_token(ctx, "ONB", onb.id, onb.application_id, admin, "REVISE", onb.details_version, exp)
    rvk = p4_token(ctx, "ONB", onb.id, onb.application_id, admin, "REVOKE", onb.details_version, exp)
    return (f"Approve revised onboarding details (fresh approval): {link(ctx, '/phase4/onboarding/action', rev)}\n"
            f"Revoke / close this onboarding request: {link(ctx, '/phase4/onboarding/action', rvk)}")


def _notify(s: Session, ctx: AppContext, onb: OnboardingRequest, title: str, body: str, key: str,
            with_links: bool = False) -> None:
    app = s.get(Application, onb.application_id)
    full = (f"Application: {onb.application_id}\nOnboarding request: {onb.id} (details v{onb.details_version})\n"
            f"Current state: {onb.state}\n\n{body}")
    if with_links:
        full += "\n\n" + _admin_links(ctx, onb, onb.approved_by)
    notify_admins(s, ctx, title=f"{title} - {onb.application_id}", body=full, key=f"onb:{onb.id}:{key}",
                  application=app)


# --------------------------------------------------------------------------- creation + invitation
def create_onboarding_request(s: Session, ctx: AppContext, app: Application, approved_details: dict,
                              admin_decision: AdminDecision, run: EvaluationRun, *,
                              supersedes: OnboardingRequest | None = None) -> OnboardingRequest:
    onb = OnboardingRequest(
        id=new_id("ONB"), application_id=app.id, candidate_id=app.candidate_id, admin_decision_id=admin_decision.id,
        evaluation_run_id=run.id, report_version=admin_decision.report_version,
        details_version=(supersedes.details_version + 1) if supersedes else 1,
        supersedes_id=supersedes.id if supersedes else None, approved_details=dict(approved_details),
        approved_by=admin_decision.approver, candidate_email=(app.reply_to_addr or "").lower(),
        response_deadline=approved_details.get("response_deadline"), state=O.ONBOARDING_APPROVED.value)
    s.add(onb)
    s.flush()
    p4_event(s, "ONBOARDING_INVITATION_REQUESTED", application_id=app.id, actor=admin_decision.approver,
             agent="followup_agent", payload={"onboarding_request_id": onb.id, "admin_decision_id": admin_decision.id,
                                             "details_version": onb.details_version})
    enqueue_task(s, "SEND_ONBOARDING_INVITATION", {"onboarding_request_id": onb.id},
                 idempotency_key=f"p4-onb-invite:{onb.id}", application_id=app.id)
    return onb


def handle_send_invitation(ctx: AppContext, s: Session, task: AgentTask) -> None:
    send_onboarding_invitation(s, ctx, task.payload["onboarding_request_id"])


def send_onboarding_invitation(s: Session, ctx: AppContext, onboarding_request_id: str) -> EmailOutbox | None:
    from app.agents.communication import enqueue_email
    from app.agents.evaluation import validate_onboarding_details
    onb = s.get(OnboardingRequest, onboarding_request_id)
    if onb is None or onb.state != O.ONBOARDING_APPROVED.value:
        return None  # revoked / already queued / closed: never resend
    app = s.get(Application, onb.application_id)
    dec = s.get(AdminDecision, onb.admin_decision_id)
    block = None
    if not ctx.settings.onboarding_enabled:
        block = "ONBOARDING_ENABLED=false"
    elif dec is None or dec.decision != "APPROVE_ONBOARDING" or dec.approver not in ctx.settings.approver_allowlist:
        block = "no valid authorized admin approval"
    elif app is None or app.state in (AppState.WITHDRAWN.value, AppState.CLOSED.value, AppState.REJECTED.value):
        block = f"application is {app.state if app else 'missing'}"
    elif not onb.candidate_email or "@" not in onb.candidate_email or onb.candidate_email != (app.reply_to_addr or "").lower():
        block = "candidate contact address could not be validated"
    else:
        newer = s.scalar(select(AdminDecision).where(AdminDecision.application_id == app.id,
                                                     AdminDecision.decided_at > dec.decided_at,
                                                     AdminDecision.decision != "APPROVE_ONBOARDING"))
        if newer is not None:
            block = f"superseded by newer admin decision {newer.id} ({newer.decision})"
        _, missing = validate_onboarding_details(ctx, onb.approved_details)
        if missing:
            block = block or f"approved details incomplete: {missing}"
    if block:
        onb.closed_reason = block
        set_onb_state(s, onb, O.ONBOARDING_CLOSED, reason=block)
        _notify(s, ctx, onb, "Onboarding invitation NOT sent", f"The invitation was not sent: {block}.", "blocked")
        return None
    row = enqueue_email(s, ctx, template_key="p4_onboarding_invitation", to_addr=onb.candidate_email,
                        variables=_details_vars(onb, s), idempotency_key=f"p4-onb-invite:{onb.id}",
                        category="CANDIDATE_ONBOARDING", application=app, on_sent_action=f"{INVITE_HOOK}:{onb.id}")
    if row is None:
        set_onb_state(s, onb, O.ONBOARDING_EMAIL_FAILED, reason="invitation could not be queued")
        return None
    onb.outbox_id, onb.template_key, onb.template_version = row.id, row.template_key, row.template_version
    set_onb_state(s, onb, O.ONBOARDING_EMAIL_PENDING, reason=f"queued {row.id}")
    return row


def _sent_thread(s: Session, row: EmailOutbox) -> str | None:
    em = s.scalar(select(EmailMessage).where(EmailMessage.rfc822_message_id == row.rfc822_message_id,
                                             EmailMessage.direction == "OUT"))
    return (em.thread_id if em else None) or row.thread_id


def _pre_send_invite(s: Session, ctx: AppContext, row: EmailOutbox) -> str | None:
    onb = s.get(OnboardingRequest, row.on_sent_action.split(":", 1)[1])
    if onb is None or onb.state != O.ONBOARDING_EMAIL_PENDING.value:
        return f"onboarding request is {onb.state if onb else 'missing'} (approval revoked or superseded)"
    return None


def _on_invite_sent(s: Session, ctx: AppContext, row: EmailOutbox) -> None:
    onb = s.get(OnboardingRequest, row.on_sent_action.split(":", 1)[1])
    if onb is None or onb.sent_at is not None:
        return
    onb.sent_at = row.sent_at or utcnow()
    onb.message_id, onb.provider_message_id = row.rfc822_message_id, row.provider_message_id
    onb.thread_id = _sent_thread(s, row)
    set_onb_state(s, onb, O.ONBOARDING_EMAIL_SENT, reason="delivered to provider", event="ONBOARDING_INVITATION_SENT")
    set_onb_state(s, onb, O.AWAITING_CANDIDATE_RESPONSE, reason="response timer started at EmailOutbox.sent_at")
    schedule_single_onboarding_reminder(s, ctx, onb.id, onb.sent_at + timedelta(hours=ctx.settings.onboarding_reminder_hours))


def schedule_single_onboarding_reminder(s: Session, ctx: AppContext, onboarding_request_id: str, due_at
                                        ) -> OnboardingReminder | None:
    onb = s.get(OnboardingRequest, onboarding_request_id)
    if onb is None:
        return None
    existing = s.scalar(select(OnboardingReminder).where(OnboardingReminder.onboarding_request_id == onb.id))
    if existing is not None:
        return existing  # one reminder row per request, ever
    rem = OnboardingReminder(onboarding_request_id=onb.id, application_id=onb.application_id,
                             idempotency_key=f"p4-onb-reminder:{onb.id}", due_at=due_at, status="SCHEDULED")
    s.add(rem)
    onb.reminder_due_at = due_at
    s.flush()
    set_onb_state(s, onb, O.REMINDER_SCHEDULED, reason=f"single reminder due {due_at:%Y-%m-%d %H:%M} UTC")
    return rem


def cancel_reminder(s: Session, onb: OnboardingRequest, reason: str) -> None:
    s.execute(update(OnboardingReminder).where(OnboardingReminder.onboarding_request_id == onb.id,
                                               OnboardingReminder.status.in_(["SCHEDULED", "SENDING"]))
              .values(status="CANCELLED", cancelled_reason=reason[:300]))
    # a queued-but-unsent reminder email is cancelled too
    s.execute(update(EmailOutbox).where(EmailOutbox.idempotency_key == f"p4-onb-reminder:{onb.id}",
                                        EmailOutbox.status == "PENDING")
              .values(status="CANCELLED", last_error=reason[:300]))


def send_onboarding_reminder(s: Session, ctx: AppContext, onboarding_request_id: str) -> EmailOutbox | None:
    """Send THE reminder. Atomic claims + DB constraints make a second reminder impossible."""
    from app.agents.communication import enqueue_email
    onb = s.get(OnboardingRequest, onboarding_request_id)
    if onb is None or onb.state not in {x.value for x in ONB_WAITING} or onb.last_response_at is not None:
        return None
    claimed = s.execute(update(OnboardingReminder).where(
        OnboardingReminder.onboarding_request_id == onb.id, OnboardingReminder.status == "SCHEDULED")
        .values(status="SENDING")).rowcount
    if claimed != 1:
        return None
    bumped = s.execute(update(OnboardingRequest).where(OnboardingRequest.id == onb.id,
                                                       OnboardingRequest.reminder_count == 0)
                       .values(reminder_count=OnboardingRequest.reminder_count + 1)).rowcount
    if bumped != 1:
        log.error("Onboarding %s: reminder_count already 1 - second reminder refused", onb.id)
        return None
    s.refresh(onb)
    app = s.get(Application, onb.application_id)
    p4_event(s, "ONBOARDING_REMINDER_DUE", application_id=onb.application_id, agent="followup_agent",
             payload={"onboarding_request_id": onb.id}, idempotency_key=f"p4-onb-rem-due:{onb.id}")
    row = enqueue_email(s, ctx, template_key="p4_onboarding_reminder", to_addr=onb.candidate_email,
                        variables=_details_vars(onb, s), idempotency_key=f"p4-onb-reminder:{onb.id}",
                        category="CANDIDATE_ONBOARDING", application=app, on_sent_action=f"{REMINDER_HOOK}:{onb.id}")
    rem = s.scalar(select(OnboardingReminder).where(OnboardingReminder.onboarding_request_id == onb.id))
    if row is not None:
        rem.outbox_id = row.id
    return row


def _pre_send_reminder(s: Session, ctx: AppContext, row: EmailOutbox) -> str | None:
    onb = s.get(OnboardingRequest, row.on_sent_action.split(":", 1)[1])
    if onb is None or onb.last_response_at is not None or onb.state not in {x.value for x in ONB_WAITING}:
        if onb is not None:
            cancel_reminder(s, onb, "candidate responded / request closed before the reminder was sent")
        return "candidate already responded or onboarding request closed"
    return None


def _on_reminder_sent(s: Session, ctx: AppContext, row: EmailOutbox) -> None:
    onb = s.get(OnboardingRequest, row.on_sent_action.split(":", 1)[1])
    rem = s.scalar(select(OnboardingReminder).where(OnboardingReminder.onboarding_request_id == onb.id)) if onb else None
    if onb is None or rem is None or rem.status == "SENT":
        return
    rem.status, rem.sent_at, rem.message_id, rem.outbox_id = "SENT", row.sent_at or utcnow(), row.rfc822_message_id, row.id
    onb.reminder_sent_at = rem.sent_at
    onb.final_escalation_due_at = rem.sent_at + timedelta(hours=ctx.settings.onboarding_final_wait_hours)
    set_onb_state(s, onb, O.REMINDER_SENT, reason="single reminder delivered", event="ONBOARDING_REMINDER_SENT")


def notify_admin_no_onboarding_response(s: Session, ctx: AppContext, onboarding_request_id: str) -> None:
    onb = s.get(OnboardingRequest, onboarding_request_id)
    if onb is None or onb.state != O.REMINDER_SENT.value or onb.last_response_at is not None:
        return
    set_onb_state(s, onb, O.NO_RESPONSE_ESCALATED, reason="no response after the single reminder",
                  event="ONBOARDING_NO_RESPONSE_ESCALATED")
    _notify(s, ctx, onb, "Candidate has not responded to onboarding",
            f"The onboarding invitation was sent {onb.sent_at:%Y-%m-%d %H:%M} UTC and the single automated reminder "
            f"{onb.reminder_sent_at:%Y-%m-%d %H:%M} UTC. No response has been received. No further reminders will be "
            "sent automatically - please decide how to proceed.", "no-response", with_links=True)


def followup_maintenance(ctx: AppContext, now=None) -> dict:  # noqa: ANN001
    now = now or utcnow()
    stats = {"reminders": 0, "escalations": 0}
    with ctx.db.session() as s:
        due = s.scalars(select(OnboardingReminder.onboarding_request_id).where(
            OnboardingReminder.status == "SCHEDULED", OnboardingReminder.due_at <= now)).all()
    for onb_id in due:
        with ctx.db.session() as s:
            if send_onboarding_reminder(s, ctx, onb_id) is not None:
                stats["reminders"] += 1
    with ctx.db.session() as s:
        late = s.scalars(select(OnboardingRequest.id).where(
            OnboardingRequest.state == O.REMINDER_SENT.value, OnboardingRequest.final_escalation_due_at <= now)).all()
    for onb_id in late:
        with ctx.db.session() as s:
            notify_admin_no_onboarding_response(s, ctx, onb_id)
            stats["escalations"] += 1
    return stats


# --------------------------------------------------------------------------- delivery failure / bounce
def _on_dead(s: Session, ctx: AppContext, row: EmailOutbox, permanent: bool) -> None:
    prefix, _, onb_id = (row.on_sent_action or "").partition(":")
    if prefix not in (INVITE_HOOK, REMINDER_HOOK):
        return
    onb = s.get(OnboardingRequest, onb_id)
    if onb is None:
        return
    mark_delivery_failed(s, ctx, onb, f"{'invitation' if prefix == INVITE_HOOK else 'reminder'} delivery failed: "
                                      f"{(row.last_error or '')[:200]}")


def mark_delivery_failed(s: Session, ctx: AppContext, onb: OnboardingRequest, why: str) -> None:
    if onb.state in {x.value for x in ONB_TERMINAL} or onb.state == O.ONBOARDING_EMAIL_FAILED.value:
        return
    cancel_reminder(s, onb, "delivery failed - not treated as candidate silence")
    s.execute(update(OnboardingReminder).where(OnboardingReminder.onboarding_request_id == onb.id,
                                               OnboardingReminder.status == "SENDING").values(status="FAILED"))
    set_onb_state(s, onb, O.ONBOARDING_EMAIL_FAILED, reason=why)
    _notify(s, ctx, onb, "Onboarding email delivery failed",
            f"{why}\n\nThis is a delivery problem, not candidate silence. No reminder will be sent; please verify "
            "the candidate's contact details and decide how to proceed.", "delivery-failed", with_links=True)


# --------------------------------------------------------------------------- candidate replies
ACCEPT_RE = re.compile(r"\b(i\s+(hereby\s+)?accept|accept(ed|ing)?\s+(the\s+)?(offer|invitation|onboarding)|"
                       r"happy\s+to\s+(accept|proceed|join)|i\s+(would\s+like|want|wish)\s+to\s+proceed|"
                       r"(yes|yep|sure),?\s+(i\s+)?(accept|will\s+join|would\s+like\s+to\s+proceed|confirm)|"
                       r"i\s+confirm\s+(my\s+)?(acceptance|joining|participation)|count\s+me\s+in|looking\s+forward\s+to\s+joining)\b", re.I)
DECLINE_RE = re.compile(r"\b(i\s+(must\s+|have\s+to\s+|will\s+have\s+to\s+)?(respectfully\s+|politely\s+)?decline|"
                        r"declin(e|ing)\s+(the\s+)?(offer|invitation|onboarding)|not\s+(be\s+)?(able|going)\s+to\s+(accept|join|proceed)|"
                        r"do\s+not\s+wish\s+to\s+proceed|don'?t\s+want\s+to\s+proceed|accepted\s+(another|a\s+different)\s+(offer|role|position)|"
                        r"won'?t\s+be\s+(joining|accepting))\b", re.I)
WITHDRAW_RE = re.compile(r"\b(withdraw(ing)?\s+(my\s+)?(application|candidacy|candidature)|"
                         r"no\s+longer\s+interested|please\s+remove\s+(me|my\s+application))\b", re.I)
CHANGE_RE = re.compile(r"\b(postpone|push\s+back|later\s+start|change\s+(the\s+|my\s+)?(start\s+date|location|terms)|"
                       r"different\s+start\s+date|start\s+(on|from)\s+.{0,30}instead|reschedule\s+(my\s+)?(start|joining)|"
                       r"negotiat\w*|counter[-\s]?offer|(higher|increase\s+(in\s+)?the|revise\s+the)\s+(salary|compensation|ctc|package)|"
                       r"(can|could)\s+i\s+(start|join)\s+(later|on|from|in)|work\s+remotely\s+instead|relocat\w+\s+(support|assistance))\b", re.I)
QUESTION_RE = re.compile(r"\?|\b(what|when|where|which|who|how|is\s+there|are\s+there|could\s+you\s+(tell|clarify|confirm)|"
                         r"can\s+you\s+(tell|clarify|confirm|share)|wondering|clarif(y|ication))\b", re.I)
AMBIG_ACCEPT_RE = re.compile(r"\b(sounds\s+(good|great)|ok(ay)?|fine|noted|thanks?|thank\s+you|probably|maybe|i\s+think\s+so|"
                             r"will\s+(let\s+you\s+know|get\s+back)|let\s+me\s+(think|check))\b", re.I)
TOPICS = {
    "start_date": re.compile(r"\b(start(ing)?\s+date|when\s+(do|would|will|should)\s+i\s+(start|join)|joining\s+date|first\s+day|date\s+of\s+joining)\b", re.I),
    "work_location": re.compile(r"\b(location|office|where\s+(will|would|do)\s+i\s+(work|be\s+based)|remote|hybrid|on-?site|work\s+from\s+home)\b", re.I),
    "reporting_contact": re.compile(r"\b(report(ing)?\s+(to|manager|contact)|manager|who\s+will\s+i\s+report)\b", re.I),
    "required_documents": re.compile(r"\b(documents?|paperwork|certificates?|id\s+proof|what\s+(do\s+)?i\s+need\s+to\s+(bring|submit))\b", re.I),
    "document_submission_method": re.compile(r"\b(how\s+(do|should|can)\s+i\s+(submit|send|upload)|submission|upload|portal)\b", re.I),
    "response_deadline": re.compile(r"\b(deadline|respond\s+by|how\s+long\s+do\s+i\s+have|by\s+when)\b", re.I),
    "contact_email": re.compile(r"\b(contact|who\s+(can|should)\s+i\s+(ask|email|contact)|hr\s+email)\b", re.I),
    "onboarding_instructions": re.compile(r"\b(next\s+steps?|process|what\s+happens\s+next|instructions?)\b", re.I),
}
# Topics that are NEVER answered automatically unless explicitly approved (and they never are, by design).
UNAPPROVED_TOPIC_RE = re.compile(r"\b(salary|salaries|pay|ctc|compensation|package|bonus|benefits?|insurance|leave|"
                                 r"holidays?|pf|provident|stock|esop|equity|notice\s+period|contract|probation|"
                                 r"relocation|allowance|perks?|working\s+hours|overtime|visa)\b", re.I)
TOPIC_LABEL = {"start_date": "Proposed start date", "work_location": "Work location",
               "reporting_contact": "Reporting contact", "required_documents": "Required documents",
               "document_submission_method": "How to submit documents", "response_deadline": "Response deadline",
               "contact_email": "Contact for questions", "onboarding_instructions": "Next steps"}


def classify_onboarding_reply(text: str) -> tuple[str, float, list[str]]:
    """Deterministic, conservative classification. A question is never treated as acceptance."""
    t = text.strip()
    if not t:
        return "AMBIGUOUS_RESPONSE", 0.3, ["empty reply"]
    if WITHDRAW_RE.search(t):
        return "WITHDRAWAL", 0.95, ["withdrawal wording"]
    declined, accepted = bool(DECLINE_RE.search(t)), bool(ACCEPT_RE.search(t))
    if declined and not accepted:
        return "ONBOARDING_DECLINED", 0.92, ["decline wording"]
    if CHANGE_RE.search(t):
        return "REQUESTS_CHANGE", 0.9, ["change/negotiation wording"]
    if QUESTION_RE.search(t) or UNAPPROVED_TOPIC_RE.search(t) and "?" in t:
        return "QUESTION_OR_CLARIFICATION", 0.85, ["question" + (" (accept wording present - not treated as "
                                                                 "acceptance)" if accepted else "")]
    if accepted and not declined:
        return "ONBOARDING_ACCEPTED", 0.92, ["explicit acceptance wording"]
    if declined and accepted:
        return "AMBIGUOUS_RESPONSE", 0.4, ["both accept and decline wording"]
    if AMBIG_ACCEPT_RE.search(t):
        return "AMBIGUOUS_RESPONSE", 0.5, ["non-committal wording"]
    return "AMBIGUOUS_RESPONSE", 0.3, ["no recognised intent"]


def answer_from_approved_details(question: str, details: dict) -> tuple[str | None, list[str]]:
    """Answer ONLY from approved details. Returns (answer_text or None, topics). None => route to admin."""
    if UNAPPROVED_TOPIC_RE.search(question):
        return None, ["unapproved_topic"]
    topics = [k for k, rx in TOPICS.items() if rx.search(question)]
    if not topics or any(not details.get(k) for k in topics):
        return None, topics
    lines = [f"{TOPIC_LABEL[k]}: {details[k]}" for k in topics]
    return "\n".join(lines), topics


def _reply(s: Session, ctx: AppContext, onb: OnboardingRequest, em: EmailMessage, message: str, key: str) -> None:
    from app.agents.communication import enqueue_email
    app = s.get(Application, onb.application_id)
    enqueue_email(s, ctx, template_key="p4_onboarding_reply", to_addr=onb.candidate_email,
                  variables={**_details_vars(onb, s), "message": message}, idempotency_key=f"p4-onb-reply:{onb.id}:{key}",
                  category="CANDIDATE_ONBOARDING", application=app, reply_to=em)


def _target_request(s: Session, em: EmailMessage) -> OnboardingRequest | None:
    reqs = s.scalars(select(OnboardingRequest).where(OnboardingRequest.candidate_email == em.from_addr,
                                                     OnboardingRequest.sent_at.is_not(None))
                     .order_by(OnboardingRequest.created_at.desc())).all()
    if not reqs:
        return None
    refs = f"{em.in_reply_to} {em.references}"
    rem_ids = {r.onboarding_request_id: r.message_id for r in s.scalars(select(OnboardingReminder).where(
        OnboardingReminder.onboarding_request_id.in_([r.id for r in reqs]))).all()}
    for r in reqs:
        if (r.message_id and r.message_id in refs) or (rem_ids.get(r.id) and rem_ids[r.id] in refs) \
                or (r.thread_id and em.thread_id == r.thread_id) or r.id in (em.body_text or ""):
            # a reply in an old (superseded) thread is still routed to the newest request
            newest = next((x for x in reqs if x.state not in {v.value for v in ONB_TERMINAL}), None)
            return newest if (newest and r.state == O.ONBOARDING_CLOSED.value and r.closed_reason
                              and "superseded" in r.closed_reason) else r
    return reqs[0]  # replied in a different thread: newest onboarding request for this candidate


def route_onboarding_inbound(ctx: AppContext, s: Session, em: EmailMessage, atts) -> bool:  # noqa: ANN001
    """Return True if the email belongs to Phase 4 (admin evaluation decision, bounce or onboarding reply)."""
    from app.agents import admin_email
    body = em.body_text or ""
    if "EVAL-DECISION-TOKEN:" in body:
        admin_email.handle_eval_decision_email(ctx, s, em)
        return True
    if em.from_addr.startswith(BOUNCE_SENDERS):
        for onb in s.scalars(select(OnboardingRequest).where(OnboardingRequest.sent_at.is_not(None),
                                                             OnboardingRequest.state.not_in([x.value for x in ONB_TERMINAL]))).all():
            if onb.candidate_email in body.lower() or (onb.message_id and onb.message_id in body):
                em.processing_status = "PROCESSED"
                mark_delivery_failed(s, ctx, onb, f"bounce received from {em.from_addr}")
                return True
        return False
    onb = _target_request(s, em)
    if onb is None:
        return False
    in_thread = (onb.message_id and onb.message_id in f"{em.in_reply_to} {em.references}") or \
        (onb.thread_id and em.thread_id == onb.thread_id)
    if atts and not in_thread and onb.state in {x.value for x in ONB_TERMINAL}:
        return False  # looks like a new application with a resume, not an onboarding reply
    em.application_id, em.candidate_id = onb.application_id, onb.candidate_id
    record_onboarding_response(s, ctx, onb, em)
    em.processing_status = "PROCESSED"
    return True


def record_onboarding_response(s: Session, ctx: AppContext, onb: OnboardingRequest, em: EmailMessage) -> OnboardingResponse:
    if s.scalar(select(OnboardingResponse).where(OnboardingResponse.email_message_id == em.id)):
        return s.scalar(select(OnboardingResponse).where(OnboardingResponse.email_message_id == em.id))
    new_text, _ = split_reply(em.body_text or "")
    text = f"{new_text}".strip() or (em.subject or "")
    rtype, conf, reasons = classify_onboarding_reply(text)
    now = utcnow()
    resp = OnboardingResponse(onboarding_request_id=onb.id, application_id=onb.application_id,
                              email_message_id=em.id, response_type=rtype, confidence=conf,
                              excerpt=text[:500], received_at=now)
    s.add(resp)
    s.flush()
    p4_event(s, "ONBOARDING_RESPONSE_RECEIVED", application_id=onb.application_id, actor=em.from_addr,
             agent="followup_agent", payload={"onboarding_request_id": onb.id, "response_type": rtype,
                                             "confidence": conf, "reasons": reasons, "email_id": em.id})
    terminal = {x.value for x in ONB_TERMINAL} | {O.ONBOARDING_EMAIL_FAILED.value}
    if onb.state in terminal:
        prev = s.scalar(select(OnboardingResponse).where(OnboardingResponse.onboarding_request_id == onb.id,
                                                         OnboardingResponse.id != resp.id,
                                                         OnboardingResponse.response_type == rtype,
                                                         OnboardingResponse.is_stale.is_(False)))
        if prev is not None and rtype in ("ONBOARDING_ACCEPTED", "ONBOARDING_DECLINED", "WITHDRAWAL"):
            resp.is_duplicate, resp.action_taken = True, "DUPLICATE_IGNORED"
            return resp
        resp.is_stale, resp.action_taken = True, "STALE_ROUTED_TO_ADMIN"
        _notify(s, ctx, onb, "Reply received after onboarding request closed",
                f"A reply classified as {rtype} arrived after the request reached {onb.state}. It was recorded but "
                f"not acted on automatically.\nExcerpt: {text[:400]}", f"stale:{em.id}")
        return resp
    first_response = onb.last_response_at is None
    onb.last_response_at = now
    cancel_reminder(s, onb, f"candidate responded ({rtype})")
    if rtype == "ONBOARDING_ACCEPTED":
        set_onb_state(s, onb, O.CANDIDATE_ACCEPTED, reason="explicit acceptance", event="ONBOARDING_ACCEPTED")
        resp.action_taken = "ACCEPTANCE_RECORDED"
        _reply(s, ctx, onb, em, "Thank you for confirming that you would like to proceed. Our team will contact you "
                                "about the next steps of the formal joining process.", "accepted")
        _notify(s, ctx, onb, "Candidate ACCEPTED onboarding", f"The candidate accepted.\nExcerpt: {text[:400]}",
                "accepted")
    elif rtype == "ONBOARDING_DECLINED":
        set_onb_state(s, onb, O.CANDIDATE_DECLINED, reason="candidate declined", event="ONBOARDING_DECLINED")
        resp.action_taken = "DECLINE_RECORDED"
        _reply(s, ctx, onb, em, "Thank you for letting us know. We have recorded your decision and wish you all the "
                                "best.", "declined")
        _notify(s, ctx, onb, "Candidate DECLINED onboarding", f"Excerpt: {text[:400]}", "declined")
    elif rtype == "WITHDRAWAL":
        set_onb_state(s, onb, O.CANDIDATE_WITHDRAWN, reason="candidate withdrew", event="ONBOARDING_WITHDRAWN")
        resp.action_taken = "WITHDRAWAL_RECORDED"
        app = s.get(Application, onb.application_id)
        if app and is_allowed(AppState(app.state), AppState.WITHDRAWN):
            transition(s, app, AppState.WITHDRAWN, reason="candidate withdrew during onboarding",
                       actor=em.from_addr, event_type="CANDIDATE_WITHDREW", source="GMAIL",
                       source_message_id=em.provider_message_id)
        _notify(s, ctx, onb, "Candidate WITHDREW", f"All automated follow-ups stopped.\nExcerpt: {text[:400]}",
                "withdrawn")
    elif rtype == "REQUESTS_CHANGE":
        set_onb_state(s, onb, O.CANDIDATE_CHANGE_REQUESTED, reason="change requested",
                      event="ONBOARDING_CHANGE_REQUESTED")
        resp.action_taken = "ROUTED_TO_ADMIN"
        _reply(s, ctx, onb, em, "Thank you for your message. We have shared your request with our team. We are not "
                                "able to confirm any change until it has been reviewed and approved; we will get back "
                                "to you.", f"change:{em.id}")
        _notify(s, ctx, onb, "Candidate requested a change to onboarding terms",
                f"The candidate asked for a change. Nothing was promised. Revised terms require your fresh approval."
                f"\nExcerpt: {text[:600]}", f"change:{em.id}", with_links=True)
    elif rtype == "QUESTION_OR_CLARIFICATION":
        answer, topics = answer_from_approved_details(text, onb.approved_details or {})
        if answer:
            resp.action_taken = "ANSWERED_FROM_APPROVED_DETAILS"
            set_onb_state(s, onb, O.AWAITING_CANDIDATE_RESPONSE, reason="question answered from approved details")
            _reply(s, ctx, onb, em, "Thank you for your question. Based on the confirmed onboarding details:\n\n"
                                    f"{answer}\n\nPlease reply with \"I ACCEPT\" or \"I DECLINE\" when you are ready, "
                                    "or let us know if you have any other questions.", f"answer:{em.id}")
            _notify(s, ctx, onb, "Candidate question answered (FYI)",
                    f"Answered from approved details only ({', '.join(topics)}).\nExcerpt: {text[:400]}",
                    f"answered:{em.id}")
        else:
            resp.action_taken = "ROUTED_TO_ADMIN"
            set_onb_state(s, onb, O.CANDIDATE_QUESTION_PENDING, reason="question needs admin")
            _reply(s, ctx, onb, em, "Thank you for your question. We have passed it to our team, who will get back "
                                    "to you shortly.", f"question:{em.id}")
            _notify(s, ctx, onb, "Candidate question needs an answer",
                    "The question is not covered by the approved onboarding details (e.g. salary/benefits/terms), so "
                    f"it was NOT answered automatically.\nTopics: {topics or '-'}\nExcerpt: {text[:600]}",
                    f"question:{em.id}", with_links=True)
    else:  # AMBIGUOUS_RESPONSE
        if not onb.clarification_sent:
            onb.clarification_sent = True
            resp.action_taken = "CLARIFICATION_REQUESTED"
            set_onb_state(s, onb, O.AWAITING_CANDIDATE_RESPONSE, reason="ambiguous reply - one clarification sent")
            _reply(s, ctx, onb, em, "Thank you for your reply. To make sure we record your decision correctly, could "
                                    "you please reply with \"I ACCEPT\" if you would like to proceed, or \"I DECLINE\" "
                                    "if you do not wish to proceed?", "clarify")
        else:
            resp.action_taken = "ROUTED_TO_ADMIN"
            set_onb_state(s, onb, O.AWAITING_ADMIN_DECISION, reason="still ambiguous after clarification")
            _notify(s, ctx, onb, "Ambiguous onboarding reply needs review",
                    f"The candidate's reply could not be classified confidently.\nExcerpt: {text[:600]}",
                    f"ambiguous:{em.id}", with_links=True)
    if first_response and onb.reminder_sent_at is None:
        p4_event(s, "ONBOARDING_REMINDER_CANCELLED", application_id=onb.application_id, agent="followup_agent",
                 payload={"onboarding_request_id": onb.id, "reason": "response before reminder"},
                 idempotency_key=f"p4-onb-rem-cancel:{onb.id}")
    return resp


# --------------------------------------------------------------------------- admin actions on an onboarding request
def revoke_onboarding_approval(s: Session, ctx: AppContext, onboarding_request_id: str, admin: str, *,
                               reason: str = "approval revoked by admin") -> str:
    onb = s.get(OnboardingRequest, onboarding_request_id)
    if onb is None:
        return "Onboarding request not found."
    if onb.state in {x.value for x in ONB_TERMINAL}:
        return f"Onboarding request is already {onb.state}."
    sent = onb.sent_at is not None
    if onb.outbox_id:
        s.execute(update(EmailOutbox).where(EmailOutbox.id == onb.outbox_id, EmailOutbox.status == "PENDING")
                  .values(status="CANCELLED", last_error=reason[:300]))
    cancel_reminder(s, onb, reason)
    onb.closed_reason = reason
    set_onb_state(s, onb, O.ONBOARDING_CLOSED, reason=reason, actor=admin, event="ONBOARDING_APPROVAL_REVOKED")
    return ("Approval revoked and the request closed. " +
            ("NOTE: the invitation had already been delivered; no automatic message was sent to the candidate."
             if sent else "The invitation had not been sent and has been cancelled."))


def revise_onboarding_details(s: Session, ctx: AppContext, onboarding_request_id: str, admin: str, new_details: dict,
                              *, token: str | None = None, note: str = "") -> tuple[bool, str, OnboardingRequest | None]:
    """Fresh admin approval of changed terms: supersedes the old request and sends a revised invitation."""
    from app.agents.evaluation import validate_onboarding_details
    from app.services.approvals import token_hash
    old = s.get(OnboardingRequest, onboarding_request_id)
    if old is None:
        return False, "Onboarding request not found.", None
    if admin not in ctx.settings.approver_allowlist:
        return False, "Not an authorized admin.", None
    if old.state in {O.CANDIDATE_DECLINED.value, O.CANDIDATE_WITHDRAWN.value, O.ONBOARDING_CLOSED.value}:
        return False, f"Request is {old.state}; revised terms cannot be sent.", None
    if token and s.scalar(select(AdminDecision.id).where(AdminDecision.token_hash == token_hash(token))):
        return False, "This link has already been used.", None
    merged = {**(old.approved_details or {}), **{k: v for k, v in (new_details or {}).items() if str(v or "").strip()}}
    clean, missing = validate_onboarding_details(ctx, merged)
    if missing:
        return False, "Missing required details: " + ", ".join(missing), None
    prev = s.get(AdminDecision, old.admin_decision_id)
    dec = AdminDecision(id=new_id("ADD"), decision_request_id=prev.decision_request_id,
                        application_id=old.application_id, evaluation_run_id=old.evaluation_run_id,
                        report_version=old.report_version, decision="APPROVE_ONBOARDING", approver=admin,
                        source="LINK", token_hash=token_hash(token) if token else None,
                        note=f"Revised onboarding terms (supersedes {old.id}). {note}"[:2000], onboarding_details=clean)
    s.add(dec)
    s.flush()
    cancel_reminder(s, old, "superseded by revised terms")
    old.closed_reason = "superseded by revised terms"
    set_onb_state(s, old, O.ONBOARDING_CLOSED, reason=old.closed_reason, actor=admin)
    run = s.get(EvaluationRun, old.evaluation_run_id)
    app = s.get(Application, old.application_id)
    new = create_onboarding_request(s, ctx, app, clean, dec, run, supersedes=old)
    p4_event(s, "ONBOARDING_TERMS_REVISED", application_id=app.id, actor=admin, agent="followup_agent",
             payload={"old": old.id, "new": new.id, "details_version": new.details_version})
    return True, f"Revised terms approved. A revised invitation ({new.id}) will be sent.", new


def register_hooks() -> None:
    from app.agents.communication import ON_DEAD_HOOKS, ON_SENT_HOOKS, PRE_SEND_HOOKS
    ON_SENT_HOOKS[INVITE_HOOK] = _on_invite_sent
    ON_SENT_HOOKS[REMINDER_HOOK] = _on_reminder_sent
    PRE_SEND_HOOKS[INVITE_HOOK] = _pre_send_invite
    PRE_SEND_HOOKS[REMINDER_HOOK] = _pre_send_reminder
    if _on_dead not in ON_DEAD_HOOKS:
        ON_DEAD_HOOKS.append(_on_dead)


register_hooks()
