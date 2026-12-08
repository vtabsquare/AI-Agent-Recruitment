"""Phase 4 - Follow-up Agent (spec 11.2, tests 21-37), incl. the exactly-one-reminder guarantee."""
from __future__ import annotations

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from app.agents import followup
from app.db.models import EmailOutbox, OnboardingReminder, OnboardingRequest, OnboardingResponse
from tests.phase4_helpers import (
    ADMIN, CAND, DETAILS, HARNESS_KW, approved_and_invited, candidate_reply, client, decide, later, onb_requests,
    to_admin_review,
)


@pytest.fixture
def h(make_harness):
    return make_harness(**HARNESS_KW)


def _onb(h, onb_id=None) -> OnboardingRequest:
    with h.ctx.db.session() as s:
        if onb_id:
            return s.get(OnboardingRequest, onb_id)
        return s.scalars(select(OnboardingRequest).order_by(OnboardingRequest.created_at.desc())).first()


def _reminders(h):
    with h.ctx.db.session() as s:
        return s.scalars(select(OnboardingReminder)).all()


def _responses(h):
    with h.ctx.db.session() as s:
        return s.scalars(select(OnboardingResponse).order_by(OnboardingResponse.id)).all()


def _tick(h, hours: float):
    """Advance the follow-up clock and deliver whatever it queued."""
    stats = followup.followup_maintenance(h.ctx, now=later(hours))
    h.run()
    return stats


def _notices(h, contains: str):
    return [n for n in h.outbox("p4_admin_notice", to=ADMIN) if contains.lower() in n.subject.lower()]


# 21 -----------------------------------------------------------------------------------------------------------------
def test_21_admin_approval_triggers_invitation_and_timer_starts_at_send(h):
    app, sid, onb = approved_and_invited(h)
    inv = h.outbox("p4_onboarding_invitation", to=CAND)
    assert len(inv) == 1 and inv[0].category == "CANDIDATE_ONBOARDING"
    assert onb.sent_at == inv[0].sent_at and onb.message_id == inv[0].rfc822_message_id
    rem = _reminders(h)
    assert len(rem) == 1 and rem[0].status == "SCHEDULED"
    assert abs((rem[0].due_at - inv[0].sent_at).total_seconds() - 48 * 3600) < 1
    assert onb.reminder_count == 0


# 22 -----------------------------------------------------------------------------------------------------------------
def test_22_no_admin_approval_means_no_candidate_onboarding_email(h):
    to_admin_review(h)
    for hrs in (1, 49, 100, 200):
        _tick(h, hrs)
    assert not h.outbox("p4_onboarding_invitation") and not onb_requests(h)
    # disabled feature flag also blocks a queued approval at send time
    h.settings.onboarding_enabled = False
    assert decide(h, "APPROVE_ONBOARDING", DETAILS).status_code == 200
    h.run()
    assert not h.outbox("p4_onboarding_invitation") and _onb(h).state == "ONBOARDING_CLOSED"


# 23 -----------------------------------------------------------------------------------------------------------------
def test_23_candidate_accepts_immediately(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "Thank you! I accept the onboarding invitation and look forward to it.")
    o = _onb(h, onb.id)
    assert o.state == "CANDIDATE_ACCEPTED" and _responses(h)[-1].response_type == "ONBOARDING_ACCEPTED"
    assert _reminders(h)[0].status == "CANCELLED"
    assert h.outbox("p4_onboarding_reply", to=CAND) and _notices(h, "ACCEPTED")
    assert _tick(h, 49)["reminders"] == 0 and not h.outbox("p4_onboarding_reminder")


# 24 -----------------------------------------------------------------------------------------------------------------
def test_24_candidate_declines(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "Thank you for the opportunity, but I must respectfully decline.")
    assert _onb(h, onb.id).state == "CANDIDATE_DECLINED" and _notices(h, "DECLINED")
    assert _tick(h, 49)["reminders"] == 0


