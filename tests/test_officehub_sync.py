"""Accepted internship offers are sent, signed, to OfficeAgent360 (faked here with an in-memory HTTP transport)."""
from __future__ import annotations

import hashlib
import hmac
import json
import re

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.db.models import AgentTask, Application, CandidateOfferLetter, CandidatePolicyAgreement, utcnow
from app.integrations import officehub
from tests.phase4_helpers import HARNESS_KW
from tests.test_offer_letter_workflow import SAMPLE_PDF, _advance_to_verified_docs, _auth_client

SECRET = "test-sync-secret-0123456789-abcdefghijklmnop"
URL = "https://officehub.test"


class FakeOfficeHub:
    """Answers like OfficeAgent360's /api/integrations/onboarding/intern and remembers what it was sent."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.answers: list[tuple[int, dict]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        status, body = self.answers.pop(0) if self.answers else (
            201, {"success": True, "employee_id": "EMP101", "intern_id": "INT-EMP101", "created": True,
                  "office_email_pending": True, "salaries_to_enter": ["paid", "probation", "postprob"]})
        return httpx.Response(status, json=body)

    def last_body(self) -> dict:
        return json.loads(self.requests[-1].content)


@pytest.fixture
def fake(monkeypatch):
    hub = FakeOfficeHub()
    real_client = httpx.Client
    monkeypatch.setattr(officehub.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(hub)))
    return hub


def _harness(make_harness, tmp_path, **extra):
    pol = tmp_path / "policies"
    pol.mkdir(exist_ok=True)
    (pol / "Code_of_Conduct.pdf").write_bytes(SAMPLE_PDF)
    kw = {**HARNESS_KW, "ai_autopilot_enabled": False, "policy_documents_dir": pol,
          "officehub_sync_url": URL, "officehub_sync_secret": SECRET}
    kw.update(extra)
    return make_harness(**kw)


def _make_internship(h, app_id):
    """The test candidate's policy terms, as an internship with real amounts for two phases."""
    with h.ctx.db.session() as s:
        pa = s.scalars(select(CandidatePolicyAgreement).where(CandidatePolicyAgreement.application_id == app_id)
                       .order_by(CandidatePolicyAgreement.policy_version.desc())).first()
        assert pa is not None
        terms = dict(pa.terms_json or {})
        terms.update({"employment_type": "Internship", "internship_months": 3, "internship_compensation": "Unpaid",
                      "training_months": 2, "stipend": "Rs. 8,000 / month", "probation_months": 4,
                      "probation_salary": "15000", "post_probation_months": 5,
                      "post_probation_salary": "As per VTAB Square post-probation structure"})
        pa.terms_json = terms
        flag_modified(pa, "terms_json")


def _accept(h, c, app):
    body = h.outbox("candidate_offer_letter")[0].body_text
    accept_url = re.search(r"ACCEPT OFFER:\s*(\S+)", body).group(1)
    path = accept_url.split("8000", 1)[1] if "8000" in accept_url else accept_url
    assert c.get(path).status_code == 200
    h.run()


def _sync_state(h, app_id):
    with h.ctx.db.session() as s:
        return dict(s.get(Application, app_id).profile_snapshot["onboarding_workflow"].get("officehub_sync") or {})


def _run_due_tasks_now(h):
    with h.ctx.db.session() as s:
        for t in s.scalars(select(AgentTask).where(AgentTask.task_type == officehub.TASK_TYPE,
                                                   AgentTask.status == "PENDING")).all():
            t.next_run_at = utcnow()
    h.run()


def test_accepted_internship_is_sent_signed_and_ids_are_stored(make_harness, tmp_path, fake):
    h = _harness(make_harness, tmp_path)
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)
    _make_internship(h, app.id)
    _accept(h, c, app)

    assert len(fake.requests) == 1
    req = fake.requests[0]
    assert str(req.url) == URL + officehub.SYNC_PATH
    ts = req.headers[officehub.TIMESTAMP_HEADER]
    expected = "sha256=" + hmac.new(SECRET.encode(), f"{ts}.".encode() + req.content, hashlib.sha256).hexdigest()
    assert req.headers[officehub.SIGNATURE_HEADER] == expected

    body = fake.last_body()
    with h.ctx.db.session() as s:
        offer = s.scalars(select(CandidateOfferLetter).where(CandidateOfferLetter.application_id == app.id)).one()
        assert body["offer_id"] == offer.id
    assert body["application_id"] == app.id
    assert body["employment_type"] == "Internship"
    assert body["joining_date"] == "2027-02-01"
    assert body["candidate"]["name"] == "Priya Raman"
    assert body["candidate"]["email"]
    assert body["terms"]["probation_salary"] == "15000"
    assert body["terms"]["training_months"] == 2
    # identity documents and unrelated policy terms stay in the onboarding app
    assert "aadhaar" not in json.dumps(body).lower()
    assert set(body["terms"]) <= set(officehub.TERM_KEYS)

    state = _sync_state(h, app.id)
    assert state["status"] == "SYNCED"
    assert state["employee_id"] == "EMP101" and state["intern_id"] == "INT-EMP101"
    assert state["office_email_pending"] is True

    dash = c.get(f"/dashboard/{app.id}").text
    assert "OfficeAgent360 intern:" in dash and "INT-EMP101" in dash and "office email" in dash

    # A second click on ACCEPT OFFER sends nothing more
    _accept(h, c, app)
    assert len(fake.requests) == 1


