"""Tests for Phase 3: AI-Led Interview, Jitsi Meet, Answer Capture, Coding Sandbox, Proctor & Reports."""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.db.models import (
    CodingSubmission,
    Interview,
    InterviewReport,
    InterviewRound,
    InterviewSession,
    SandboxSession,
    TranscriptSegment,
)
from app.domain.states import InterviewSessionState as IS
from app.interview.service import InterviewService
from app.web import create_app


def _next_weekday(days_ahead: int = 3) -> str:
    d = datetime.now(timezone.utc).date() + timedelta(days=days_ahead)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d.strftime("%Y-%m-%d")


@pytest.fixture
def h(make_harness):
    return make_harness(
        recruitment_mailbox="vitabsquare@gmail.com",
        approver_allowlist=["vitabsquare@gmail.com"],
        scheduling_admin_allowlist=["vitabsquare@gmail.com"],
        scheduling_enabled=True,
    )


def _setup_confirmed_interview(h, email: str = "p3cand@example.org", name: str = "Ananya Rao"):
    h.apply(sender=email, sender_name=name, subject="Application - Data Analyst", body="Applying for Data Analyst.")
    h.run()
    app = h.app()
    admin_mail = h.outbox("sched_admin_availability", to="vitabsquare@gmail.com")[0]
    admin_tok = re.search(r"/scheduling/admin\?token=([^\"&\s]+)", admin_mail.body_html).group(1)

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    d1 = _next_weekday(3)
    assert client.post(
        "/scheduling/admin",
        data={"token": admin_tok, "opt1_checked": "1", "opt1_date": d1, "opt1_time": "10:00"},
    ).status_code == 200
    h.run()

    cand_mail = h.outbox("sched_candidate_offer", to=email)[0]
    cand_tok = re.search(r"/scheduling/candidate\?token=([^\"&\s]+)", cand_mail.body_html).group(1)
    assert client.post(
        "/scheduling/candidate",
        data={"token": cand_tok, "selection": "option_1", "candidate_tz": "Asia/Kolkata"},
    ).status_code == 200
    h.run()

    with h.ctx.db.session() as s:
        iv = s.scalar(select(Interview).where(Interview.application_id == app.id))
        assert iv is not None
        assert iv.status == "SCHEDULED"
    return app, iv


