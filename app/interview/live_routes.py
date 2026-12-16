"""HTTP routes for the live Jitsi interview (Candidate Screen, Recruiter Screen 1 & 2, SSE + REST API).

Registered from ``app.web.create_app`` via ``register_live_interview_routes``. All live API endpoints are
namespaced under ``/api/interviews/{session_id}/live/...`` so the existing Phase 3 self-paced endpoints
(``/answers``, ``/complete`` ...) keep their current behaviour.

Auth:
* Candidate  -> ``INT-`` token (query ``token`` or ``X-Interview-Token`` header)
* Recruiter  -> ``REC-`` token (never accepted by candidate endpoints and vice versa)
"""
from __future__ import annotations

import json
from typing import Callable

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.context import AppContext
from app.db.models import Interview, InterviewReport, InterviewSession, RecordingArtifact
from app.interview.live_events import BROKER, sse_stream
from app.interview.live_interview import (
    LIVE_ENDED,
    LiveInterviewService,
    authorize_participant,
    recruiter_url,
    verify_candidate_token,
    verify_recruiter_token,
)


class _Denied(Exception):
    pass


def _safe_json(obj) -> str:
    """JSON safe to embed inside a <script> block (no '</script>' / HTML comment breakouts)."""
    table = {ord("<"): "\\u003c", ord(">"): "\\u003e", ord("&"): "\\u0026", 0x2028: "\\u2028", 0x2029: "\\u2029"}
    return json.dumps(obj, default=str).translate(table)