# 25 -----------------------------------------------------------------------------------------------------------------
def test_25_candidate_question_answered_only_from_approved_details(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "What is the start date and where is the work location?")
    reply = h.outbox("p4_onboarding_reply", to=CAND)[-1]
    assert DETAILS["start_date"] in reply.body_text and DETAILS["work_location"] in reply.body_text
    assert _onb(h, onb.id).state == "AWAITING_CANDIDATE_RESPONSE"
    # an unapproved topic is never answered automatically
    candidate_reply(h, "What will my salary and joining bonus be?", template="p4_onboarding_reply")
    o = _onb(h, onb.id)
    reply = h.outbox("p4_onboarding_reply", to=CAND)[-1]
    assert o.state == "CANDIDATE_QUESTION_PENDING" and "passed it to our team" in reply.body_text
    assert not any(ch.isdigit() for ch in reply.body_text.split("team")[0][-60:])
    assert _notices(h, "question needs an answer")


# 26 -----------------------------------------------------------------------------------------------------------------
def test_26_candidate_requests_change_is_routed_to_admin_not_promised(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "Could we postpone the start date by two weeks?")
    o = _onb(h, onb.id)
    assert o.state == "CANDIDATE_CHANGE_REQUESTED"
    reply = h.outbox("p4_onboarding_reply", to=CAND)[-1]
    assert "not able to confirm any change" in reply.body_text
    n = _notices(h, "requested a change")
    assert n and "/phase4/onboarding/action?token=" in n[-1].body_text
    assert o.approved_details["start_date"] == DETAILS["start_date"]  # nothing changed automatically


# 27 -----------------------------------------------------------------------------------------------------------------
def test_27_candidate_withdraws(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "I would like to withdraw my application, thank you.")
    assert _onb(h, onb.id).state == "CANDIDATE_WITHDRAWN"
    assert h.app(app.id).state == "WITHDRAWN"
    assert _tick(h, 100) == {"reminders": 0, "escalations": 0}


# 28 -----------------------------------------------------------------------------------------------------------------
def test_28_response_before_48h_cancels_reminder(h):
    app, sid, onb = approved_and_invited(h)
    _tick(h, 20)
    candidate_reply(h, "Count me in - I accept the invitation.")
    assert _reminders(h)[0].status == "CANCELLED"
    assert _tick(h, 49)["reminders"] == 0 and not h.outbox("p4_onboarding_reminder")
    assert h.events(app.id, "ONBOARDING_REMINDER_CANCELLED")


# 29 -----------------------------------------------------------------------------------------------------------------
def test_29_no_response_after_48h_sends_exactly_one_reminder(h):
    app, sid, onb = approved_and_invited(h)
    assert _tick(h, 47)["reminders"] == 0
    assert _tick(h, 48.01)["reminders"] == 1
    for hrs in (49, 60, 72, 95):  # repeated scheduler runs never send another reminder
        assert _tick(h, hrs)["reminders"] == 0
    rem = h.outbox("p4_onboarding_reminder", to=CAND)
    assert len(rem) == 1 and rem[0].status == "SENT"
    assert rem[0].thread_id or rem[0].in_reply_to  # sent in the invitation thread
    o = _onb(h, onb.id)
    assert o.reminder_count == 1 and o.state in ("REMINDER_SENT", "NO_RESPONSE_ESCALATED")
    assert [r.status for r in _reminders(h)] == ["SENT"]


def test_29b_database_rejects_a_second_reminder(h):
    """Evidence that reminder_count cannot exceed one: CHECK constraint + one reminder row per request."""
    app, sid, onb = approved_and_invited(h)
    _tick(h, 49)
    with pytest.raises(IntegrityError), h.ctx.db.session() as s:
        s.execute(update(OnboardingRequest).where(OnboardingRequest.id == onb.id).values(reminder_count=2))
    with pytest.raises(IntegrityError), h.ctx.db.session() as s:
        s.add(OnboardingReminder(onboarding_request_id=onb.id, application_id=onb.application_id,
                                 idempotency_key="p4-onb-reminder-second", due_at=later(1), status="SCHEDULED"))
        s.flush()
    assert _onb(h, onb.id).reminder_count == 1 and len(_reminders(h)) == 1


# 30 -----------------------------------------------------------------------------------------------------------------
def test_30_candidate_responds_after_reminder(h):
    app, sid, onb = approved_and_invited(h)
    _tick(h, 49)
    candidate_reply(h, "Yes, I accept. Sorry for the delay.", template="p4_onboarding_reminder")
    assert _onb(h, onb.id).state == "CANDIDATE_ACCEPTED"
    assert _tick(h, 200) == {"reminders": 0, "escalations": 0}
    assert not _notices(h, "has not responded")