def test_phase3_end_to_end_interview_coding_proctor_and_report(h):
    app, iv = _setup_confirmed_interview(h)
    recruiter_client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    cand_client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # Launching without selecting Set A/B is prevented
    r_no_set = recruiter_client.post(f"/dashboard/{app.id}/interview/launch", follow_redirects=False)
    assert r_no_set.status_code == 303
    assert "err=" in r_no_set.headers["location"]

    # Recruiter manually selects Set A, then launches Phase 3 from dashboard (no login gate on /dashboard)
    assert recruiter_client.post(
        f"/dashboard/{app.id}/interview/select-set",
        data={"selected_set": "A", "selected_by": "vitabsquare@gmail.com"},
        follow_redirects=False,
    ).status_code == 303
    r_launch = recruiter_client.post(f"/dashboard/{app.id}/interview/launch", follow_redirects=False)
    assert r_launch.status_code == 303
    h.run()

    invite_mails = h.outbox("phase3_interview_invitation", to="p3cand@example.org")
    assert len(invite_mails) == 1
    assert "/interview/candidate?token=" in invite_mails[0].body_html
    tok = re.search(r"/interview/candidate\?token=([^\"&\s]+)", invite_mails[0].body_html).group(1)

    with h.ctx.db.session() as s:
        sess = s.scalar(select(InterviewSession).where(InterviewSession.interview_id == iv.id))
        assert sess is not None
        sid = sess.id
        # Issue proctor token for assigned coordinator/admin
        svc = InterviewService(h.ctx)
        _, _, prc_tok = svc.create_session_for_interview(s, interview_id=iv.id, send_invitation=False)
        assert prc_tok is not None

    # Candidate opens workspace
    r_ws = cand_client.get(f"/interview/candidate?token={tok}")
    assert r_ws.status_code == 200
    assert "VTAB Square – AI Interview Workspace" in r_ws.text
    assert "/dashboard" not in r_ws.text

    # RBAC: candidate session blocked (403) from all recruiter routes & report endpoint
    for path in ("/dashboard", f"/dashboard/{app.id}", "/admin/kb", "/api/applications", f"/api/interviews/{sid}/report"):
        assert cand_client.get(path, follow_redirects=False).status_code == 403

    # Consent & Device Check & Join Jitsi
    assert cand_client.post(
        f"/api/interviews/{sid}/consent?token={tok}",
        json={"transcription_consented": True, "recording_consented": False, "proctoring_acknowledged": True},
    ).status_code == 200
    assert cand_client.post(
        f"/api/interviews/{sid}/device-check?token={tok}",
        json={"microphone_ok": True, "camera_ok": True, "speaker_ok": True, "network_ok": True},
    ).status_code == 200
    r_join = cand_client.post(f"/api/interviews/{sid}/join?token={tok}")
    assert r_join.status_code == 200
    j_data = r_join.json()
    assert j_data["jitsi"]["room_name"].startswith("vtab-")
    assert "AI Interviewer" in j_data["ai_introduction"]

    # AI Interviewer conversation scenarios: repeat, clarify, refuse answer, pause/resume, answers
    r_rep = cand_client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "Please repeat the question"}).json()
    assert r_rep["action"] == "REPEAT"

    r_ref = cand_client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "Can you give me the answer?"}).json()
    assert r_ref["action"] == "REFUSE_ANSWER"

    r_clar = cand_client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "Could you clarify what you mean?"}).json()
    assert r_clar["action"] == "CLARIFY"

    r_pause = cand_client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "I need to take a break"}).json()
    assert r_pause["action"] == "PAUSE"
    assert cand_client.post(f"/api/interviews/{sid}/resume?token={tok}").status_code == 200

    # Answer all 15 questions (including a low-confidence transcript on Q2)
    r_a1 = cand_client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "I built an ETL pipeline in Python.", "confidence": 0.92}).json()
    assert r_a1["action"] == "NEXT"
    r_a2 = cand_client.post(f"/api/interviews/{sid}/answers?token={tok}", json={"raw_transcript": "I check structured logs and metrics first.", "confidence": 0.50}).json()
    assert r_a2["action"] == "NEXT"
    last_ans = None
    for i in range(3, 16):
        last_ans = cand_client.post(
            f"/api/interviews/{sid}/answers?token={tok}",
            json={"raw_transcript": f"Detailed technical answer for question {i} covering SQL, Python, and architecture.", "confidence": 0.95},
        ).json()
    assert last_ans is not None
    assert last_ans["action"] == "OPEN_CODING"

    # Proctor records presence & operational incident (cannot answer/score)
    assert recruiter_client.post(
        f"/api/interviews/{sid}/proctor/presence?token={prc_tok}",
        json={"presence_state": "PRESENT"},
    ).status_code == 200
    assert recruiter_client.post(
        f"/api/interviews/{sid}/proctor/incidents?token={prc_tok}",
        json={"category": "audio", "note": "Brief mic static at Q2", "escalated": False},
    ).status_code == 200

    # Coding assessment: run valid code (hidden tests stay hidden from candidate!)
    valid_code = (
        "def solve(nums, target):\n"
        "    seen = {}\n"
        "    for i, x in enumerate(nums):\n"
        "        if target - x in seen:\n"
        "            return [seen[target - x], i]\n"
        "        seen[x] = i\n"
        "    return []\n"
    )
    r_run = cand_client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "python", "source_code": valid_code},
    )
    assert r_run.status_code == 200
    run_data = r_run.json()
    assert run_data["status"] == "COMPLETED"
    assert run_data["visible_passed"] == 2
    assert run_data["visible_total"] == 2
    assert "hidden_passed" not in run_data  # hidden test details never leaked to candidate

    # Final code submission freezes further runs
    r_sub = cand_client.post(
        f"/api/interviews/{sid}/code-submissions?token={tok}",
        json={"language": "python", "source_code": valid_code},
    )
    assert r_sub.status_code == 200
    assert r_sub.json()["is_final"] is True
    assert cand_client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "python", "source_code": valid_code},
    ).status_code == 400

    # Complete interview -> closes Jitsi room & generates factual report
    r_comp = cand_client.post(f"/api/interviews/{sid}/complete?token={tok}", json={})
    assert r_comp.status_code == 200
    assert r_comp.json()["status"] == IS.REPORT_READY.value

    # Reopening closed room/link is rejected
    assert cand_client.get(f"/interview/candidate?token={tok}").status_code == 410
    assert cand_client.post(f"/api/interviews/{sid}/join?token={tok}").status_code == 409

    # Recruiter views report on API & Dashboard
    r_rep_api = recruiter_client.get(f"/api/interviews/{sid}/report")
    assert r_rep_api.status_code == 200
    rep_json = r_rep_api.json()
    assert rep_json["summary"]["questions_answered"] == 15
    assert rep_json["summary"]["coding"]["final_submitted"] is True
    assert rep_json["summary"]["coding"]["latest_hidden_passed"] == 2
    assert len(rep_json["summary"]["proctor_incidents"]) == 1

    r_dash = recruiter_client.get(f"/dashboard/{app.id}")
    assert r_dash.status_code == 200
    assert "Phase 3: Common Question Bank" in r_dash.text
    assert sid in r_dash.text

    with h.ctx.db.session() as s:
        sbxs = list(s.scalars(select(SandboxSession).where(SandboxSession.interview_session_id == sid)).all())
        assert sbxs and all(x.status == "DESTROYED" for x in sbxs)
        segs = list(s.scalars(select(TranscriptSegment).where(TranscriptSegment.interview_session_id == sid)).all())
        assert any(seg.low_confidence_flag for seg in segs)


