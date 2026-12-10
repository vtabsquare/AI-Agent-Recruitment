"""Review Update Part 2 - consolidated evaluation e-mail (Section 4), AI Auto-Pilot (Section 5) and optional manual
evaluation (Section 6C)."""
from __future__ import annotations

import re
from datetime import timedelta

import pytest
from sqlalchemy import select, update

from app.agents import evaluation as ev_mod
from app.agents.onboarding_workflow import get_workflow_state
from app.config import Settings
from app.db.models import AdminDecisionRequest, EmailOutbox, InterviewReport, InterviewSession, utcnow
from app.interview.autopilot import weighted_evaluation
from app.interview.consolidated_email import sweep_delayed
from app.services.approvals import verify_p4_token
from tests.phase4_helpers import (
    ADMIN, CAND, HARNESS_KW, FakeGemini, client, complete_interview, run_of, to_admin_review,
)

LEGACY_EVAL_TEMPLATES = ("phase3_admin_report", "live_evaluation_report", "p4_evaluation_admin")
SECTIONS = ("1. CANDIDATE INFORMATION", "2. TECHNICAL EVALUATION", "3. PREVIOUS WORK EXPERIENCE",
            "4. OVERALL EVALUATION", "5. AI RECOMMENDATION", "6. RECRUITER REVIEW")
KW = {**HARNESS_KW, "consolidated_evaluation_email": True, "ai_manual_review_threshold_pct": 60.0,
      "ai_auto_select_threshold_pct": 95.0}


@pytest.fixture
def h(make_harness):
    return make_harness(**KW)


def _eval_mails(h):
    return h.outbox("consolidated_evaluation")


def _legacy(h):
    return [r for t in LEGACY_EVAL_TEMPLATES for r in h.outbox(t)]


def _wf(h, app_id):
    return get_workflow_state(h.app(app_id))


# ------------------------------------------------------------------------------------------- Section 4
def test_exactly_one_consolidated_email_with_six_sections_pdfs_and_no_duplicates(h):
    app, sid = to_admin_review(h, weak_second=False)
    mails = _eval_mails(h)
    assert len(mails) == 1 and not _legacy(h), [m.template_key for m in h.outbox()]
    m = mails[0]
    assert m.to_addr == ADMIN and m.status == "SENT"
    for sec in SECTIONS:
        assert sec in m.body_text, sec
    for frag in ("Technical Knowledge", "Practical Skills", "Problem-Solving", "Total score", "Average score",
                 "Performance category", "Rubric score (Ph. 4)", "Moved to Manual Review", "EVAL-DECISION-TOKEN"):
        assert frag in m.body_text, frag
    assert "Education" not in m.body_text.split("4. OVERALL EVALUATION")[0]  # education is not a scored section
    assert ("Recommended" in m.subject or "Recommended" in m.body_text) and len(m.body_text) < 3000  # compact
    names = sorted(a["filename"] for a in m.attachment_paths)
    assert names[0].startswith("evaluation_") and names[1].startswith("live_interview_report_")
    assert "6. RECRUITER REVIEW" in m.body_html and "Review on the dashboard" in m.body_html
    run = run_of(h, sid)
    assert run.status == "ADMIN_REVIEW_PENDING"  # the on-sent hook still drives the Phase 4 state machine

    # retries / re-runs never send a second e-mail
    c = client(h)
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        from app.interview.live_interview import LiveInterviewService
        LiveInterviewService(h.ctx).generate_live_report(s, sess, actor="retry")
        ev_mod.request_evaluation(s, h.ctx, sid, new_version=True, actor="test", reason="re-run")
    h.run()
    h.run()
    assert run_of(h, sid).evaluation_version == 2 and run_of(h, sid).status == "ADMIN_REVIEW_PENDING"
    assert len(_eval_mails(h)) == 1 and not _legacy(h)
    assert c.get(f"/dashboard/{app.id}").status_code == 200