# 31 -----------------------------------------------------------------------------------------------------------------
def test_31_silence_after_reminder_notifies_admin_once(h):
    app, sid, onb = approved_and_invited(h)
    _tick(h, 49)  # the reminder is delivered now; its real sent_at starts the final 48h window
    rem_sent = _onb(h, onb.id).reminder_sent_at
    assert abs((_onb(h, onb.id).final_escalation_due_at - rem_sent).total_seconds() - 48 * 3600) < 1
    assert _tick(h, 47)["escalations"] == 0  # measured from the REMINDER, not from the invitation
    assert _tick(h, 48.5)["escalations"] == 1
    assert _tick(h, 200)["escalations"] == 0
    o = _onb(h, onb.id)
    assert o.state == "NO_RESPONSE_ESCALATED" and o.reminder_count == 1
    n = _notices(h, "has not responded")
    assert len(n) == 1 and "No further reminders" in n[0].body_text
    assert len(h.outbox("p4_onboarding_reminder")) == 1


# 32 -----------------------------------------------------------------------------------------------------------------
def test_32_reminder_task_delivered_twice_sends_one_email(h):
    app, sid, onb = approved_and_invited(h)
    with h.ctx.db.session() as s:
        first = followup.send_onboarding_reminder(s, h.ctx, onb.id)
    with h.ctx.db.session() as s:
        second = followup.send_onboarding_reminder(s, h.ctx, onb.id)
    assert first is not None and second is None
    _tick(h, 49)
    h.run()
    assert len(h.outbox("p4_onboarding_reminder")) == 1 and _onb(h, onb.id).reminder_count == 1


# 33 -----------------------------------------------------------------------------------------------------------------
def test_33_candidate_email_bounce_is_delivery_failure_not_silence(h):
    app, sid, onb = approved_and_invited(h)
    h.send(sender="mailer-daemon@vtab-test.example", sender_name="Mail Delivery Subsystem",
           subject="Undelivered Mail Returned to Sender",
           body=f"Delivery to the following recipient failed permanently:\n\n    {CAND}\n\n550 5.1.1 user unknown")
    h.run()
    o = _onb(h, onb.id)
    assert o.state == "ONBOARDING_EMAIL_FAILED" and _reminders(h)[0].status == "CANCELLED"
    assert _tick(h, 100) == {"reminders": 0, "escalations": 0}
    assert _notices(h, "delivery failed")


# 34 -----------------------------------------------------------------------------------------------------------------
def test_34_onboarding_email_delivery_failure(h):
    to_admin_review(h)
    assert decide(h, "APPROVE_ONBOARDING", DETAILS).status_code == 200
    h.ctx.mail.fail_next_sends = 100
    h.run()
    with h.ctx.db.session() as s:
        s.execute(update(EmailOutbox).where(EmailOutbox.template_key == "p4_onboarding_invitation")
                  .values(attempts=EmailOutbox.max_attempts - 1))
    h.release_retries()
    h.run()
    o = _onb(h)
    assert o.state == "ONBOARDING_EMAIL_FAILED" and o.sent_at is None and not _reminders(h)
    assert _notices(h, "delivery failed")
    assert _tick(h, 100) == {"reminders": 0, "escalations": 0}


# 35 -----------------------------------------------------------------------------------------------------------------
def test_35_admin_revokes_before_send(h):
    to_admin_review(h)
    assert decide(h, "APPROVE_ONBOARDING", DETAILS).status_code == 200
    h.orch.run_due_tasks()  # invitation queued in the outbox, not yet dispatched
    o = _onb(h)
    assert o.state == "ONBOARDING_EMAIL_PENDING"
    with h.ctx.db.session() as s:
        msg = followup.revoke_onboarding_approval(s, h.ctx, o.id, ADMIN, reason="role put on hold")
    assert "had not been sent" in msg
    h.run()
    inv = h.outbox("p4_onboarding_invitation")
    assert len(inv) == 1 and inv[0].status == "CANCELLED" and inv[0].sent_at is None
    assert _onb(h, o.id).state == "ONBOARDING_CLOSED"