def test_officehub_down_is_retried_then_synced(make_harness, tmp_path, fake):
    h = _harness(make_harness, tmp_path)
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)
    _make_internship(h, app.id)
    fake.answers.append((503, {"success": False, "error": "maintenance"}))
    _accept(h, c, app)

    state = _sync_state(h, app.id)
    assert state["status"] == "RETRYING" and "503" in state["error"]
    with h.ctx.db.session() as s:
        task = s.scalars(select(AgentTask).where(AgentTask.task_type == officehub.TASK_TYPE)).one()
        assert task.status == "PENDING" and task.attempts == 1
    # the candidate's own progress is unaffected
    with h.ctx.db.session() as s:
        assert s.get(Application, app.id).profile_snapshot["onboarding_workflow"]["status"] == "Onboarded"

    _run_due_tasks_now(h)
    assert len(fake.requests) == 2
    assert _sync_state(h, app.id)["status"] == "SYNCED"


def test_refused_request_is_not_retried_and_can_be_retried_from_dashboard(make_harness, tmp_path, fake):
    h = _harness(make_harness, tmp_path)
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)
    _make_internship(h, app.id)
    fake.answers.append((409, {"success": False, "error": "Couldn't create the employee: duplicate"}))
    _accept(h, c, app)

    state = _sync_state(h, app.id)
    assert state["status"] == "FAILED" and "duplicate" in state["error"]
    _run_due_tasks_now(h)
    assert len(fake.requests) == 1  # a 4xx isn't retried by itself

    dash = c.get(f"/dashboard/{app.id}").text
    assert "/officehub-sync/retry" in dash
    assert c.post(f"/dashboard/{app.id}/officehub-sync/retry", follow_redirects=False).status_code == 303
    h.run()
    assert len(fake.requests) == 2
    assert _sync_state(h, app.id)["status"] == "SYNCED"
    assert "/officehub-sync/retry" not in c.get(f"/dashboard/{app.id}").text


def test_not_configured_records_why_and_sends_nothing(make_harness, tmp_path, fake):
    h = _harness(make_harness, tmp_path, officehub_sync_url="", officehub_sync_secret="")
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)
    _make_internship(h, app.id)
    _accept(h, c, app)

    assert fake.requests == []
    assert _sync_state(h, app.id)["status"] == "NOT_CONFIGURED"
    with h.ctx.db.session() as s:
        assert s.get(Application, app.id).profile_snapshot["onboarding_workflow"]["status"] == "Onboarded"
    assert "isn't set up on this server" in c.get(f"/dashboard/{app.id}").text


def test_full_time_offers_are_not_sent(make_harness, tmp_path, fake):
    h = _harness(make_harness, tmp_path)
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)
    with h.ctx.db.session() as s:
        pa = s.scalars(select(CandidatePolicyAgreement).where(CandidatePolicyAgreement.application_id == app.id)).first()
        pa.terms_json = {**(pa.terms_json or {}), "employment_type": "FTE"}
        flag_modified(pa, "terms_json")
    _accept(h, c, app)
    assert fake.requests == []
    assert _sync_state(h, app.id) == {}


def test_rejected_offer_is_not_sent(make_harness, tmp_path, fake):
    h = _harness(make_harness, tmp_path)
    c = _auth_client(h)
    app = _advance_to_verified_docs(h, c)
    _make_internship(h, app.id)
    body = h.outbox("candidate_offer_letter")[0].body_text
    reject_url = re.search(r"REJECT OFFER:\s*(\S+)", body).group(1)
    path = reject_url.split("8000", 1)[1] if "8000" in reject_url else reject_url
    c.get(path)
    h.run()
    assert fake.requests == []