def test_decision_links_in_the_consolidated_email_still_work(h):
    to_admin_review(h, weak_second=False)
    m = _eval_mails(h)[0]
    toks = {}
    for t in re.findall(r"/phase4/decision\?token=([^\s\"&<]+)", m.body_text):
        toks[verify_p4_token(h.settings.approval_secret, t, check_expiry=False).action] = t
    assert set(toks) == {"APPROVE_ONBOARDING", "DECLINE_ONBOARDING", "REQUEST_REVIEW", "REQUEST_CLARIFICATION"}
    r = client(h).post("/phase4/decision", data={"token": toks["DECLINE_ONBOARDING"], "confirm": "yes"})
    assert r.status_code == 200
    with h.ctx.db.session() as s:
        assert s.scalars(select(AdminDecisionRequest)).first().status == "DECIDED"


def test_phase4_disabled_sends_the_single_email_from_live_data(make_harness):
    h = make_harness(**{**KW, "evaluation_enabled": False})
    app, sid = complete_interview(h, weak_second=False)
    h.run()
    mails = _eval_mails(h)
    assert len(mails) == 1 and not _legacy(h)
    assert all(sec in mails[0].body_text for sec in SECTIONS)
    assert "EVAL-DECISION-TOKEN" not in mails[0].body_text and "Rubric score" not in mails[0].body_text
    assert [a["filename"] for a in mails[0].attachment_paths] == [f"live_interview_report_{sid}.pdf"]


def test_phase4_review_required_falls_back_to_one_email_without_extra_notice(h):
    app, sid = complete_interview(h)
    h.ctx.llm = FakeGemini("malformed")
    h.run()
    h.run()
    assert run_of(h, sid).status == "EVALUATION_REVIEW_REQUIRED"
    mails = _eval_mails(h)
    assert len(mails) == 1 and "needs human review" in mails[0].body_text
    assert not _legacy(h) and not h.outbox("p4_admin_notice")


def test_phase4_delayed_fallback_then_completion_sends_nothing_more(h):
    app, sid = complete_interview(h, weak_second=False)
    with h.ctx.db.session() as s:
        s.execute(update(InterviewSession).where(InterviewSession.id == sid)
                  .values(live_ended_at=utcnow() - timedelta(minutes=45)))
        assert sweep_delayed(s, h.ctx) == 1
        assert sweep_delayed(s, h.ctx) == 0
    assert len(_eval_mails(h)) == 1 and "still in progress" in _eval_mails(h)[0].body_text
    h.run()
    h.run()
    assert run_of(h, sid).status == "ADMIN_REVIEW_PENDING"
    assert len(_eval_mails(h)) == 1 and not _legacy(h)


# ------------------------------------------------------------------------------------------- Section 5
def test_score_above_70_auto_selects_and_sends_selected_email(make_harness):
    h = make_harness(**{**HARNESS_KW, "consolidated_evaluation_email": True,
                        "ai_manual_review_threshold_pct": 60.0, "ai_auto_select_threshold_pct": 70.0})
    app, sid = complete_interview(h, weak_second=False)
    h.run()
    h.run()
    wf = _wf(h, app.id)
    assert wf["ai_evaluation"]["overall_pct"] > 70.0
    assert wf["ai_evaluation"]["route"] == "AI_SELECTED"
    assert wf["status"] in ("Selected", "Documents Pending") and wf.get("selected_at")
    assert len(h.outbox("candidate_selected")) == 1
    assert not h.outbox("candidate_rejected")


def test_score_60_to_70_moves_to_manual_review_with_positive_and_negative_feedback(make_harness):
    h = make_harness(**{**HARNESS_KW, "consolidated_evaluation_email": True,
                        "ai_manual_review_threshold_pct": 60.0, "ai_auto_select_threshold_pct": 95.0})
    app, sid = to_admin_review(h, weak_second=False)
    wf = _wf(h, app.id)
    assert wf["status"] == "Manual Review" and wf["ai_evaluation"]["route"] == "MANUAL_REVIEW"
    assert wf["ai_evaluation"]["strengths"] and wf["ai_evaluation"]["weaknesses"]
    c = client(h)
    page = c.get(f"/dashboard/{app.id}").text
    assert 'id="ai-evaluation"' in page and "Technical Skills" in page and "Communication [Low Weight]" in page
    assert "Positive Points (Strengths)" in page and "Negative Points (Weaknesses)" in page
    assert "AI Recommendation" in page and "Manual evaluation (optional)" in page
    assert "Manual Review" in c.get("/dashboard").text
    assert not h.outbox("candidate_selected") and not h.outbox("candidate_rejected")


