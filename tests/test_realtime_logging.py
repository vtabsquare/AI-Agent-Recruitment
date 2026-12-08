"""Tests for Centralized Real-Time Logging format, masking, and web/agent integration."""
from __future__ import annotations

import json
import re

import pytest
from fastapi.testclient import TestClient

from app.config import PROJECT_ROOT
from app.logging_setup import emit_activity, mask, setup_logging
from app.web import create_app


@pytest.fixture
def h(make_harness):
    jobs = json.loads((PROJECT_ROOT / "config/jobs.json").read_text(encoding="utf-8")).get("jobs", [])
    reviewers = sorted({r for j in jobs for r in j.get("authorized_reviewers", [])} | {"hr.manager@example.com"})
    return make_harness(approver_allowlist=reviewers)


def test_standardized_terminal_format_and_secret_masking(capsys, tmp_path):
    log_file = tmp_path / "agent.log"
    setup_logging("INFO", "pretty", log_file=log_file, mask_pii=True)
    emit_activity(
        "SCREENING",
        "Partial Match 67.3% -> Approval Requested",
        "SUCCESS",
        level="SUCCESS",
        app_id="APP-20261201-00000001",
        candidate="Arun Kumar",
        duration_ms=42,
    )
    out = capsys.readouterr().out
    assert re.search(
        r"\[\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\] \| SUCCESS \| SCREENING\s*\| APP-20261201-00000001 \| Arun Kumar\s*\| Partial Match 67\.3% -> Approval Requested \| SUCCESS \| 42ms",
        out,
    )
    assert "password=***" in mask("password=supersecret123")
    assert "APPROVAL-TOKEN: ***" in mask("APPROVAL-TOKEN: APR-123.APP-456.999")
    assert "a***@example.org" in mask("arun.kumar@example.org")
    assert log_file.exists()


def test_web_and_pipeline_emit_accurate_statuses(h, capsys):
    setup_logging("INFO", "pretty", log_file=None, mask_pii=True)
    h.apply(
        sender="priya.raman.demo@example.org",
        sender_name="Priya Raman",
        subject="Application - Data Analyst",
        body="Applying for Data Analyst.",
    )
    h.run()
    out = capsys.readouterr().out
    assert "| EMAIL" in out and "| QUEUED |" in out
    assert "| SENT |" in out
    assert "| SCREENING" in out and "| PROCESSING |" in out

    client = TestClient(create_app(h.ctx, h.orch, enable_background_sync=False))
    app = h.app()
    dl = client.get(f"/documents/{app.primary_document_id}/download")
    assert dl.status_code == 200
    web_out = capsys.readouterr().out
    assert "Resume Downloaded:" in web_out
    assert "| SUCCESS |" in web_out
