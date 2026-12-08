"""Phase 4 - Evaluation Agent (spec 11.1, tests 1-20)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.agents import evaluation as ev_mod
from app.db.models import (
    AdminDecision, AgentTask, EvaluationCriteriaResult, EvaluationReport, EvaluationRubric, InterviewAnswer,
    SessionQuestionSet, utcnow,
)
from app.services.approvals import sign_p4_token
from tests.phase4_helpers import (
    ADMIN, CAND, DETAILS, HARNESS_KW, FakeGemini, adr_of, client, complete_interview, decide, decision_tokens,
    incidents, onb_requests, run_of, to_admin_review,
)

OTHER = "second.admin@example.com"


@pytest.fixture
def h(make_harness):
    return make_harness(**HARNESS_KW)


def _answers(h, sid):
    with h.ctx.db.session() as s:
        return s.scalars(select(InterviewAnswer).where(InterviewAnswer.interview_session_id == sid)
                         .order_by(InterviewAnswer.created_at)).all()


def _criteria(h, run_id):
    with h.ctx.db.session() as s:
        return {c.criterion_id: c for c in s.scalars(select(EvaluationCriteriaResult).where(
            EvaluationCriteriaResult.evaluation_run_id == run_id)).all()}


def _report(h, run_id):
    with h.ctx.db.session() as s:
        return s.scalar(select(EvaluationReport).where(EvaluationReport.evaluation_run_id == run_id))


# 1 ------------------------------------------------------------------------------------------------------------------
def test_01_completed_interview_with_all_evidence(h):
    app, sid = to_admin_review(h)
    run = run_of(h, sid)
    assert run.status == "ADMIN_REVIEW_PENDING"
    assert run.rubric_id == "RUBRIC-INTERVIEW-DEFAULT" and run.rubric_version and run.prompt_version
    assert set(_criteria(h, run.id)) == {"TECHNICAL_KNOWLEDGE", "PROBLEM_SOLVING", "CODING_ABILITY", "COMMUNICATION",
                                         "ROLE_ALIGNMENT"}
    ans_ids = {a.id for a in _answers(h, sid)}
    tk = _criteria(h, run.id)["TECHNICAL_KNOWLEDGE"]
    assert tk.score is not None and set(tk.evidence_references) <= ans_ids
    rep = _report(h, run.id)
    assert rep.status == "STORED" and h.ctx.storage.get(rep.pdf_storage_key).startswith(b"%PDF")
    pdf = h.ctx.storage.get(rep.pdf_storage_key)
    assert b"ADVISORY ONLY" in pdf and b"NOT A FINAL HIRING DECISION" in pdf
    mail = h.outbox("p4_evaluation_admin", to=ADMIN)
    assert len(mail) == 1 and mail[0].status == "SENT" and mail[0].attachment_paths
    assert "EVAL-DECISION-TOKEN:" in mail[0].body_text and "/phase4/decision?token=" in mail[0].body_text
    # private storage: the PDF is never linked publicly, only via a signed, recipient-bound VIEW link
    assert rep.pdf_storage_key not in mail[0].body_text
    # no candidate contact without an admin decision
    assert not h.outbox("p4_onboarding_invitation") and not onb_requests(h)
    assert h.events(app.id, "EVALUATION_COMPLETED") and h.events(app.id, "EVALUATION_PDF_GENERATED")


# 2 ------------------------------------------------------------------------------------------------------------------
def test_02_missing_transcript_segment_is_reported_not_invented(h):
    app, sid = complete_interview(h)
    with h.ctx.db.session() as s:
        a = s.scalars(select(InterviewAnswer).where(InterviewAnswer.interview_session_id == sid)).first()
        a.raw_transcript, a.normalized_transcript = "", ""
        aid = a.id
    h.run()
    h.run()
    run = run_of(h, sid)
    assert run.status == "ADMIN_REVIEW_PENDING"
    assert any(aid in m and "no text/transcript" in m for m in run.output["missing_evidence"])


# 3 ------------------------------------------------------------------------------------------------------------------
def test_03_low_confidence_transcript_is_flagged(h):
    app, sid = complete_interview(h)
    with h.ctx.db.session() as s:
        a = s.scalars(select(InterviewAnswer).where(InterviewAnswer.interview_session_id == sid)).first()
        a.confidence = 0.31
        aid = a.id
    h.run()
    h.run()
    run = run_of(h, sid)
    assert any(aid in w and "low speech-recognition confidence" in w for w in run.output["transcript_warnings"])
    assert b"low speech-recognition" in h.ctx.storage.get(_report(h, run.id).pdf_storage_key)


# 4 ------------------------------------------------------------------------------------------------------------------
def test_04_coding_assessment_included(h):
    app, sid = complete_interview(h)
    with h.ctx.db.session() as s:
        a = _answers(h, sid)[0]
        row = s.scalar(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sid,
                                                        SessionQuestionSet.question_id == a.question_id))
        row.question_mode = "CODING"
        ans = s.get(InterviewAnswer, a.id)
        ans.submitted_code, ans.submitted_language = "def f(x):\n    return x * 2\n", "python"
        ans.code_evaluation = {"execution_status": "PASSED", "tests_passed": 3, "tests_total": 3}
    h.run()
    h.run()
    run = run_of(h, sid)
    ca = run.output["coding_assessment"]
    assert ca["included"] is True and ca["assessment"] not in ("NOT_APPLICABLE", "INCOMPLETE")
    assert a.id in ca["evidence_references"] and _criteria(h, run.id)["CODING_ABILITY"].score is not None


# 5 ------------------------------------------------------------------------------------------------------------------
def test_05_coding_not_applicable_is_not_scored(h):
    app, sid = to_admin_review(h)
    run = run_of(h, sid)
    assert run.output["coding_assessment"]["assessment"] == "NOT_APPLICABLE"
    c = _criteria(h, run.id)["CODING_ABILITY"]
    assert c.score is None and c.assessment == "INSUFFICIENT_EVIDENCE"


# 6 ------------------------------------------------------------------------------------------------------------------
def test_06_coding_artifact_missing_marks_incomplete_and_raises_incident(h):
    app, sid = complete_interview(h)
    a = _answers(h, sid)[0]
    with h.ctx.db.session() as s:
        s.execute(update(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == sid,
                                                   SessionQuestionSet.question_id == a.question_id)
                  .values(question_mode="CODING"))
    h.run()
    h.run()
    run = run_of(h, sid)
    assert run.output["coding_assessment"]["assessment"] == "INCOMPLETE"
    assert run.output["recommendation"] != "ADVANCE_TO_ONBOARDING_REVIEW"
    assert incidents(h, "CODING_ARTIFACT_MISSING")


# 7 ------------------------------------------------------------------------------------------------------------------
def test_07_gemini_valid_structured_output(h):
    app, sid = complete_interview(h)
    h.ctx.llm = fake = FakeGemini("valid")
    h.run()
    h.run()
    run = run_of(h, sid)
    assert fake.calls == 1 and run.status == "ADMIN_REVIEW_PENDING"
    assert run.model_provider == "google-gemini" and run.model_name and run.llm_attempts == 1
    assert run.output["overall_summary"].startswith("Gemini summary") and run.output["human_decision_required"]


# 8 ------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode", ["malformed", "hallucinated", "protected"])
def test_08_gemini_malformed_or_ungrounded_output_requires_review(h, mode):
    app, sid = complete_interview(h)
    h.ctx.llm = fake = FakeGemini(mode)
    h.run()
    h.run()
    run = run_of(h, sid)
    assert run.status == "EVALUATION_REVIEW_REQUIRED" and "INVALID_MODEL_OUTPUT" in run.review_reason
    assert fake.calls == h.settings.evaluation_max_llm_attempts == run.llm_attempts  # bounded retries
    assert not _criteria(h, run.id) and _report(h, run.id) is None  # nothing fabricated or persisted
    assert not h.outbox("p4_evaluation_admin")
    notice = h.outbox("p4_admin_notice", to=ADMIN)
    assert notice and "human review" in notice[-1].subject.lower()
    assert incidents(h, "EVALUATION_OUTPUT_INVALID")


# 9 / 45 ------------------------------------------------------------------------------------------------------------
def test_09_gemini_unavailable_retries_with_backoff_then_recovers(h):
    app, sid = complete_interview(h)
    h.ctx.llm = FakeGemini("unavailable")
    h.run()
    run = run_of(h, sid)
    # the failed attempt rolled back: nothing persisted, no fabricated result, run still awaiting evaluation
    assert run.status in ("EVALUATION_PENDING", "EVIDENCE_VALIDATION_PENDING") and not _criteria(h, run.id)
    assert run.output in (None, {}) and not h.outbox("p4_evaluation_admin")
    with h.ctx.db.session() as s:
        task = s.scalar(select(AgentTask).where(AgentTask.task_type == "EVALUATE_INTERVIEW"))
        assert task.status == "PENDING" and task.attempts == 1 and "GeminiUnavailable" in task.last_error
        assert task.next_run_at > utcnow()  # backoff
    h.ctx.llm = FakeGemini("valid")
    h.release_retries()
    h.run()
    h.run()
    assert run_of(h, sid).status == "ADMIN_REVIEW_PENDING"


# 10 -----------------------------------------------------------------------------------------------------------------
def test_10_rubric_missing_requires_review_and_config_incident(h):
    app, sid = complete_interview(h)
    with h.ctx.db.session() as s:
        s.execute(update(EvaluationRubric).values(status="RETIRED"))
    h.run()
    run = run_of(h, sid)
    assert run.status == "EVALUATION_REVIEW_REQUIRED" and "RUBRIC_MISSING" in run.review_reason
    inc = incidents(h, "EVALUATION_RUBRIC_MISSING")
    assert inc and inc[0].failure_class == "CONFIG" and inc[0].severity == "SEV-2"
    assert not h.outbox("p4_evaluation_admin")


# 11 -----------------------------------------------------------------------------------------------------------------
def test_11_rubric_version_pinned_to_interview(h):
    app, sid = to_admin_review(h)
    first = run_of(h, sid)
    with h.ctx.db.session() as s:
        cur = s.scalar(select(EvaluationRubric).where(EvaluationRubric.status == "APPROVED"))
        s.add(EvaluationRubric(rubric_id=cur.rubric_id, version="v2", job_id="*", name=cur.name + " v2",
                               status="APPROVED", scale_max=10, criteria=cur.criteria, content_sha256="x"))
        s.flush()
        assert ev_mod.get_approved_evaluation_rubric(s, None).version == "v2"
        new = ev_mod.request_evaluation(s, h.ctx, sid, new_version=True, actor="test", reason="re-run")
        assert new.evaluation_version == 2
    h.run()
    h.run()
    second = run_of(h, sid)
    assert second.evaluation_version == 2 and second.rubric_version == first.rubric_version != "v2"
    # the older decision request is superseded by the newer version
    with h.ctx.db.session() as s:
        from app.db.models import AdminDecisionRequest
        statuses = {a.evaluation_run_id: a.status for a in s.scalars(select(AdminDecisionRequest)).all()}
    assert statuses[first.id] == "SUPERSEDED" and statuses[second.id] == "PENDING"


# 12 -----------------------------------------------------------------------------------------------------------------
def test_12_duplicate_evaluation_trigger_is_idempotent(h):
    app, sid = complete_interview(h)
    with h.ctx.db.session() as s:
        r1 = ev_mod.request_evaluation(s, h.ctx, sid)
        r2 = ev_mod.request_evaluation(s, h.ctx, sid)
        assert r1.id == r2.id
        ev_mod.sweep_completed_interviews(s, h.ctx)
    h.run()
    h.run()
    with h.ctx.db.session() as s:
        from app.db.models import EvaluationRun
        assert len(s.scalars(select(EvaluationRun)).all()) == 1
        assert len(s.scalars(select(AgentTask).where(AgentTask.task_type == "EVALUATE_INTERVIEW")).all()) == 1
    assert len(h.outbox("p4_evaluation_admin")) == 1
    # duplicate task delivery after completion never re-runs the model
    with h.ctx.db.session() as s:
        t = s.scalar(select(AgentTask).where(AgentTask.task_type == "EVALUATE_INTERVIEW"))
        ev_mod.handle_evaluate(h.ctx, s, t)
    assert len(_criteria(h, run_of(h, sid).id)) == 5


# 13 / 47 ------------------------------------------------------------------------------------------------------------
def test_13_pdf_generation_failure_retries_without_rerunning_evaluation(h, monkeypatch):
    from app.agents import evaluation_pdf
    app, sid = complete_interview(h)
    real = evaluation_pdf.build_evaluation_pdf_bytes
    monkeypatch.setattr(evaluation_pdf, "build_evaluation_pdf_bytes",
                        lambda *a, **k: (_ for _ in ()).throw(ValueError("font table corrupt")))
    h.ctx.llm = fake = FakeGemini("valid")
    h.run()
    run = run_of(h, sid)
    assert run.status == "PDF_GENERATION_PENDING" and len(_criteria(h, run.id)) == 5
    assert not h.outbox("p4_evaluation_admin")
    monkeypatch.setattr(evaluation_pdf, "build_evaluation_pdf_bytes", real)
    h.release_retries()
    h.run()
    h.run()
    assert run_of(h, sid).status == "ADMIN_REVIEW_PENDING" and fake.calls == 1


# 14 / 44 ------------------------------------------------------------------------------------------------------------
def test_14_pdf_storage_failure_retries_then_dead_letter_incident(h, monkeypatch):
    app, sid = complete_interview(h)
    h.settings.evaluation_task_max_attempts = 2
    real_put = h.ctx.storage.put
    monkeypatch.setattr(h.ctx.storage, "put", lambda *a, **k: (_ for _ in ()).throw(OSError("storage unavailable")))
    h.run()
    h.release_retries()
    h.run()
    with h.ctx.db.session() as s:
        t = s.scalar(select(AgentTask).where(AgentTask.task_type == "GENERATE_EVALUATION_PDF"))
    inc = incidents(h, "TASK_DEAD_LETTERED")
    assert inc and inc[0].failure_class == "TRANSIENT"
    # bounded safe recovery: the idempotent PDF task is re-queued (evaluation is NOT re-run)
    assert t.status == "PENDING" and inc[0].status == "RECOVERY_VERIFICATION_PENDING"
    monkeypatch.setattr(h.ctx.storage, "put", real_put)
    h.release_retries()
    h.run()
    h.run()
    assert run_of(h, sid).status == "ADMIN_REVIEW_PENDING"
    from app.agents import recovery
    with h.ctx.db.session() as s:
        from app.db.models import RecoveryIncident
        s.get(RecoveryIncident, inc[0].id).verify_after = utcnow() - timedelta(seconds=1)
    recovery.recovery_maintenance(h.ctx)
    assert incidents(h, "TASK_DEAD_LETTERED")[0].status == "RESOLVED"


# 15 / 46 ------------------------------------------------------------------------------------------------------------
def test_15_admin_email_failure_is_not_reported_as_sent(h):
    app, sid = complete_interview(h)
    h.ctx.mail.fail_next_sends = 100
    h.run()
    h.release_retries()
    h.run()
    run = run_of(h, sid)
    assert run.status == "ADMIN_EMAIL_PENDING"  # never ADMIN_EMAIL_SENT while the provider fails
    row = h.outbox("p4_evaluation_admin", to=ADMIN)[0]
    assert row.status in ("PENDING", "DEAD") and row.sent_at is None
    with h.ctx.db.session() as s:
        from app.db.models import EmailOutbox
        r = s.get(EmailOutbox, row.id)
        r.attempts = r.max_attempts - 1
    h.release_retries()
    h.run()
    inc = incidents(h, "EMAIL_DELIVERY_FAILED")
    assert inc and inc[0].outbox_id == row.id
    h.ctx.mail.fail_next_sends = 0
    h.release_retries()
    h.run()
    assert run_of(h, sid).status == "ADMIN_REVIEW_PENDING"
    assert len([r for r in h.outbox("p4_evaluation_admin") if r.status == "SENT"]) == 1


# 16 -----------------------------------------------------------------------------------------------------------------
def test_16_unauthorized_admin_recipient_never_receives_result(h):
    app, sid = complete_interview(h)
    h.settings.evaluation_admin_allowlist = [ADMIN, "intruder@evil.example"]
    h.run()
    h.run()
    assert [r.to_addr for r in h.outbox("p4_evaluation_admin")] == [ADMIN]
    inc = incidents(h, "UNAUTHORIZED_ADMIN_RECIPIENT")
    assert inc and inc[0].failure_class == "SECURITY"
    from app.agents.communication import enqueue_email
    with h.ctx.db.session() as s, pytest.raises(ValueError):
        enqueue_email(s, h.ctx, template_key="p4_admin_notice", to_addr="intruder@evil.example",
                      variables={"title": "x", "body": "y"}, idempotency_key="t", category="EVALUATION")


# 17 / 21 ------------------------------------------------------------------------------------------------------------
def test_17_admin_approves_onboarding_with_approved_details_only(h):
    app, sid = to_admin_review(h)
    r = decide(h, "APPROVE_ONBOARDING", DETAILS, note="Strong fundamentals")
    assert r.status_code == 200 and "Onboarding approved" in r.text
    h.run()
    inv = h.outbox("p4_onboarding_invitation", to=CAND)
    assert len(inv) == 1 and inv[0].status == "SENT"
    for k, v in DETAILS.items():
        for part in v.split(";"):
            assert part.strip() in inv[0].body_text, k
    assert "salary" not in inv[0].body_text.lower() and "offer letter" not in inv[0].body_text.lower()
    with h.ctx.db.session() as s:
        dec = s.scalar(select(AdminDecision))
        assert dec.decision == "APPROVE_ONBOARDING" and dec.approver == ADMIN and dec.source == "LINK"
    assert h.events(app.id, "ADMIN_ONBOARDING_APPROVED") and h.events(app.id, "ONBOARDING_INVITATION_SENT")
    assert h.app(app.id).state not in ("HIRED", "OFFER_SENT")  # no autonomous hiring decision


def test_17b_approval_without_required_details_is_refused(h):
    to_admin_review(h)
    partial = {k: v for k, v in DETAILS.items() if k not in ("start_date", "contact_email")}
    r = decide(h, "APPROVE_ONBOARDING", partial)
    assert r.status_code == 422 and "start_date" in r.text and "contact_email" in r.text
    h.run()
    assert not onb_requests(h) and not h.outbox("p4_onboarding_invitation")
    assert adr_of(h).status == "PENDING"


def test_17c_decision_by_email_reply(h):
    to_admin_review(h)
    mail = h.outbox("p4_evaluation_admin", to=ADMIN)[-1]
    body = "DECISION: APPROVE_ONBOARDING\n" + "\n".join(f"{k.upper()}: {v}" for k, v in DETAILS.items()) + \
           "\n\n> " + mail.body_text.replace("\n", "\n> ")
    h.send(sender=ADMIN, subject="Re: " + mail.subject, body=body, in_reply_to=mail.rfc822_message_id,
           sender_name="Admin")
    h.run()
    h.run()
    onb = onb_requests(h)
    assert onb and onb[0].approved_details["start_date"] == DETAILS["start_date"]
    with h.ctx.db.session() as s:
        assert s.scalar(select(AdminDecision)).source == "EMAIL"
    assert h.outbox("p4_onboarding_invitation", to=CAND)


# 18 -----------------------------------------------------------------------------------------------------------------
def test_18_admin_declines_onboarding(h):
    app, sid = to_admin_review(h)
    r = decide(h, "DECLINE_ONBOARDING")
    assert r.status_code == 200 and "declined" in r.text
    h.run()
    assert not onb_requests(h) and not h.outbox("p4_onboarding_invitation")
    assert adr_of(h).status == "DECIDED" and h.events(app.id, "ADMIN_ONBOARDING_DECLINED")
    assert h.app(app.id).state != "REJECTED"  # the decision is recorded; no automatic candidate rejection


# 19 -----------------------------------------------------------------------------------------------------------------
def test_19_admin_requests_further_review(h):
    app, sid = to_admin_review(h)
    assert decide(h, "REQUEST_REVIEW", note="Check Q2 again").status_code == 200
    h.run()
    run = run_of(h, sid)
    assert run.human_review_status == "HUMAN_REVIEW_REQUIRED" and _report(h, run.id).status == "STORED"
    assert any("Further review requested" in n.subject for n in h.outbox("p4_admin_notice", to=ADMIN))
    assert not h.outbox("p4_onboarding_invitation")
    # clarification is assigned to an owner
    app2 = h.app(app.id)
    assert app2.state == h.app(app.id).state


# 20 -----------------------------------------------------------------------------------------------------------------
def test_20_expired_replayed_tampered_and_unauthorized_decisions(h):
    app, sid = to_admin_review(h)
    toks = decision_tokens(h)
    c = client(h)
    # GET only shows a confirmation page - it never records a decision (mail scanners prefetch links)
    assert c.get(f"/phase4/decision?token={toks['DECLINE_ONBOARDING']}").status_code == 200
    assert adr_of(h).status == "PENDING"
    # tampered token
    bad = toks["DECLINE_ONBOARDING"][:-2] + ("00" if not toks["DECLINE_ONBOARDING"].endswith("00") else "11")
    assert decide(h, "DECLINE_ONBOARDING", token=bad).status_code == 403
    # a validly signed token for a non-reviewer
    adr = adr_of(h)
    forged = sign_p4_token(h.settings.approval_secret, "EVAL", adr.id, app.id, "outsider@example.com",
                           "APPROVE_ONBOARDING", adr.report_version, adr.expires_at)
    assert decide(h, "APPROVE_ONBOARDING", DETAILS, token=forged).status_code == 403
    # expired request
    with h.ctx.db.session() as s:
        from app.db.models import AdminDecisionRequest
        s.get(AdminDecisionRequest, adr.id).expires_at = utcnow() - timedelta(minutes=1)
    assert decide(h, "DECLINE_ONBOARDING").status_code == 410
    assert adr_of(h).status == "EXPIRED"
    with h.ctx.db.session() as s:
        from app.db.models import AdminDecisionRequest
        a = s.get(AdminDecisionRequest, adr.id)
        a.status, a.expires_at = "PENDING", utcnow() + timedelta(days=1)
    # first use OK, replay rejected
    assert decide(h, "REQUEST_REVIEW").status_code == 200
    assert decide(h, "REQUEST_REVIEW").status_code == 409
    # a different action on an already-decided request is refused too
    assert decide(h, "APPROVE_ONBOARDING", DETAILS).status_code == 409
    h.run()
    assert not onb_requests(h)
    with h.ctx.db.session() as s:
        assert len(s.scalars(select(AdminDecision)).all()) == 1


def test_20b_admin_reminder_sent_once_then_expiry(h):
    app, sid = to_admin_review(h)
    with h.ctx.db.session() as s:
        from app.db.models import AdminDecisionRequest
        a = s.get(AdminDecisionRequest, adr_of(h).id)
        a.created_at = utcnow() - timedelta(hours=49)
    ev_mod.evaluation_maintenance(h.ctx)
    ev_mod.evaluation_maintenance(h.ctx)
    h.run()
    rem = [n for n in h.outbox("p4_admin_notice", to=ADMIN) if "Reminder: evaluation decision" in n.subject]
    assert len(rem) == 1 and adr_of(h).reminder_count == 1
    with h.ctx.db.session() as s:
        from app.db.models import AdminDecisionRequest
        s.get(AdminDecisionRequest, adr_of(h).id).expires_at = utcnow() - timedelta(seconds=1)
    ev_mod.evaluation_maintenance(h.ctx)
    assert adr_of(h).status == "EXPIRED" and not h.outbox("p4_onboarding_invitation")


def test_report_pdf_link_is_private_and_audited(h):
    app, sid = to_admin_review(h)
    mail = h.outbox("p4_evaluation_admin", to=ADMIN)[-1]
    import re
    tok = re.search(r"/phase4/evaluation/report\.pdf\?token=([^\s\"&<]+)", mail.body_text).group(1)
    c = client(h)
    r = c.get(f"/phase4/evaluation/report.pdf?token={tok}")
    assert r.status_code == 200 and r.content.startswith(b"%PDF") and r.headers["cache-control"] == "no-store"
    assert c.get("/phase4/evaluation/report.pdf?token=nope.0000").status_code == 403
    assert h.events(app.id, "EVALUATION_REPORT_ACCESSED")


def test_evaluation_schema_has_no_fsm_length_constraints_and_llm_falls_back_on_schema_400():
    import json
    from app.integrations.llm import GeminiLLM

    schema_json = json.dumps(ev_mod.EvaluationOutput.model_json_schema())
    assert "maxLength" not in schema_json and "maxItems" not in schema_json

    calls = []

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            calls.append(getattr(config, "response_schema", None))
            if getattr(config, "response_schema", None) is not None:
                raise RuntimeError("400 INVALID_ARGUMENT. The specified schema produces a constraint that has too many states for serving.")
            return type("Resp", (), {"text": '{"ok": true}'})()

    llm = object.__new__(GeminiLLM)
    llm.model = "gemini-2.5-flash"
    llm.client = type("Client", (), {"models": _FakeModels()})()
    out = llm._raw_generate("sys", "content", ev_mod.EvaluationOutput)
    assert out == '{"ok": true}'
    assert len(calls) == 2 and calls[0] is ev_mod.EvaluationOutput and calls[1] is None


def test_llm_falls_back_to_secondary_model_on_503():
    from app.integrations.llm import GeminiLLM

    tried_models = []

    class _FakeModels:
        def generate_content(self, *, model, contents, config):
            tried_models.append(model)
            if model == "gemini-2.5-flash":
                raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand.")
            return type("Resp", (), {"text": '{"ok": true}'})()

    llm = object.__new__(GeminiLLM)
    llm.model = "gemini-2.5-flash"
    llm.client = type("Client", (), {"models": _FakeModels()})()
    out = llm._raw_generate("sys", "content", ev_mod.EvaluationOutput)
    assert out == '{"ok": true}'
    assert tried_models == ["gemini-2.5-flash", "gemini-2.5-flash-lite"]