def test_score_below_60_auto_marks_not_selected_and_sends_rejection_email(make_harness):
    h = make_harness(**{**HARNESS_KW, "consolidated_evaluation_email": True,
                        "ai_manual_review_threshold_pct": 60.0, "ai_auto_select_threshold_pct": 70.0})
    app, sid = complete_interview(h, weak_second=True)
    h.run()
    h.run()
    wf = _wf(h, app.id)
    assert wf["ai_evaluation"]["overall_pct"] < 60.0
    assert wf["ai_evaluation"]["route"] == "AI_NOT_RECOMMENDED"
    assert wf["status"] == "Rejected"
    assert len(h.outbox("candidate_rejected")) == 1
    assert not h.outbox("candidate_selected")
    assert len(_eval_mails(h)) == 1


def _q(section, marks, words=40, status="ANSWERED", mode="VERBAL"):
    return {"section": section, "marks": marks, "status": status, "question_mode": mode,
            "candidate_answer": " ".join(["word"] * words)}


def test_holistic_weighting_scenario_b(h):
    st = h.settings
    st.ai_communication_max_impact_pct = 2.0
    strong_tech_weak_comm = [_q("TECHNICAL", 9, 4), _q("TECHNICAL", 8, 4), _q("SCENARIO", 9, 4),
                             _q("EXPERIENCE_PROJECT", 8, 5), _q("PROBLEM_SOLVING", 9, 5), _q("PROBLEM_SOLVING", 4, 5)]
    a = weighted_evaluation(strong_tech_weak_comm, st, education={"degree": "PhD"})
    assert a["recommendation"] == "Recommended" and a["route"] in ("AI_SELECTED", "MANUAL_REVIEW")
    assert a["overall_pct"] >= a["core_pct"] - st.ai_communication_max_impact_pct
    assert a["overall_pct"] > a["weighted_pct"]  # the communication penalty was capped
    assert a["performance_category"] in ("Excellent", "Good")
    assert weighted_evaluation(strong_tech_weak_comm, st, education=None)["overall_pct"] == a["overall_pct"]
    assert next(c for c in a["categories"] if c["key"] == "education")["weight"] == 0

    weak_tech_strong_soft = [_q("TECHNICAL", 3, 90), _q("TECHNICAL", 3, 90), _q("EXPERIENCE_PROJECT", 10, 90),
                             _q("EXPERIENCE_PROJECT", 10, 90), _q("PROBLEM_SOLVING", 10, 90)]
    b = weighted_evaluation(weak_tech_strong_soft, st)
    assert b["recommendation"] != "Recommended"  # soft skills never hide a core technical failure
    assert b["overall_pct"] <= b["core_pct"] + st.ai_communication_max_impact_pct

    assert weighted_evaluation([], st)["route"] == "INSUFFICIENT_EVIDENCE"
    poor = weighted_evaluation([_q("TECHNICAL", 1), _q("PROBLEM_SOLVING", 2)], st)
    assert poor["recommendation"] == "Not Recommended" and poor["performance_category"] == "Poor"


