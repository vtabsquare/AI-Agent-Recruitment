"""Shared Phase 4 test helpers: a completed live interview, fake Gemini, decision links, time travel."""
from __future__ import annotations

import json
import re
from datetime import timedelta

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.agents import evaluation as ev_mod
from app.db.models import (
    AdminDecisionRequest, EmailOutbox, EvaluationRun, OnboardingRequest, RecoveryIncident, utcnow,
)
from app.integrations.llm import LLMClient
from app.services.approvals import verify_p4_token
from app.web import create_app
from tests.test_live_jitsi_interview import ADMIN, CAND, _book, _tokens

OPS = "ops@vtab-test.example"
DETAILS = {
    "role_title": "Data Analyst", "start_date": "2027-01-11", "work_location": "Chennai office (hybrid)",
    "reporting_contact": "Anita Rao, Analytics Lead", "required_documents": "Government ID; degree certificates",
    "onboarding_instructions": "Report to reception at 9:30 AM on the start date.",
    "document_submission_method": "Upload via the HR portal link that HR will send",
    "contact_email": "hr.onboarding@vtab-test.example",
}
HARNESS_KW = dict(recruitment_mailbox="careers@vtab-test.example", approver_allowlist=[ADMIN],
                  scheduling_admin_allowlist=[ADMIN], scheduling_enabled=True, meeting_provider="jitsi",
                  evaluation_admin_allowlist=[ADMIN])


def client(h) -> TestClient:
    return TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))


def complete_interview(h, *, weak_second: bool = True):
    """Book + run a live interview with two verbal answers and end it. Evaluation is queued, not yet run."""
    app, iv, sess = _book(h)
    sid = sess.id
    _, rec_tok = _tokens(h, iv)
    cand_tok = re.search(r"/interview/live/candidate\?token=(INT-[^\"&\s]+)", iv.meet_url).group(1)
    c = client(h)
    R = lambda p: f"/api/interviews/{sid}/live{p}?token={rec_tok}"  # noqa: E731
    C = lambda p: f"/api/interviews/{sid}/live{p}?token={cand_tok}"  # noqa: E731
    st = c.get(R("/state")).json()
    assert c.post(R("/meeting-status"), json={"status": "LIVE"}).status_code == 200
    verbal = [q for q in st["questions"] if q.get("question_mode", "VERBAL") == "VERBAL"][:2]
    for i, q in enumerate(verbal):
        assert c.post(R(f"/questions/{q['question_id']}/launch")).status_code == 200
        text = q["reference_answer"] if (i == 0 or not weak_second) else "I am not sure."
        assert c.post(C("/answers"), json={"question_id": q["question_id"], "answer_text": text}).status_code == 200
    r = c.post(R("/end")).json()
    assert r["meeting_status"] == "LIVE_ENDED" and r["report_id"]
    return app, sid


def run_of(h, sid) -> EvaluationRun:
    with h.ctx.db.session() as s:
        return s.scalars(select(EvaluationRun).where(EvaluationRun.interview_session_id == sid)
                         .order_by(EvaluationRun.evaluation_version.desc())).first()


def incidents(h, itype: str | None = None) -> list[RecoveryIncident]:
    with h.ctx.db.session() as s:
        rows = s.scalars(select(RecoveryIncident).order_by(RecoveryIncident.first_seen_at)).all()
    return [i for i in rows if itype is None or i.incident_type == itype]


def onb_requests(h) -> list[OnboardingRequest]:
    with h.ctx.db.session() as s:
        return s.scalars(select(OnboardingRequest).order_by(OnboardingRequest.created_at)).all()


def adr_of(h) -> AdminDecisionRequest:
    with h.ctx.db.session() as s:
        return s.scalars(select(AdminDecisionRequest).order_by(AdminDecisionRequest.created_at.desc())).first()


def decision_tokens(h, to: str = ADMIN) -> dict[str, str]:
    """action -> token, decoded from the admin evaluation email (links are recipient-bound)."""
    mail = h.outbox("p4_evaluation_admin", to=to)[-1]
    toks = {}
    for t in re.findall(r"/phase4/decision\?token=([^\s\"&<]+)", mail.body_text):
        info = verify_p4_token(h.settings.approval_secret, t, check_expiry=False)
        toks[info.action] = t
    return toks


def decide(h, action: str, details: dict | None = None, note: str = "", token: str | None = None):
    token = token or decision_tokens(h)[action]
    data = {"token": token, "confirm": "yes", "note": note, **(details or {})}
    return client(h).post("/phase4/decision", data=data)


def to_admin_review(h, **kw):
    """Completed interview -> evaluation -> PDF -> admin email delivered."""
    app, sid = complete_interview(h, **kw)
    h.run()
    h.run()
    return app, sid


def approved_and_invited(h):
    app, sid = to_admin_review(h)
    assert decide(h, "APPROVE_ONBOARDING", DETAILS).status_code == 200
    h.run()
    onb = onb_requests(h)[-1]
    assert onb.state == "REMINDER_SCHEDULED", onb.state
    return app, sid, onb


def candidate_reply(h, text: str, template: str = "p4_onboarding_invitation"):
    h.reply_to_last(template, to=CAND, body=text, sender_name="Kavya Iyer")
    h.run()


def later(hours: float):
    return utcnow() + timedelta(hours=hours)


def latest(h, template: str, to: str | None = None) -> EmailOutbox | None:
    rows = h.outbox(template, to=to)
    return rows[-1] if rows else None


class FakeGemini(LLMClient):
    """Stands in for Gemini. `mode`: valid | malformed | hallucinated | protected | unavailable."""
    active = True
    model = "gemini-fake"

    def __init__(self, mode: str = "valid"):
        self.mode = mode
        self.calls = 0

    def generate_structured(self, prompt_name, untrusted_content, schema, **kw):
        if schema is not ev_mod.EvaluationOutput:
            self.last_error = "invalid_output"  # Phase 3 live scoring falls back to its deterministic path
            return None
        self.calls += 1
        if self.mode == "unavailable":
            self.last_error = "unavailable"
            return None
        pkg = json.loads(untrusted_content)
        rubric = {"rubric_id": pkg["rubric"]["rubric_id"], "version": pkg["rubric"]["rubric_version"],
                  "scale_max": pkg["rubric"]["scale_max"], "criteria": pkg["rubric"]["criteria"]}
        out = ev_mod.deterministic_evaluation(pkg, rubric)
        out["overall_summary"] = "Gemini summary grounded in the cited answers."
        if self.mode == "malformed":
            self.last_error = "invalid_output"
            return None
        if self.mode == "hallucinated":
            out["criteria"][0]["evidence_references"] = ["ANS-DOES-NOT-EXIST"]
            out["criteria"][0]["score"] = 9.5
        if self.mode == "protected":
            out["overall_summary"] = "Strong candidate, young and energetic, a good cultural fit by age."
        self.last_error = None
        return schema.model_validate(out)