def register_live_interview_routes(
    app: FastAPI,
    ctx: AppContext,
    *,
    templates,
    status_page: Callable[..., str],
    sign_role_cookie: Callable[[str, str, str], str],
) -> None:
    secret = ctx.settings.approval_secret

    # ------------------------------------------------------------------ auth helpers
    def _token(request: Request) -> str:
        return request.query_params.get("token") or request.headers.get("X-Interview-Token", "")

    def _role_info(request: Request, session_id: str):
        tok = _token(request)
        if tok.startswith("REC-"):
            info = verify_recruiter_token(secret, tok)
            role = "recruiter"
        else:
            info = verify_candidate_token(secret, tok)
            role = "candidate"
        if info is None or info.session_id != session_id:
            return None, None
        return role, info

    def _need(request: Request, session_id: str, role: str):
        r, info = _role_info(request, session_id)
        if info is None or (role != "any" and r != role):
            raise _Denied()
        tok = _token(request)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None or not authorize_participant(ctx, s, sess, role=r, token=tok, info=info):
                raise _Denied()
        return r, info

    def _run(session_id: str, fn):
        svc = LiveInterviewService(ctx)
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                raise LookupError("Interview session not found.")
            res = fn(s, sess, svc)
        for ev, data in svc.events:  # broadcast only after the DB commit
            BROKER.publish(session_id, ev, data)
        return res

    async def _call(session_id: str, fn):
        try:
            return JSONResponse(await run_in_threadpool(_run, session_id, fn))
        except LookupError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"detail": str(exc)}, status_code=400)

    async def _json(request: Request) -> dict:
        try:
            body = await request.json()
            return body if isinstance(body, dict) else {}
        except Exception:
            return {}

    def _forbidden() -> JSONResponse:
        return JSONResponse({"detail": "Unauthorized"}, status_code=403)

    def _page_denied(title: str, message: str, code: int = 403) -> HTMLResponse:
        return HTMLResponse(status_page(ok=False, title=title, message=message), status_code=code)

    def _page_context(session_id: str, role: str) -> dict | None:
        with ctx.db.session() as s:
            sess = s.get(InterviewSession, session_id)
            if sess is None:
                return None
            iv = s.get(Interview, sess.interview_id)
            st = LiveInterviewService(ctx).live_state(s, sess, role=role)
            return {"iv_status": iv.status if iv else None, "state": st,
                    "jitsi_domain": sess.jitsi_domain or ctx.settings.jitsi_domain}

    # ------------------------------------------------------------------ pages
    @app.get("/interview/live/candidate", response_class=HTMLResponse)
    def live_candidate_page(request: Request, token: str = ""):
        info = verify_candidate_token(secret, token)
        if info is None:
            return _page_denied("Invalid or Expired Interview Link",
                                "This interview link is invalid or has expired. Please contact the recruitment team.")
        with ctx.db.session() as s:
            sess_chk = s.get(InterviewSession, info.session_id)
            if sess_chk is None or not authorize_participant(ctx, s, sess_chk, role="candidate", token=token, info=info):
                return _page_denied("Unauthorized Access",
                                    "You are not authorised to join this candidate interview session.")
        pc = _page_context(info.session_id, "candidate")
        if pc is None:
            return _page_denied("Interview Not Found", "No matching interview session was found.", 404)
        if pc["iv_status"] == "CANCELLED" or pc["state"]["meeting_status"] == "RESCHEDULED":
            return _page_denied("Interview Link No Longer Valid",
                                "This interview was cancelled or rescheduled. Please use the most recent link we sent you.", 410)
        resp = templates.TemplateResponse(request, "live_candidate.html", {
            "session_id": info.session_id, "token": token, "jitsi_domain": pc["jitsi_domain"],
            "state_json": _safe_json(pc["state"]), "company": ctx.settings.company_name})
        resp.set_cookie("vtab_candidate_session", sign_role_cookie(secret, "candidate", info.subject_email),
                        httponly=True, samesite="lax", max_age=3600 * 12)
        return resp

    def _recruiter_page(request: Request, session_id: str, token: str, template: str):
        info = verify_recruiter_token(secret, token)
        if info is None or info.session_id != session_id:
            return _page_denied("Unauthorized Access",
                                "This recruiter interview link is invalid, expired, or not authorised for this session.")
        with ctx.db.session() as s:
            sess_chk = s.get(InterviewSession, session_id)
            if sess_chk is None or not authorize_participant(ctx, s, sess_chk, role="recruiter", token=token, info=info):
                return _page_denied("Unauthorized Access",
                                    "You are not an assigned recruiter for this interview session.")
        pc = _page_context(session_id, "recruiter")
        if pc is None:
            return _page_denied("Interview Not Found", "No matching interview session was found.", 404)
        return templates.TemplateResponse(request, template, {
            "session_id": session_id, "token": token, "jitsi_domain": pc["jitsi_domain"],
            "state_json": _safe_json(pc["state"]), "company": ctx.settings.company_name,
            "monitor_url": f"/interview/recruiter/{session_id}/monitor?token={token}",
            "screen1_url": f"/interview/recruiter/{session_id}?token={token}"})

    @app.get("/interview/recruiter/{session_id}", response_class=HTMLResponse)
    def live_recruiter_screen1(request: Request, session_id: str, token: str = ""):
        return _recruiter_page(request, session_id, token, "live_recruiter.html")

    @app.get("/interview/recruiter/{session_id}/monitor", response_class=HTMLResponse)
    def live_recruiter_screen2(request: Request, session_id: str, token: str = ""):
        return _recruiter_page(request, session_id, token, "live_recruiter_monitor.html")

    # dashboard entry point (protected by rbac_guard as a /dashboard/* path)
    @app.get("/dashboard/{app_id}/interview/live")
    def dashboard_open_live_interview(app_id: str):
        with ctx.db.session() as s:
            sess = s.scalar(select(InterviewSession).where(InterviewSession.application_id == app_id)
                            .order_by(InterviewSession.created_at.desc()))
            if sess is None:
                return RedirectResponse(url=f"/dashboard/{app_id}?err=No+live+interview+session+found", status_code=303)
            url = recruiter_url(ctx, s, sess)
        return RedirectResponse(url=url, status_code=303)

    @app.get("/dashboard/{app_id}/interview/{session_id}/live-report.pdf")
    def dashboard_live_report_pdf(app_id: str, session_id: str):
        from app.interview.live_report_pdf import build_live_interview_pdf_bytes
        with ctx.db.session() as s:
            rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == session_id,
                                                         InterviewReport.application_id == app_id))
            live = (rep.evaluation or {}).get("live_interview") if rep else None
            if not live:
                raise HTTPException(status_code=404, detail="Live interview report not found")
        return Response(content=build_live_interview_pdf_bytes(live), media_type="application/pdf",
                        headers={"Content-Disposition": f'attachment; filename="live_interview_report_{session_id}.pdf"'})

    # ------------------------------------------------------------------ state + SSE
    @app.get("/api/interviews/{session_id}/live/state")
    async def live_state(session_id: str, request: Request):
        try:
            role, _ = _need(request, session_id, "any")
        except _Denied:
            return _forbidden()
        return await _call(session_id, lambda s, sess, svc: svc.live_state(s, sess, role=role))

    @app.get("/api/interviews/{session_id}/live/events")
    async def live_events(session_id: str, request: Request):
        try:
            role, _ = _need(request, session_id, "any")
        except _Denied:
            return _forbidden()
        last = request.headers.get("Last-Event-ID") or request.query_params.get("last_event_id")
        try:
            last_id = int(last) if last else None
        except ValueError:
            last_id = None
        return StreamingResponse(
            sse_stream(session_id, role, last_event_id=last_id, is_disconnected=request.is_disconnected),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    # ------------------------------------------------------------------ recruiter commands
    @app.post("/api/interviews/{session_id}/live/meeting-status")
    async def live_meeting_status(session_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        return await _call(session_id, lambda s, sess, svc: svc.set_meeting_status(
            s, sess, str(body.get("status", "")), actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/questions/{question_id}/launch")
    async def live_launch(session_id: str, question_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        return await _call(session_id, lambda s, sess, svc: svc.launch_question(
            s, sess, question_id, actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/questions/{question_id}/check")
    async def live_check(session_id: str, question_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        return await _call(session_id, lambda s, sess, svc: svc.toggle_check(
            s, sess, question_id, checked=bool(body.get("checked", True)), actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/select-questions")
    async def live_select_questions(session_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        qids = body.get("question_ids") or []
        return await _call(session_id, lambda s, sess, svc: svc.select_questions(
            s, sess, question_ids=[str(x) for x in qids], actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/questions/custom")
    async def live_add_custom_question(session_id: str, request: Request):
        """Section 6B manual conducting: recruiter adds a custom question (recruiter token only)."""
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        return await _call(session_id, lambda s, sess, svc: svc.add_custom_question(
            s, sess, text=str(body.get("text") or ""), section=str(body.get("section") or "TECHNICAL"),
            difficulty=str(body.get("difficulty") or "INTERMEDIATE"),
            expected_answer=str(body.get("expected_answer") or ""), actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/answers/{answer_id}/review")
    async def live_review(session_id: str, answer_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        ov = body.get("override_score")
        try:
            ov = int(ov) if ov not in (None, "") else None
        except (TypeError, ValueError):
            return JSONResponse({"detail": "Override score must be a whole number."}, status_code=400)
        return await _call(session_id, lambda s, sess, svc: svc.review_answer(
            s, sess, answer_id, note=str(body.get("note", "")), override_score=ov, actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/end")
    async def live_end(session_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        return await _call(session_id, lambda s, sess, svc: svc.end_interview(s, sess, actor=info.subject_email))

    @app.get("/api/interviews/{session_id}/live/report")
    async def live_report(session_id: str, request: Request):
        try:
            _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()

        def _get(s, sess, svc):
            rep = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sess.id))
            live = (rep.evaluation or {}).get("live_interview") if rep else None
            if not live:
                raise LookupError("Live interview report not found.")
            return {"report_id": rep.id, "live_interview": live,
                    "pdf_url": f"/dashboard/{sess.application_id}/interview/{sess.id}/live-report.pdf"}
        return await _call(session_id, _get)

    @app.get("/api/interviews/{session_id}/live/audio/{artifact_id}")
    def live_audio(session_id: str, artifact_id: str, request: Request):
        try:
            _need(request, session_id, "recruiter")
        except _Denied:
            return _forbidden()
        with ctx.db.session() as s:
            art = s.get(RecordingArtifact, artifact_id)
            if art is None or art.interview_session_id != session_id:
                return JSONResponse({"detail": "Not found"}, status_code=404)
            path = ctx.settings.local_storage_dir / art.storage_key
            media = art.media_type or "audio/webm"
        if not path.exists():
            return JSONResponse({"detail": "Not found"}, status_code=404)
        return Response(content=path.read_bytes(), media_type=media)

    # ------------------------------------------------------------------ candidate commands
    @app.post("/api/interviews/{session_id}/live/answers")
    async def live_submit_answer(session_id: str, request: Request, background_tasks: BackgroundTasks):
        try:
            _, info = _need(request, session_id, "candidate")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        resp = await _call(session_id, lambda s, sess, svc: svc.submit_answer(
            s, sess, question_id=str(body.get("question_id", "")), answer_text=str(body.get("answer_text", "")),
            audio_artifact_id=(str(body["audio_artifact_id"]) if body.get("audio_artifact_id") else None),
            submitted_code=(str(body["submitted_code"]) if body.get("submitted_code") is not None else None),
            submitted_language=(str(body["submitted_language"]) if body.get("submitted_language") else None),
            actor=info.subject_email))
        if resp.status_code != 200:
            return resp
        data = json.loads(resp.body)
        if data.get("status") == "SUBMITTED":
            answer_id = data["answer_id"]
            data["evaluation_status"] = "PENDING"

            def _eval_bg() -> None:
                try:
                    svc = LiveInterviewService(ctx)
                    with ctx.db.session() as s:
                        sess = s.get(InterviewSession, session_id)
                        if sess is not None:
                            svc.evaluate_answer(s, sess, answer_id)
                except Exception as exc:
                    import logging
                    logging.getLogger("vtab.live").warning("Background answer evaluation failed for %s: %s", answer_id, exc)

            background_tasks.add_task(_eval_bg)
        # candidates never receive scores
        return JSONResponse({k: data.get(k) for k in ("status", "answer_id", "question_id", "submitted_at",
                                                      "evaluation_status")})

    @app.post("/api/interviews/{session_id}/live/audio")
    async def live_upload_audio(session_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "candidate")
        except _Denied:
            return _forbidden()
        audio = await request.body()
        media = request.headers.get("content-type", "audio/webm")
        qid = request.query_params.get("question_id") or None
        return await _call(session_id, lambda s, sess, svc: svc.save_audio(
            s, sess, audio=audio, media_type=media, question_id=qid, actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/proctor-event")
    async def live_proctor_event(session_id: str, request: Request):
        try:
            _, info = _need(request, session_id, "candidate")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        return await _call(session_id, lambda s, sess, svc: svc.proctor_event(
            s, sess, event_type=str(body.get("event_type", "")), detail=str(body.get("detail", "")),
            actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/hand")
    async def live_hand(session_id: str, request: Request):
        try:
            role, info = _need(request, session_id, "any")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        return await _call(session_id, lambda s, sess, svc: svc.raise_hand(
            s, sess, role=role, raised=bool(body.get("raised", True)), actor=info.subject_email))

    @app.post("/api/interviews/{session_id}/live/presence")
    async def live_presence(session_id: str, request: Request):
        try:
            role, info = _need(request, session_id, "any")
        except _Denied:
            return _forbidden()
        body = await _json(request)
        return await _call(session_id, lambda s, sess, svc: svc.record_presence(
            s, sess, role=role, state=str(body.get("state", "joined")), actor=info.subject_email))