def test_threshold_setting_validation(monkeypatch):
    monkeypatch.setenv("AI_MANUAL_REVIEW_THRESHOLD_PCT", "150")
    assert Settings.from_env().ai_manual_review_threshold_pct == 60.0
    monkeypatch.setenv("AI_MANUAL_REVIEW_THRESHOLD_PCT", "62")
    assert Settings.from_env().ai_manual_review_threshold_pct == 62.0
    s = Settings(ai_manual_review_threshold_pct=120.0)
    assert any("AI_MANUAL_REVIEW_THRESHOLD_PCT" in e for e in s.validate_for_mode())
    s = Settings(ai_manual_review_threshold_pct=75.0, ai_auto_select_threshold_pct=70.0)
    assert any("AI_AUTO_SELECT_THRESHOLD_PCT" in e for e in s.validate_for_mode())
    s = Settings(ai_weight_communication=50.0)
    assert any("AI_WEIGHT_COMMUNICATION" in e for e in s.validate_for_mode())


# ------------------------------------------------------------------------------------------- Section 6C
def _manual(c, app_id, sid, **data):
    return c.post(f"/dashboard/{app_id}/manual-evaluation", data={"session_id": sid, **data},
                  follow_redirects=False)


def test_manual_evaluation_override_and_approval_starts_document_verification(h):
    app, sid = to_admin_review(h, weak_second=False)
    c = client(h)
    r = _manual(c, app.id, sid, reviewed_by="intruder@example.com", recommendation_override="Hold",
                final_decision="APPROVE")
    assert r.status_code == 403 and not h.outbox("candidate_selected")
    r = _manual(c, app.id, sid, reviewed_by=ADMIN, performance_category="Good", feedback="Solid SQL depth.",
                recommendation_override="Hold", final_decision="APPROVE")
    assert r.status_code == 303 and "msg=" in r.headers["location"]
    wf = _wf(h, app.id)
    me = wf["manual_evaluation"]
    assert me["performance_category"] == "Good" and me["recommendation_override"] == "Hold" and me["overridden"]
    assert me["final_decision"] == "Approved / Selected" and wf["selected_at"] and wf["status"] == "Documents Pending"
    assert h.outbox("candidate_selected", to=CAND) and h.outbox("candidate_doc_verification", to=CAND)
    with h.ctx.db.session() as s:
        rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sid))
        assert rep.recruiter_review["performance_category"] == "Good"
        assert rep.recruiter_review["final_decision"] == "Approved / Selected"
        assert s.scalars(select(AdminDecisionRequest)).first().status == "DECIDED"  # e-mail links closed
    page = c.get(f"/dashboard/{app.id}").text
    assert "Manual evaluation</strong> by" in page and "Completed - Approved / Selected" in page
    r = _manual(c, app.id, sid, reviewed_by=ADMIN, final_decision="REJECT")
    assert r.status_code == 303 and "err=" in r.headers["location"] and not h.outbox("candidate_rejected")


def test_manual_hold_then_reject_and_feedback_only(h):
    app, sid = to_admin_review(h, weak_second=False)
    c = client(h)
    assert _manual(c, app.id, sid, reviewed_by="any.recruiter@example.com",
                   feedback="Good communication.").status_code == 303  # feedback needs no special rights
    assert _manual(c, app.id, sid, reviewed_by=ADMIN, final_decision="HOLD").status_code == 303
    wf = _wf(h, app.id)
    assert wf["status"] == "On Hold" and not h.outbox("candidate_rejected") and not h.outbox("candidate_selected")
    assert _manual(c, app.id, sid, reviewed_by=ADMIN, final_decision="REJECT").status_code == 303
    wf = _wf(h, app.id)
    assert wf["rejected_at"] and wf["manual_evaluation"]["final_decision"] == "Rejected"
    assert h.outbox("candidate_rejected", to=CAND)
    # a recruiter decision is never overwritten by a later AI routing pass
    with h.ctx.db.session() as s:
        from app.interview.live_interview import LiveInterviewService
        LiveInterviewService(h.ctx).generate_live_report(s, s.get(InterviewSession, sid), actor="retry")
    assert _wf(h, app.id)["status"] == "Rejected"
    with h.ctx.db.session() as s:
        n = len(s.scalars(select(EmailOutbox).where(EmailOutbox.template_key == "consolidated_evaluation")).all())
    assert n == 1
