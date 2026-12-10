"""Phase 4 web routes: admin evaluation decisions, private PDF view, onboarding revise/revoke, incident ack, incidents.

GET handlers never change state (mail scanners prefetch links); every action is a POST of a confirmation form that
re-verifies the signed, recipient-bound token. Decision tokens are single-use (unique token hash in admin_decisions).
"""
from __future__ import annotations

import html
from functools import lru_cache
from pathlib import Path
from typing import Callable

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy import select

from app.context import AppContext
from app.db.models import (
    AdminDecisionRequest, EvaluationReport, EvaluationRun, OnboardingRequest, RecoveryIncident, RecoveryAttempt,
)
from app.domain.phase4_states import ADMIN_DECISIONS
from app.services.approvals import verify_p4_token

DETAIL_LABELS = {
    "role_title": "Role title", "start_date": "Start date", "work_location": "Work location / mode",
    "reporting_contact": "Reporting manager / contact", "required_documents": "Required documents",
    "onboarding_instructions": "Onboarding instructions", "document_submission_method": "Document submission method",
    "contact_email": "Contact email for questions", "response_deadline": "Candidate response deadline (optional)",
}
DECISION_LABEL = {"APPROVE_ONBOARDING": "Approve onboarding", "DECLINE_ONBOARDING": "Decline onboarding",
                  "REQUEST_REVIEW": "Request further human review", "REQUEST_CLARIFICATION": "Request clarification"}


def _e(x) -> str:  # noqa: ANN001
    return html.escape(str(x if x is not None else ""))


def _detail_fields(ctx: AppContext, prefill: dict | None = None) -> str:
    prefill = prefill or {}
    keys = list(dict.fromkeys(list(ctx.settings.onboarding_required_fields) + ["response_deadline"]))
    rows = []
    for k in keys:
        req = k in ctx.settings.onboarding_required_fields
        big = k in ("required_documents", "onboarding_instructions")
        inp = (f'<textarea name="{k}" rows="3" {"required" if req else ""}>{_e(prefill.get(k, ""))}</textarea>' if big
               else f'<input name="{k}" value="{_e(prefill.get(k, ""))}" {"required" if req else ""}>')
        rows.append(f'<label>{_e(DETAIL_LABELS.get(k, k))}{" *" if req else ""}<br>{inp}</label>')
    return "\n".join(rows)


@lru_cache(maxsize=1)
def _loading_overlay() -> str:
    """Shared loading overlay / duplicate-submit guard (same partial the Jinja pages include)."""
    try:
        return (Path(__file__).parent / "web_templates" / "_loading_overlay.html").read_text(encoding="utf-8")
    except OSError:
        return ""


