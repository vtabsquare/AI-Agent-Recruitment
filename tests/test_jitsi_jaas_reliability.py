"""Interview Workflow Improvements - Phase 4: production Jitsi (JaaS 8x8.vc RS256 / self-hosted HS256), locked-down
embed and no premature session end from iframe events."""
from __future__ import annotations

import base64
import json
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.config import Mode, Settings
from app.db.models import InterviewSession
from app.interview.jitsi import JitsiIntegrationService
from app.interview.live_interview import LIVE, LIVE_ENDED, LiveInterviewService
from tests.live_helpers import booked_session, live_harness

TPL = Path(__file__).resolve().parent.parent / "app" / "web_templates"
APP_ID = "vpaas-magic-cookie-0123456789abcdef"
KID = f"{APP_ID}/a1b2c3"


def _b64d(x: str) -> bytes:
    return base64.urlsafe_b64decode(x + "=" * (-len(x) % 4))


@pytest.fixture
def jaas_key(tmp_path):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    path = tmp_path / "jaas.pk"
    path.write_bytes(pem)
    return path, key.public_key()


def _verify(jwt: str, pub) -> tuple[dict, dict]:
    h, p, sig = jwt.split(".")
    pub.verify(_b64d(sig), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())  # raises if invalid
    return json.loads(_b64d(h)), json.loads(_b64d(p))


def test_provider_resolution(jaas_key):
    path, _ = jaas_key
    base = dict(mode=Mode.SIMULATION)
    assert JitsiIntegrationService(Settings(**base)).provider() == "public"
    assert JitsiIntegrationService(Settings(**base, jitsi_domain="meet.vtab.example")).provider() == "self_hosted"
    st = Settings(**base, jitsi_app_id=APP_ID, jitsi_kid=KID, jitsi_private_key_file=str(path))
    assert JitsiIntegrationService(st).provider() == "jaas"
    assert JitsiIntegrationService(st).domain("meet.jit.si") == "8x8.vc"
    bad = Settings(**base, jitsi_provider="jaas")
    assert any("JITSI_PROVIDER=jaas" in e for e in bad.validate_for_mode())


def test_jaas_rs256_tokens_are_valid_and_role_scoped(jaas_key):
    path, pub = jaas_key
    svc = JitsiIntegrationService(Settings(mode=Mode.SIMULATION, jitsi_app_id=APP_ID, jitsi_kid=KID,
                                           jitsi_private_key_file=str(path)))
    rec = svc.build_join_config(domain="meet.jit.si", room_name="vtab-abc-123", room_closed=False,
                                display_name="VTAB Recruiter", email="rec@example.org", role="proctor")
    cand = svc.build_join_config(domain="meet.jit.si", room_name="vtab-abc-123", room_closed=False,
                                 display_name="Kavya", email="kavya@example.org", role="candidate")
    for cfg in (rec, cand):
        assert cfg.provider == "jaas" and cfg.domain == "8x8.vc"
        assert cfg.api_room == f"{APP_ID}/vtab-abc-123"
        assert cfg.script_url == f"https://8x8.vc/{APP_ID}/external_api.js"
        assert "meet.jit.si" not in cfg.embed_url
    hr, pr = _verify(rec.jwt, pub)
    hc, pc = _verify(cand.jwt, pub)
    assert hr == {"alg": "RS256", "kid": KID, "typ": "JWT"}
    assert pr["sub"] == APP_ID and pr["aud"] == "jitsi" and pr["iss"] == "chat" and pr["room"] == "vtab-abc-123"
    assert pr["context"]["user"]["moderator"] == "true" and pc["context"]["user"]["moderator"] == "false"
    assert pr["context"]["features"]["recording"] == "false"
    assert rec.jwt != cand.jwt and pr["context"]["user"]["id"] != pc["context"]["user"]["id"]
    with pytest.raises(ValueError):
        svc.build_join_config(domain="x", room_name="r", room_closed=True, display_name="a", email="b", role="candidate")