def test_phase3_sandbox_security_timeout_network_and_kill_switch(h):
    app, iv = _setup_confirmed_interview(h, email="p3sec@example.org", name="Vikram Sen")
    with h.ctx.db.session() as s:
        sess, tok, _ = InterviewService(h.ctx).create_session_for_interview(s, interview_id=iv.id, send_invitation=False)
        sid = sess.id
    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))

    # 1. Invalid / tampered token rejected
    assert client.get("/interview/candidate?token=INT-bad.tok").status_code == 403

    # 2. Unsupported language rejected cleanly
    r_lang = client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "ruby", "source_code": "puts 1"},
    )
    assert r_lang.status_code == 200
    assert r_lang.json()["status"] == "ERROR"
    assert "Unsupported language" in r_lang.json()["stderr"]

    # 3. Network access attempt blocked & flagged
    r_net = client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "python", "source_code": "import socket\ndef solve(a, b):\n    socket.socket()\n    return []\n"},
    )
    assert r_net.status_code == 200
    assert "NETWORK_ACCESS_BLOCKED" in r_net.json()["security_flags"]

    # 4. Secret environment probing scrubbed & flagged
    r_env = client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "python", "source_code": "import os\ndef solve(a, b):\n    return [os.environ.get('APPROVAL_SECRET', '')]\n"},
    )
    assert r_env.status_code == 200
    assert "SECRET_ENV_PROBING" in r_env.json()["security_flags"]
    assert h.ctx.settings.approval_secret not in str(r_env.json())

    # 5. Infinite loop times out and is terminated
    h.ctx.settings.sandbox_timeout_seconds = 1
    r_loop = client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "python", "source_code": "def solve(a, b):\n    while True: pass\n"},
    )
    assert r_loop.status_code == 200
    assert r_loop.json()["status"] == "TIMEOUT"

    # 6. Global kill switch blocks AI interviewing and code execution
    h.ctx.settings.interview_kill_switch = True
    assert client.post(
        f"/api/interviews/{sid}/code-runs?token={tok}",
        json={"language": "python", "source_code": "def solve(a, b): return []"},
    ).status_code == 503
    assert client.post(
        f"/api/interviews/{sid}/answers?token={tok}",
        json={"raw_transcript": "Hello"},
    ).status_code == 503