def _page(title: str, body: str, ok: bool = True, status: int = 200) -> HTMLResponse:
    color = "#065f46" if ok else "#991b1b"
    overlay = _loading_overlay()
    return HTMLResponse(f"""<!DOCTYPE html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>VTAB Square Recruitment</title><link rel="icon" type="image/svg+xml" href="/favicon.svg" /><link rel="shortcut icon" href="/favicon.ico" />
<meta name="robots" content="noindex"><style>
body{{font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;background:#f4f7fb;margin:0;padding:28px 16px;color:#182230}}
.card{{max-width:760px;margin:0 auto;background:#fff;border:1px solid #dce3ec;border-radius:10px;overflow:hidden;box-shadow:0 2px 8px rgba(15,23,42,.05)}}
.hdr{{background:#0f172a;color:#fff;padding:16px 22px}} .hdr small{{color:#94a3b8;text-transform:uppercase;letter-spacing:.06em;font-size:11px;display:block}}
.hdr h1{{margin:4px 0 0;font-size:20px;color:#fff}}
.cnt{{padding:20px 22px}}
.status-ok{{color:{color}}}
label{{display:block;margin:12px 0;font-weight:600;font-size:14px}}
input,textarea{{width:100%;box-sizing:border-box;padding:9px 10px;margin-top:4px;font:inherit;border:1px solid #cbd5e1;border-radius:6px;font-weight:400}}
button{{padding:10px 18px;border-radius:6px;border:0;background:#1d4ed8;color:#fff;font-weight:600;cursor:pointer;font-size:14px}}
button:hover{{background:#1e40af}}
.box{{background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;padding:12px 16px;margin:12px 0;font-size:14px;line-height:1.5}}
table{{border-collapse:collapse;width:100%;font-size:13px}} td,th{{border-bottom:1px solid #e5e5e5;padding:8px 6px;text-align:left}}
.note{{color:#64748b;font-size:13px}}</style></head><body><div class="card"><div class="hdr"><small>VTAB Square Recruitment</small><h1>{_e(title)}</h1></div><div class="cnt">{body}</div></div>{overlay}</body></html>""",
                        status_code=status, headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def _err(title: str, msg: str, status: int) -> HTMLResponse:
    return _page(title, f"<p>{_e(msg)}</p>", ok=False, status=status)


def register_phase4_routes(app: FastAPI, ctx: AppContext, *, html_page: Callable[..., str] | None = None) -> None:
    from app.agents import recovery

    def _security(kind: str, detail: str) -> None:
        try:
            with ctx.db.session() as s:
                recovery.note_security_event(s, ctx, kind, detail)
        except Exception:
            pass

    # ------------------------------------------------------------------ evaluation decision
    @app.get("/phase4/decision", response_class=HTMLResponse)
    def p4_decision_form(token: str = ""):
        info = verify_p4_token(ctx.settings.approval_secret, token, check_expiry=False)
        if info is None or info.kind != "EVAL" or info.action not in ADMIN_DECISIONS:
            _security("INVALID_DECISION_LINK", "invalid evaluation decision link opened")
            return _err("Invalid link", "This decision link is invalid.", 403)
        with ctx.db.session() as s:
            adr = s.get(AdminDecisionRequest, info.ref_id)
            if adr is None:
                return _err("Not found", "Decision request not found.", 404)
            if adr.status != "PENDING":
                return _err("Already decided", f"This decision request is {adr.status}. No action was taken.", 409)
            run = s.get(EvaluationRun, adr.evaluation_run_id)
            rec = ((run.output or {}).get("recommendation") if run else "") or "-"
            score = ((run.output or {}).get("weighted_score") if run else None)
        details = ""
        if info.action == "APPROVE_ONBOARDING":
            details = ("<div class='box'><b>Onboarding details</b><p class='note'>The invitation uses ONLY the values "
                       "you enter here. Nothing is invented by the agent.</p>" + _detail_fields(ctx) + "</div>")
        body = f"""<div class="box">Application <b>{_e(info.application_id)}</b> &middot; Report version
<b>{info.version}</b><br>Advisory recommendation: <b>{_e(rec)}</b> (score {_e(score if score is not None else 'n/a')})
<br><span class="note">The evaluation is advisory only. Your decision is the authoritative one.</span></div>
<form method="post" action="/phase4/decision"><input type="hidden" name="token" value="{_e(token)}">
{details}<label>Note (optional)<br><textarea name="note" rows="2"></textarea></label>
<label style="font-weight:400"><input type="checkbox" name="confirm" value="yes" required style="width:auto">
I, {_e(info.actor)}, confirm the decision: <b>{_e(DECISION_LABEL[info.action])}</b></label>
<button type="submit">Confirm: {_e(DECISION_LABEL[info.action])}</button></form>"""
        return _page(DECISION_LABEL[info.action], body)

    @app.post("/phase4/decision", response_class=HTMLResponse)
    async def p4_decision_submit(request: Request):
        from app.agents.evaluation import record_admin_decision
        form = await request.form()
        token = str(form.get("token", ""))
        info = verify_p4_token(ctx.settings.approval_secret, token, check_expiry=False)
        if info is None or info.kind != "EVAL" or info.action not in ADMIN_DECISIONS:
            _security("INVALID_DECISION_LINK", "invalid evaluation decision submitted")
            return _err("Invalid link", "This decision link is invalid.", 403)
        if form.get("confirm") != "yes":
            return _err("Not confirmed", "Please tick the confirmation box.", 400)
        details = {k: str(form.get(k, "")).strip() for k in DETAIL_LABELS if str(form.get(k, "")).strip()}
        with ctx.db.session() as s:
            res = record_admin_decision(s, ctx, info.ref_id, info.actor, info.action, report_version=info.version,
                                        source="LINK", token=token, note=str(form.get("note", ""))[:2000],
                                        details=details if info.action == "APPROVE_ONBOARDING" else None)
        if res.ok:
            return _page("Decision recorded", f"<p>{_e(res.message)}</p>")
        if res.missing_fields:
            body = (f"<p>{_e(res.message)}</p><form method='post' action='/phase4/decision'>"
                    f"<input type='hidden' name='token' value='{_e(token)}'><input type='hidden' name='confirm' "
                    f"value='yes'>{_detail_fields(ctx, details)}<button>Submit details</button></form>")
            return _page("Onboarding details required", body, ok=False, status=422)
        return _err("Decision not recorded", res.message, res.status_code)

    # ------------------------------------------------------------------ private PDF view
    @app.get("/phase4/evaluation/report.pdf")
    def p4_report_pdf(token: str = ""):
        from app.agents.p4_common import p4_event
        info = verify_p4_token(ctx.settings.approval_secret, token)
        if info is None or info.kind != "VIEW" or info.actor not in ctx.settings.evaluation_admins \
                or info.actor not in ctx.settings.approver_allowlist:
            _security("INVALID_REPORT_LINK", "invalid/expired evaluation report link")
            return _err("Access denied", "This report link is invalid, expired or not issued to you.", 403)
        with ctx.db.session() as s:
            rep = s.get(EvaluationReport, info.ref_id)
            if rep is None or not rep.pdf_storage_key:
                return _err("Not found", "Report not found.", 404)
            data = ctx.storage.get(rep.pdf_storage_key)
            p4_event(s, "EVALUATION_REPORT_ACCESSED", application_id=rep.application_id, actor=info.actor,
                     agent="evaluation_agent", payload={"report_id": rep.id, "version": rep.report_version})
            name = f"evaluation_{rep.application_id}_v{rep.report_version}.pdf"
        return Response(data, media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{name}"', "Cache-Control": "no-store",
                                 "X-Content-Type-Options": "nosniff"})

    # ------------------------------------------------------------------ onboarding revise / revoke
    @app.get("/phase4/onboarding/action", response_class=HTMLResponse)
    def p4_onb_form(token: str = ""):
        info = verify_p4_token(ctx.settings.approval_secret, token)
        if info is None or info.kind != "ONB" or info.action not in ("REVISE", "REVOKE"):
            _security("INVALID_ONBOARDING_LINK", "invalid onboarding action link")
            return _err("Invalid link", "This link is invalid or expired.", 403)
        with ctx.db.session() as s:
            onb = s.get(OnboardingRequest, info.ref_id)
            if onb is None:
                return _err("Not found", "Onboarding request not found.", 404)
            prefill, state = dict(onb.approved_details or {}), onb.state
        if info.action == "REVOKE":
            body = (f"<p>Onboarding request <b>{_e(info.ref_id)}</b> is <b>{_e(state)}</b>.</p>"
                    f"<form method='post'><input type='hidden' name='token' value='{_e(token)}'>"
                    "<label>Reason<br><input name='note'></label><button>Revoke and close</button></form>")
            return _page("Revoke onboarding approval", body)
        body = (f"<p>Approving revised details creates a fresh approval and a revised invitation; the previous request "
                f"({_e(info.ref_id)}, {_e(state)}) is superseded.</p><form method='post'>"
                f"<input type='hidden' name='token' value='{_e(token)}'>{_detail_fields(ctx, prefill)}"
                "<label>Note<br><input name='note'></label><button>Approve revised details</button></form>")
        return _page("Revise onboarding details", body)

    @app.post("/phase4/onboarding/action", response_class=HTMLResponse)
    async def p4_onb_submit(request: Request):
        from app.agents.followup import revise_onboarding_details, revoke_onboarding_approval
        form = await request.form()
        token = str(form.get("token", ""))
        info = verify_p4_token(ctx.settings.approval_secret, token)
        if info is None or info.kind != "ONB" or info.action not in ("REVISE", "REVOKE"):
            _security("INVALID_ONBOARDING_LINK", "invalid onboarding action submitted")
            return _err("Invalid link", "This link is invalid or expired.", 403)
        if info.actor not in ctx.settings.evaluation_admins or info.actor not in ctx.settings.approver_allowlist:
            _security("UNAUTHORIZED_ONBOARDING_ACTION", "onboarding action by non-authorized admin")
            return _err("Not authorized", "You are not an authorized evaluation admin.", 403)
        note = str(form.get("note", ""))[:1000]
        with ctx.db.session() as s:
            if info.action == "REVOKE":
                msg = revoke_onboarding_approval(s, ctx, info.ref_id, info.actor, reason=note or "revoked by admin")
                return _page("Onboarding approval revoked", f"<p>{_e(msg)}</p>")
            details = {k: str(form.get(k, "")).strip() for k in DETAIL_LABELS if str(form.get(k, "")).strip()}
            ok, msg, _new = revise_onboarding_details(s, ctx, info.ref_id, info.actor, details, token=token, note=note)
        return _page("Revised details approved" if ok else "Not approved", f"<p>{_e(msg)}</p>", ok=ok,
                     status=200 if ok else 409)

    # ------------------------------------------------------------------ incidents
    @app.get("/phase4/incident", response_class=HTMLResponse)
    def p4_incident_form(token: str = ""):
        info = verify_p4_token(ctx.settings.approval_secret, token)
        if info is None or info.kind != "INC":
            _security("INVALID_INCIDENT_LINK", "invalid incident acknowledgement link")
            return _err("Invalid link", "This link is invalid or expired.", 403)
        with ctx.db.session() as s:
            inc = s.get(RecoveryIncident, info.ref_id)
            if inc is None:
                return _err("Not found", "Incident not found.", 404)
            body = (f"<div class='box'><b>{_e(inc.id)}</b> &middot; {_e(inc.severity)} &middot; {_e(inc.status)}<br>"
                    f"{_e(inc.service)} / {_e(inc.incident_type)} ({_e(inc.failure_class)})<br>"
                    f"<span class='note'>{_e(inc.summary)}</span></div>")
        body += (f"<form method='post'><input type='hidden' name='token' value='{_e(token)}'>"
                 "<label>Note<br><input name='note'></label>"
                 "<button name='action' value='ack'>Acknowledge</button> "
                 "<button name='action' value='resolve' style='background:#065f46'>Mark resolved</button></form>")
        return _page("Incident", body)

    @app.post("/phase4/incident", response_class=HTMLResponse)
    async def p4_incident_submit(request: Request):
        form = await request.form()
        token = str(form.get("token", ""))
        info = verify_p4_token(ctx.settings.approval_secret, token)
        if info is None or info.kind != "INC":
            _security("INVALID_INCIDENT_LINK", "invalid incident action submitted")
            return _err("Invalid link", "This link is invalid or expired.", 403)
        with ctx.db.session() as s:
            if form.get("action") == "resolve":
                msg = recovery.resolve_incident(s, ctx, info.ref_id, info.actor, str(form.get("note", ""))[:500])
            else:
                msg = recovery.record_admin_incident_acknowledgement(s, ctx, info.ref_id, info.actor)
        return _page("Incident updated", f"<p>{_e(msg)}</p>", ok="Not authorized" not in msg)

    @app.get("/recovery/incidents")
    def recovery_incidents(request: Request, status: str = "open", fmt: str = "html"):
        from app.domain.phase4_states import INCIDENT_OPEN
        with ctx.db.session() as s:
            q = select(RecoveryIncident).order_by(RecoveryIncident.last_seen_at.desc()).limit(200)
            if status == "open":
                q = q.where(RecoveryIncident.status.in_([x.value for x in INCIDENT_OPEN]))
            rows = s.scalars(q).all()
            data = [{"id": i.id, "severity": i.severity, "status": i.status, "type": i.incident_type,
                     "class": i.failure_class, "service": i.service, "occurrences": i.occurrence_count,
                     "attempts": i.recovery_attempts, "first_seen": i.first_seen_at.isoformat(),
                     "last_seen": i.last_seen_at.isoformat(), "summary": i.summary,
                     "actions": [f"{a.action}={a.result}/{a.verification}" for a in s.scalars(
                         select(RecoveryAttempt).where(RecoveryAttempt.incident_id == i.id)).all()]} for i in rows]
            paused = recovery.recovery_paused(s)
        if fmt == "json":
            return JSONResponse({"recovery_paused": paused, "incidents": data})
        trs = "".join(f"<tr><td>{_e(d['id'])}</td><td>{_e(d['severity'])}</td><td>{_e(d['status'])}</td>"
                      f"<td>{_e(d['service'])}<br>{_e(d['type'])}</td><td>{d['occurrences']}</td>"
                      f"<td>{_e('; '.join(d['actions']) or '-')}</td><td>{_e(d['summary'][:200])}</td></tr>" for d in data)
        return _page("Recovery incidents", f"<p>Automatic recovery actions: <b>{'PAUSED' if paused else 'active'}</b>"
                     f" &middot; showing {_e(status)} incidents (<a href='?status=all'>all</a>)</p><table><tr>"
                     "<th>ID</th><th>Sev</th><th>Status</th><th>Service / type</th><th>#</th><th>Recovery</th>"
                     f"<th>Summary (sanitized)</th></tr>{trs}</table>")

    # ------------------------------------------------------------------ exception capture
    @app.middleware("http")
    async def p4_recovery_capture(request: Request, call_next):
        try:
            response = await call_next(request)
        except Exception as exc:
            if ctx.settings.recovery_enabled:
                recovery.capture_web_exception(ctx, request.url.path, exc)
            raise
        if response.status_code == 403 and ctx.settings.recovery_enabled and \
                not request.url.path.startswith("/phase4/"):  # phase4 routes report their own security events
            _security("HTTP_403", f"403 on {request.url.path[:80]}")
        return response