def test_self_hosted_and_public_modes():
    sh = JitsiIntegrationService(Settings(mode=Mode.SIMULATION, jitsi_domain="meet.vtab.example",
                                          jitsi_app_id="vtab", jitsi_jwt_secret="s" * 32))
    cfg = sh.build_join_config(domain="meet.vtab.example", room_name="vtab-r1", room_closed=False,
                               display_name="A", email="a@example.org", role="candidate")
    assert cfg.provider == "self_hosted" and cfg.jwt and json.loads(_b64d(cfg.jwt.split(".")[0]))["alg"] == "HS256"
    assert cfg.script_url == "https://meet.vtab.example/external_api.js" and cfg.api_room == "vtab-r1"
    pub = JitsiIntegrationService(Settings(mode=Mode.SIMULATION)).build_join_config(
        domain="meet.jit.si", room_name="vtab-r2", room_closed=False, display_name="A", email="", role="candidate")
    assert pub.provider == "public" and pub.jwt is None


def test_recruiter_and_candidate_join_independently_with_jaas(make_harness, jaas_key):
    path, pub = jaas_key
    h = live_harness(make_harness, jitsi_app_id=APP_ID, jitsi_kid=KID, jitsi_private_key_file=str(path))
    sid, _ = booked_session(h)
    svc = LiveInterviewService(h.ctx)
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        assert sess.jitsi_domain == "8x8.vc"
        jr = svc.live_state(s, sess, role="recruiter")["jitsi"]
        jc = svc.live_state(s, sess, role="candidate")["jitsi"]
    assert jr["provider"] == jc["provider"] == "jaas"
    assert jr["api_room"] == jc["api_room"] == f"{APP_ID}/{jr['room_name']}"
    assert jr["moderator"] and not jc["moderator"]
    assert _verify(jr["jwt"], pub)[1]["context"]["user"]["moderator"] == "true"
    assert _verify(jc["jwt"], pub)[1]["context"]["user"]["moderator"] == "false"


def test_iframe_leave_events_never_end_the_session(make_harness):
    h = live_harness(make_harness)
    sid, _ = booked_session(h)
    svc = LiveInterviewService(h.ctx)
    with h.ctx.db.session() as s:
        sess = s.get(InterviewSession, sid)
        for role, actor in (("recruiter", "vitabsquare@gmail.com"), ("candidate", "kavya.iyer@example.org")):
            svc.record_presence(s, sess, role=role, state="joined", actor=actor)
        svc.set_meeting_status(s, sess, LIVE, actor="vitabsquare@gmail.com")
        for role, actor in (("recruiter", "vitabsquare@gmail.com"), ("candidate", "kavya.iyer@example.org")):
            svc.record_presence(s, sess, role=role, state="left", actor=actor)
        assert sess.meeting_status == LIVE and not sess.jitsi_room_closed
        svc.record_presence(s, sess, role="candidate", state="joined", actor="kavya.iyer@example.org")
        assert svc.live_state(s, sess, role="candidate")["jitsi"] is not None  # the room can be rejoined
        svc.end_interview(s, sess, actor="vitabsquare@gmail.com")
        assert sess.meeting_status == LIVE_ENDED


def test_embed_is_locked_down_and_ready_to_close_does_not_end_interview():
    common = (TPL / "_live_common.html").read_text(encoding="utf-8")
    for needle in ("disableDeepLinking: true", "deeplinking: { disabled: true", "disableInviteFunctions: true",
                   "MOBILE_APP_PROMO: false", "SHOW_PROMOTIONAL_CLOSE_PAGE: false", "enableClosePage: false",
                   '{ key: "hangup", preventExecution: true }', "j.script_url", "j.api_room"):
        assert needle in common, needle
    assert "__vtabInterviewEnded" in common  # readyToClose -> auto-rejoin while the interview is open
    rec = (TPL / "live_recruiter.html").read_text(encoding="utf-8")
    assert '$("endBtn").click(); }' not in rec.split("readyToClose", 1)[1].split("\n", 1)[0]
    assert "__vtabInterviewEnded = true" in rec
    assert "__vtabInterviewEnded = true" in (TPL / "live_candidate.html").read_text(encoding="utf-8")