def test_35b_revoke_via_signed_link(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "Could we postpone the start date by two weeks?")
    import re
    n = [x for x in h.outbox("p4_admin_notice", to=ADMIN) if "requested a change" in x.subject][-1]
    tokens = re.findall(r"/phase4/onboarding/action\?token=([^\s\"&<]+)", n.body_text)
    revoke = tokens[1]
    c = client(h)
    assert c.get(f"/phase4/onboarding/action?token={revoke}").status_code == 200
    assert _onb(h, onb.id).state == "CANDIDATE_CHANGE_REQUESTED"  # GET changes nothing
    r = c.post("/phase4/onboarding/action", data={"token": revoke, "note": "role closed"})
    assert r.status_code == 200 and _onb(h, onb.id).state == "ONBOARDING_CLOSED"


# 36 -----------------------------------------------------------------------------------------------------------------
def test_36_admin_changes_terms_after_invitation(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "Could we postpone the start date by two weeks?")
    import re
    n = [x for x in h.outbox("p4_admin_notice", to=ADMIN) if "requested a change" in x.subject][-1]
    revise = re.findall(r"/phase4/onboarding/action\?token=([^\s\"&<]+)", n.body_text)[0]
    c = client(h)
    r = c.post("/phase4/onboarding/action", data={"token": revise, "start_date": "2027-01-25", "note": "agreed"})
    assert r.status_code == 200, r.text
    assert c.post("/phase4/onboarding/action", data={"token": revise, "start_date": "2027-02-01"}).status_code == 409
    h.run()
    old, new = _onb(h, onb.id), onb_requests(h)[-1]
    assert old.state == "ONBOARDING_CLOSED" and "superseded" in old.closed_reason
    assert new.supersedes_id == old.id and new.details_version == 2 and new.state == "REMINDER_SCHEDULED"
    inv = h.outbox("p4_onboarding_invitation", to=CAND)
    assert len(inv) == 2 and "2027-01-25" in inv[-1].body_text and "2027-01-25" not in inv[0].body_text
    assert [r.status for r in _reminders(h) if r.onboarding_request_id == old.id] == ["CANCELLED"]


# 37 -----------------------------------------------------------------------------------------------------------------
def test_37_duplicate_and_stale_responses(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "I accept the invitation.")
    n_replies = len(h.outbox("p4_onboarding_reply", to=CAND))
    candidate_reply(h, "I accept the invitation.")  # duplicate acceptance
    assert _responses(h)[-1].is_duplicate and len(h.outbox("p4_onboarding_reply", to=CAND)) == n_replies
    candidate_reply(h, "Actually, I must decline.")  # stale: request already closed as ACCEPTED
    last = _responses(h)[-1]
    assert last.is_stale and last.action_taken == "STALE_ROUTED_TO_ADMIN"
    assert _onb(h, onb.id).state == "CANDIDATE_ACCEPTED"  # a stale reply never flips the recorded decision
    assert _notices(h, "after onboarding request closed")
    # the same inbound message processed twice is recorded once
    with h.ctx.db.session() as s:
        from app.db.models import EmailMessage
        em = s.scalars(select(EmailMessage).where(EmailMessage.from_addr == CAND)
                       .order_by(EmailMessage.id.desc())).first()
        followup.record_onboarding_response(s, h.ctx, s.get(OnboardingRequest, onb.id), em)
    assert len(_responses(h)) == 3


def test_ambiguous_reply_gets_one_clarification_then_admin(h):
    app, sid, onb = approved_and_invited(h)
    candidate_reply(h, "Sounds good")
    assert _onb(h, onb.id).state == "AWAITING_CANDIDATE_RESPONSE"
    assert "I ACCEPT" in h.outbox("p4_onboarding_reply", to=CAND)[-1].body_text
    candidate_reply(h, "ok", template="p4_onboarding_reply")
    assert _onb(h, onb.id).state == "AWAITING_ADMIN_DECISION" and _notices(h, "Ambiguous")


@pytest.mark.parametrize("text,expected", [
    ("I accept the offer", "ONBOARDING_ACCEPTED"),
    ("Happy to proceed!", "ONBOARDING_ACCEPTED"),
    ("I will have to decline", "ONBOARDING_DECLINED"),
    ("Please withdraw my application", "WITHDRAWAL"),
    ("Can I accept and also ask what documents are needed?", "QUESTION_OR_CLARIFICATION"),
    ("Is it possible to change the start date?", "REQUESTS_CHANGE"),
    ("thanks", "AMBIGUOUS_RESPONSE"),
])
def test_reply_classification(text, expected):
    assert followup.classify_onboarding_reply(text)[0] == expected
