"""Helpers for Phase 2 (Scheduling Agent) tests."""
from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select, update

from app import simtools
from app.db.models import (
    AdminAvailabilityRequest, AdminAvailabilitySlot, CalendarEvent, CandidateSlotOffer, Interview, SchedulingEvent,
    SchedulingReminder, SchedulingRequest, utcnow,
)
from tests.conftest import APPROVER, CANDIDATE, Harness

OTHER = "other.manager@example.com"


def workday(n: int = 3) -> date:
    """The n-th working day after today (distinct n -> distinct dates)."""
    d, count = utcnow().date(), 0
    while count < n:
        d += timedelta(days=1)
        if d.weekday() < 5:
            count += 1
    return d


def weekday_name(d: date) -> str:
    return d.strftime("%A")


class P2(Harness):
    """Harness with the Scheduling Agent enabled."""

    def __init__(self, tmp, **kw):
        kw.setdefault("scheduling_enabled", True)
        super().__init__(tmp, **kw)

    @property
    def cal(self):
        return self.ctx.calendar

    def shortlist(self, **kw):
        self.apply(**kw)
        self.run()
        return self.app()

    # ------------------------------------------------------------------ admin
    def admin_reply(self, lines: str, *, sender: str = APPROVER, to_admin: str | None = None,
                    template: str = "sched_admin_availability", auth_pass: bool = True, index: int = -1):
        o = [x for x in self.outbox(template) if x.to_addr == (to_admin or sender)][index]
        quoted = "\n".join("> " + ln for ln in o.body_text.splitlines())
        raw, _ = simtools.build_eml(sender=sender, to=self.settings.mailbox, subject="Re: " + o.subject,
                                    body=f"{lines}\n\nOn Mon, VTAB wrote:\n{quoted}", in_reply_to=o.rfc822_message_id,
                                    auth_pass=auth_pass)
        simtools.drop_into_inbox(self.settings.sim_inbox_dir, raw, "admin")
        self.run()

    def slots(self, d: date, *times: str, tz: str = "IST") -> str:
        out = []
        for t in times:
            h, m = map(int, t.split(":"))
            end_m = h * 60 + m + 45
            out.append(f"SLOT: {d.isoformat()} {t}-{end_m // 60:02d}:{end_m % 60:02d} {tz}")
        return "\n".join(out)

    def command(self, text: str, sender: str = APPROVER):
        raw, _ = simtools.build_eml(sender=sender, to=self.settings.mailbox, subject="scheduling command", body=text)
        simtools.drop_into_inbox(self.settings.sim_inbox_dir, raw, "cmd")
        self.run()

    # ------------------------------------------------------------------ candidate
    def cand_reply(self, text: str, template: str = "sched_candidate_offer", index: int = -1, sender: str = CANDIDATE):
        o = [x for x in self.outbox(template) if x.to_addr == sender][index]
        quoted = "\n".join("> " + ln for ln in o.body_text.splitlines())
        self.send(sender=sender, subject="Re: " + o.subject, body=f"{text}\n\nOn Mon, VTAB wrote:\n{quoted}",
                  attachments=None, in_reply_to=o.rfc822_message_id, references=o.references)
        self.run()

    # ------------------------------------------------------------------ queries
    def q(self, model, **filters):
        with self.ctx.db.session() as s:
            stmt = select(model)
            for k, v in filters.items():
                stmt = stmt.where(getattr(model, k) == v)
            return s.scalars(stmt.order_by(*([model.created_at] if hasattr(model, "created_at") else []))).all()

    def reqs(self):
        return self.q(SchedulingRequest)

    def req(self):
        return self.reqs()[-1]

    def offers(self):
        return self.q(CandidateSlotOffer)

    def interviews(self):
        return self.q(Interview)

    def aars(self):
        with self.ctx.db.session() as s:
            return s.scalars(select(AdminAvailabilityRequest).order_by(AdminAvailabilityRequest.sent_at)).all()

    def sched_events(self, event_type=None):
        with self.ctx.db.session() as s:
            rows = s.scalars(select(SchedulingEvent).order_by(SchedulingEvent.id)).all()
        return [e for e in rows if event_type is None or e.event_type == event_type]

    def cal_events(self):
        import json
        if not self.settings.sim_calendar_file.exists():
            return []
        return [e for e in json.loads(self.settings.sim_calendar_file.read_text())["events"].values()]

    # ------------------------------------------------------------------ time travel
    def due_reminders_now(self, recipient_type=None):
        with self.ctx.db.session() as s:
            stmt = update(SchedulingReminder).where(SchedulingReminder.status == "PENDING")
            if recipient_type:
                stmt = stmt.where(SchedulingReminder.recipient_type == recipient_type)
            s.execute(stmt.values(due_at=utcnow() - timedelta(seconds=1)))
        self.orch.maintenance()
        self.run()

    def expire_offers_now(self):
        with self.ctx.db.session() as s:
            s.execute(update(CandidateSlotOffer).where(CandidateSlotOffer.status == "ACTIVE")
                      .values(expires_at=utcnow() - timedelta(seconds=1)))

    def busy(self, email, slot_row):
        self.cal.add_busy(email, slot_row.start_utc, slot_row.end_utc)

    def offered_slots(self):
        off = [o for o in self.offers() if o.status == "ACTIVE"][-1]
        with self.ctx.db.session() as s:
            return [s.get(AdminAvailabilitySlot, o["slot_id"]) for o in off.options]
