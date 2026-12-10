"""Phase 3 InterviewService: session lifecycle, consent, answer capture, coding sandbox, proctor & reports."""
from __future__ import annotations

import hashlib
import html
import json
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.context import AppContext
from app.db.models import (
    Application,
    Candidate,
    CandidateQuestionSetSelection,
    CodeExecutionRun,
    CodeTestResult,
    CodingAssessment,
    CodingSubmission,
    EmailOutbox,
    Interview,
    InterviewAnswer,
    InterviewArtifact,
    InterviewAuditEvent,
    InterviewConsent,
    InterviewDeviceCheck,
    InterviewParticipant,
    InterviewQuestion,
    InterviewQuestionEvent,
    InterviewQuestionPlan,
    InterviewReport,
    InterviewRound,
    InterviewSession,
    JobOpening,
    ProctorIncident,
    ProctorSession,
    RecordingArtifact,
    SandboxSession,
    SessionCodingTask,
    SessionQuestionSet,
    TranscriptSegment,
)
from app.domain.states import InterviewSessionState as IS, interview_allowed
from app.interview.ai_interviewer import AIInterviewerService
from app.interview.jitsi import JitsiIntegrationService
from app.interview.pdf_report import build_interview_pdf_bytes, evaluate_interview_performance
from app.interview.question_bank import (
    ensure_both_sets_for_role,
    ensure_role_question_bank,
    prepare_candidate_session_questions,
)
from app.interview.sandbox import SandboxExecutionService, detect_installed_runtimes
from app.interview.tokens import sign_interview_token, token_sha256


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _new_id(prefix: str) -> str:
    return f"{prefix}-{_utcnow().strftime('%Y%m%d')}-{uuid.uuid4().hex[:8].upper()}"


class InterviewService:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.jitsi = JitsiIntegrationService(ctx.settings)
        self.ai = AIInterviewerService(ctx.settings)
        self.sandbox = SandboxExecutionService(ctx.settings)

    def _audit(
        self,
        s: Session,
        sess: InterviewSession,
        event_type: str,
        *,
        from_status: str | None = None,
        to_status: str | None = None,
        actor: str = "system",
        payload: dict | None = None,
    ) -> None:
        s.add(
            InterviewAuditEvent(
                interview_session_id=sess.id,
                application_id=sess.application_id,
                interview_round_id=sess.interview_round_id,
                event_type=event_type,
                from_status=from_status,
                to_status=to_status,
                actor=actor,
                payload=payload or {},
            )
        )

    def _transition(
        self,
        s: Session,
        sess: InterviewSession,
        target: IS,
        *,
        actor: str = "system",
        reason: str = "",
    ) -> None:
        cur = IS(sess.status)
        if cur == target:
            return
        if not interview_allowed(cur, target):
            raise ValueError(f"Invalid interview session transition: {cur.value} -> {target.value}")
        prev = sess.status
        sess.status = target.value
        sess.updated_at = _utcnow()
        self._audit(
            s,
            sess,
            "STATE_TRANSITION",
            from_status=prev,
            to_status=target.value,
            actor=actor,
            payload={"reason": reason} if reason else {},
        )

    def select_question_set_for_application(
        self,
        s: Session,
        *,
        application_id: str,
        selected_set: str,
        selected_by: str = "admin",
        override_reason: str = "",
    ) -> CandidateQuestionSetSelection:
        qset = str(selected_set).strip().upper()
        if qset not in {"A", "B"}:
            raise ValueError("Selected question set must be 'A' or 'B'.")
        app = s.get(Application, application_id)
        if app is None or not app.job_id:
            raise ValueError("Application or job role not found.")

        sets_info = ensure_both_sets_for_role(s, job_id=app.job_id)
        info = sets_info[qset]

        active_sess = s.scalar(
            select(InterviewSession)
            .where(InterviewSession.application_id == application_id)
            .order_by(InterviewSession.created_at.desc())
        )
        started = bool(active_sess and active_sess.status not in {IS.INTERVIEW_READY.value, IS.INVITATION_SENT.value})
        if started and not override_reason.strip():
            raise ValueError("Interview has already started; an explicit override reason is required to change the question set.")

        prior = list(
            s.scalars(
                select(CandidateQuestionSetSelection).where(
                    CandidateQuestionSetSelection.application_id == application_id,
                    CandidateQuestionSetSelection.is_active == True,  # noqa: E712
                )
            ).all()
        )
        for p in prior:
            p.is_active = False
            if started:
                p.status = "OVERRIDDEN"

        sel = CandidateQuestionSetSelection(
            id=_new_id("CQS"),
            application_id=application_id,
            candidate_id=app.candidate_id,
            job_id=app.job_id,
            selected_set=qset,
            plan_id=info["plan_id"],
            question_bank_version=info["version"],
            selected_by=selected_by,
            status="LOCKED" if started else "SELECTED",
            override_reason=override_reason.strip(),
            is_active=True,
        )
        s.add(sel)
        s.flush()
        if active_sess and not started:
            # Regenerate unstarted session questions for the newly chosen set
            for old_v in s.scalars(select(SessionQuestionSet).where(SessionQuestionSet.interview_session_id == active_sess.id)).all():
                s.delete(old_v)
            for old_c in s.scalars(select(SessionCodingTask).where(SessionCodingTask.interview_session_id == active_sess.id)).all():
                s.delete(old_c)
            s.flush()
            active_sess.question_plan_id = info["plan_id"]
            active_sess.selected_set = qset
            active_sess.question_bank_version = info["version"]
            v_rows, c_rows = prepare_candidate_session_questions(
                s,
                session_id=active_sess.id,
                application_id=application_id,
                interview_round_id=active_sess.interview_round_id,
                job_id=app.job_id,
                question_set=qset,
            )
            if c_rows:
                active_sess.coding_assessment_id = c_rows[0].assessment_id
            sel.assigned_question_ids = [r.question_id for r in v_rows]
        elif active_sess and started:
            self._audit(
                s,
                active_sess,
                "QUESTION_SET_OVERRIDDEN",
                actor=selected_by,
                payload={"new_set": qset, "reason": override_reason.strip()},
            )
        return sel

    def create_session_for_interview(
        self,
        s: Session,
        *,
        interview_id: str,
        send_invitation: bool = True,
        actor: str = "system",
        question_set: str | None = None,
    ) -> tuple[InterviewSession, str, str | None]:
        """Create (or return existing active) Phase 3 InterviewSession for a confirmed Phase 2 Interview.

        Returns `(session, candidate_token, proctor_token)`.
        """
        iv = s.get(Interview, interview_id)
        if iv is None:
            raise ValueError("Phase 2 interview record not found.")
        if iv.status not in {"SCHEDULED", "RESCHEDULED"}:
            raise ValueError(f"Interview {interview_id} is in status {iv.status}, not SCHEDULED.")
        app = s.get(Application, iv.application_id)
        cand = s.get(Candidate, app.candidate_id) if app else None
        rnd = s.get(InterviewRound, iv.interview_round_id)
        job = s.get(JobOpening, app.job_id) if app else None
        if not (app and cand and rnd and job):
            raise ValueError("Missing application, candidate, round, or job record.")

        existing = s.scalar(
            select(InterviewSession)
            .where(InterviewSession.interview_id == iv.id)
            .order_by(InterviewSession.created_at.desc())
        )
        if existing and not existing.jitsi_room_closed:
            cand_tok = sign_interview_token(
                self.ctx.settings.approval_secret,
                prefix="INT",
                session_id=existing.id,
                application_id=app.id,
                subject_email=cand.email,
                ttl_hours=self.ctx.settings.interview_link_expiry_hours,
            )
            existing.token_hash = token_sha256(cand_tok)
            existing.token_expires_at = _utcnow() + timedelta(hours=self.ctx.settings.interview_link_expiry_hours)
            proctor_email = (rnd.coordinator or (self.ctx.settings.scheduling_admins[0] if self.ctx.settings.scheduling_admins else "")).strip().lower()
            prc_tok = (
                sign_interview_token(
                    self.ctx.settings.approval_secret,
                    prefix="PRC",
                    session_id=existing.id,
                    application_id=app.id,
                    subject_email=proctor_email,
                    ttl_hours=self.ctx.settings.interview_link_expiry_hours,
                )
                if proctor_email
                else None
            )
            return existing, cand_tok, prc_tok

        sel = s.scalar(
            select(CandidateQuestionSetSelection).where(
                CandidateQuestionSetSelection.application_id == app.id,
                CandidateQuestionSetSelection.is_active == True,  # noqa: E712
            )
        )
        qset = (question_set or (sel.selected_set if sel else "A")).strip().upper()
        if qset not in {"A", "B"}:
            qset = "A"
        plan, assessments = ensure_role_question_bank(
            s, job_id=job.id, interview_round_id=rnd.id, question_set=qset
        )
        sid = _new_id("IVW")
        room_name = self.jitsi.generate_room_name(sid)
        cand_tok = sign_interview_token(
            self.ctx.settings.approval_secret,
            prefix="INT",
            session_id=sid,
            application_id=app.id,
            subject_email=cand.email,
            ttl_hours=self.ctx.settings.interview_link_expiry_hours,
        )
        sess = InterviewSession(
            id=sid,
            application_id=app.id,
            interview_id=iv.id,
            interview_round_id=rnd.id,
            status=IS.INTERVIEW_READY.value,
            jitsi_domain=JitsiIntegrationService(self.ctx.settings).domain(),
            jitsi_room_name=room_name,
            jitsi_room_closed=False,
            question_plan_id=plan.id,
            selected_set=qset,
            question_bank_version=plan.version,
            coding_assessment_id=assessments[0].id if assessments else None,
            current_question_seq=1,
            token_hash=token_sha256(cand_tok),
            token_expires_at=_utcnow() + timedelta(hours=self.ctx.settings.interview_link_expiry_hours),
            ai_provider="gemini" if self.ctx.settings.llm_active else "deterministic",
            ai_model=self.ctx.settings.gemini_model if self.ctx.settings.llm_active else "policy-v1",
        )
        s.add(sess)
        s.flush()
        v_rows, c_rows = prepare_candidate_session_questions(
            s,
            session_id=sid,
            application_id=app.id,
            interview_round_id=rnd.id,
            job_id=job.id,
            question_set=qset,
        )
        if c_rows:
            sess.coding_assessment_id = c_rows[0].assessment_id
        if sel:
            sel.assigned_question_ids = [r.question_id for r in v_rows]

        s.add(
            InterviewParticipant(
                interview_session_id=sid,
                application_id=app.id,
                interview_round_id=rnd.id,
                role="CANDIDATE",
                email=cand.email,
                display_name=cand.full_name or cand.email,
            )
        )
        s.add(
            InterviewParticipant(
                interview_session_id=sid,
                application_id=app.id,
                interview_round_id=rnd.id,
                role="AI_INTERVIEWER",
                email="ai-interviewer@vtabsquare.internal",
                display_name="VTAB Square AI Interviewer",
                is_present=True,
            )
        )

        proctor_email = (rnd.coordinator or (self.ctx.settings.scheduling_admins[0] if self.ctx.settings.scheduling_admins else "")).strip().lower()
        prc_tok: str | None = None
        if proctor_email:
            s.add(
                ProctorSession(
                    id=_new_id("PRS"),
                    interview_session_id=sid,
                    application_id=app.id,
                    interview_round_id=rnd.id,
                    proctor_email=proctor_email,
                    presence_state="ASSIGNED",
                )
            )
            prc_tok = sign_interview_token(
                self.ctx.settings.approval_secret,
                prefix="PRC",
                session_id=sid,
                application_id=app.id,
                subject_email=proctor_email,
                ttl_hours=self.ctx.settings.interview_link_expiry_hours,
            )

        self._audit(s, sess, "SESSION_CREATED", to_status=IS.INTERVIEW_READY.value, actor=actor,
                    payload={"interview_id": iv.id, "room": room_name})

        if send_invitation:
            workspace_url = f"{self.ctx.settings.app_base_url}/interview/candidate?token={cand_tok}"
            body_text = (
                f"Dear {cand.full_name or 'Candidate'},\n\n"
                f"Your {job.title} AI-led interview workspace is ready.\n"
                f"Open your secure interview workspace: {workspace_url}\n\n"
                f"Session ID: {sid}\n"
            )
            body_html = self._invitation_html(
                candidate_name=cand.full_name or "Candidate",
                job_title=job.title,
                session_id=sid,
                workspace_url=workspace_url,
            )
            s.add(
                EmailOutbox(
                    id=_new_id("OUT"),
                    idempotency_key=f"p3-invite-{sid}",
                    category="INTERVIEW",
                    template_key="phase3_interview_invitation",
                    template_version="v1",
                    application_id=app.id,
                    to_addr=cand.email,
                    subject=f"Your Interview Workspace – {job.title} at {self.ctx.settings.company_name}",
                    body_text=body_text,
                    body_html=body_html,
                    rfc822_message_id=f"<p3-invite-{sid}@vtabsquare.local>",
                    status="PENDING",
                )
            )
            self._transition(s, sess, IS.INVITATION_SENT, actor=actor, reason="invitation queued")

        return sess, cand_tok, prc_tok

    def _invitation_html(self, *, candidate_name: str, job_title: str, session_id: str, workspace_url: str) -> str:
        return f"""<!DOCTYPE html>
<html lang="en"><body style="margin:0;padding:24px;font-family:Arial,sans-serif;background:#f4f7fb;color:#0f172a;">
  <div style="max-width:600px;margin:0 auto;background:#fff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
    <div style="background:#0f172a;color:#fff;padding:20px 24px;">
      <div style="font-size:12px;letter-spacing:1px;text-transform:uppercase;color:#93c5fd;font-weight:700;">{html.escape(self.ctx.settings.company_name)}</div>
      <h2 style="margin:6px 0 0;font-size:20px;">AI Interview Workspace – {html.escape(job_title)}</h2>
    </div>
    <div style="padding:24px;font-size:14px;line-height:1.6;">
      <p>Dear {html.escape(candidate_name)},</p>
      <p>Your interview workspace is ready. Please open the secure link below to complete your privacy consent, device check, VTab Meet session, and any configured coding assessment.</p>
      <p style="margin:22px 0;">
        <a href="{html.escape(workspace_url)}" style="display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:12px 22px;border-radius:8px;font-weight:600;">
          Open Interview Workspace
        </a>
      </p>
      <p style="color:#64748b;font-size:12px;">Session Reference: {html.escape(session_id)}</p>
    </div>
  </div>
</body></html>"""

    def _require_not_killed(self) -> None:
        if self.ctx.settings.interview_kill_switch or not self.ctx.settings.interview_enabled:
            raise PermissionError("AI interviewing and code execution are currently paused by system kill switch.")

    def _get_questions(self, s: Session, plan_id: str | None) -> list[InterviewQuestion]:
        if not plan_id:
            return []
        return list(
            s.scalars(
                select(InterviewQuestion)
                .where(InterviewQuestion.plan_id == plan_id)
                .order_by(InterviewQuestion.sequence.asc())
            ).all()
        )

    def mark_link_opened(self, s: Session, sess: InterviewSession, *, actor: str) -> None:
        if IS(sess.status) in {IS.INTERVIEW_READY, IS.INVITATION_SENT}:
            self._transition(s, sess, IS.CANDIDATE_LINK_OPENED, actor=actor)
            self._transition(s, sess, IS.CONSENT_PENDING, actor=actor)

    def record_consent(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        transcription_consented: bool,
        recording_consented: bool,
        proctoring_acknowledged: bool,
        actor: str,
    ) -> InterviewConsent:
        self._require_not_killed()
        self.mark_link_opened(s, sess, actor=actor)
        c = InterviewConsent(
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            notice_version="v1.0",
            transcription_consented=transcription_consented,
            recording_consented=recording_consented and self.ctx.settings.interview_recording_enabled,
            proctoring_acknowledged=proctoring_acknowledged,
            scope={
                "audio_stream_to_ai": transcription_consented,
                "recording_stored": recording_consented and self.ctx.settings.interview_recording_enabled,
                "passive_proctor_visible": True,
            },
        )
        s.add(c)
        self._audit(s, sess, "CONSENT_RECORDED", actor=actor, payload={
            "transcription_consented": transcription_consented,
            "recording_consented": c.recording_consented,
            "proctoring_acknowledged": proctoring_acknowledged,
        })
        if not transcription_consented:
            self._transition(s, sess, IS.INTERVIEW_PAUSED, actor=actor, reason="transcription_consent_declined")
        elif IS(sess.status) in {IS.INTERVIEW_READY, IS.INVITATION_SENT, IS.CANDIDATE_LINK_OPENED, IS.CONSENT_PENDING}:
            self._transition(s, sess, IS.DEVICE_CHECK_PENDING, actor=actor)
        return c

    def record_device_check(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        microphone_ok: bool,
        camera_ok: bool,
        speaker_ok: bool,
        network_ok: bool,
        browser_info: str = "",
        actor: str = "candidate",
    ) -> InterviewDeviceCheck:
        self._require_not_killed()
        dc = InterviewDeviceCheck(
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            microphone_ok=microphone_ok,
            camera_ok=camera_ok,
            speaker_ok=speaker_ok,
            network_ok=network_ok,
            browser_info=browser_info[:255],
        )
        s.add(dc)
        self._audit(s, sess, "DEVICE_CHECK", actor=actor, payload={
            "microphone_ok": microphone_ok, "camera_ok": camera_ok, "speaker_ok": speaker_ok, "network_ok": network_ok,
        })
        if IS(sess.status) in {IS.DEVICE_CHECK_PENDING, IS.CONSENT_PENDING}:
            nxt = IS.WAITING_FOR_PROCTOR if self.ctx.settings.proctor_required else IS.JITSI_SESSION_JOINING
            self._transition(s, sess, nxt, actor=actor)
        return dc

    def join_session(self, s: Session, sess: InterviewSession, *, actor: str) -> dict:
        self._require_not_killed()
        if sess.jitsi_room_closed:
            raise ValueError("Interview session is closed and VTab room cannot be reused.")
        app = s.get(Application, sess.application_id)
        cand = s.get(Candidate, app.candidate_id) if app else None
        job = s.get(JobOpening, app.job_id) if app else None

        jitsi_cfg = self.jitsi.build_join_config(
            domain=sess.jitsi_domain,
            room_name=sess.jitsi_room_name,
            room_closed=sess.jitsi_room_closed,
            display_name=(cand.full_name if cand and cand.full_name else "Candidate"),
            email=(cand.email if cand else ""),
            role="candidate",
        )
        part = s.scalar(
            select(InterviewParticipant).where(
                InterviewParticipant.interview_session_id == sess.id,
                InterviewParticipant.role == "CANDIDATE",
            )
        )
        if part:
            part.joined_at = part.joined_at or _utcnow()
            part.is_present = True

        if not sess.started_at:
            sess.started_at = _utcnow()

        questions = self._get_session_questions(s, sess)
        if IS(sess.status) in {
            IS.CONSENT_PENDING, IS.DEVICE_CHECK_PENDING, IS.WAITING_FOR_PROCTOR,
            IS.WAITING_FOR_PARTICIPANTS, IS.JITSI_SESSION_JOINING, IS.INTERVIEW_RESUMING, IS.INTERVIEW_INTERRUPTED,
        }:
            self._transition(s, sess, IS.INTERVIEW_IN_PROGRESS, actor=actor)
            if questions:
                self._transition(s, sess, IS.QUESTION_PRESENTED, actor="ai_interviewer")
                q = self.get_current_question(s, sess)
                if q:
                    q.presented = True
                    self._record_q_event(s, sess, q.question_id, "PRESENTED", f"present-{sess.id}-{q.question_id}-{sess.current_question_seq}")

        intro = self.ai.introduction(
            candidate_name=(cand.full_name if cand and cand.full_name else "Candidate"),
            job_title=(job.title if job else "Role"),
            num_questions=len(questions),
            has_coding=bool(sess.coding_assessment_id),
        )
        self._audit(s, sess, "CANDIDATE_JOINED", actor=actor, payload={"room": sess.jitsi_room_name})
        return {
            "session_id": sess.id,
            "status": sess.status,
            "jitsi": {
                "domain": jitsi_cfg.domain,
                "room_name": jitsi_cfg.room_name,
                "jwt": jitsi_cfg.jwt,
                "embed_url": jitsi_cfg.embed_url,
            },
            "ai_introduction": intro,
        }

    def _record_q_event(
        self, s: Session, sess: InterviewSession, question_id: str, event_type: str, idemp: str | None = None
    ) -> None:
        if idemp:
            exists = s.scalar(select(InterviewQuestionEvent).where(InterviewQuestionEvent.idempotency_key == idemp))
            if exists:
                return
        s.add(
            InterviewQuestionEvent(
                interview_session_id=sess.id,
                application_id=sess.application_id,
                interview_round_id=sess.interview_round_id,
                question_id=question_id,
                event_type=event_type,
                idempotency_key=idemp,
            )
        )

    def _get_session_questions(self, s: Session, sess: InterviewSession) -> list[SessionQuestionSet]:
        rows = list(
            s.scalars(
                select(SessionQuestionSet)
                .where(SessionQuestionSet.interview_session_id == sess.id)
                .order_by(SessionQuestionSet.sequence.asc())
            ).all()
        )
        if rows:
            return rows
        # Fallback for legacy plans
        qs = self._get_questions(s, sess.question_plan_id)
        out: list[SessionQuestionSet] = []
        for q in qs:
            row = SessionQuestionSet(
                interview_session_id=sess.id,
                application_id=sess.application_id,
                interview_round_id=sess.interview_round_id,
                sequence=q.sequence,
                source_type="BANK_A",
                question_id=q.id,
                question_text=q.question_text,
                difficulty=getattr(q, "difficulty", "INTERMEDIATE"),
                competency=q.competency,
                clarification_notes=q.clarification_notes,
            )
            s.add(row)
            out.append(row)
        s.flush()
        return out

    def get_current_question(self, s: Session, sess: InterviewSession) -> SessionQuestionSet | None:
        qs = self._get_session_questions(s, sess)
        for q in qs:
            if q.sequence == sess.current_question_seq:
                return q
        return qs[-1] if qs and sess.current_question_seq > len(qs) else None

    def pause_session(self, s: Session, sess: InterviewSession, *, reason: str = "candidate_requested", actor: str = "candidate") -> None:
        sess.paused_at = _utcnow()
        self._transition(s, sess, IS.INTERVIEW_PAUSED, actor=actor, reason=reason)

    def resume_session(self, s: Session, sess: InterviewSession, *, actor: str = "candidate") -> None:
        self._require_not_killed()
        if IS(sess.status) in {IS.INTERVIEW_PAUSED, IS.INTERVIEW_INTERRUPTED}:
            self._transition(s, sess, IS.INTERVIEW_RESUMING, actor=actor)
            target = IS.CODING_ASSESSMENT_IN_PROGRESS if sess.current_question_seq > len(self._get_questions(s, sess.question_plan_id)) and sess.coding_assessment_id else IS.QUESTION_PRESENTED
            self._transition(s, sess, target, actor=actor)

    def record_transcript_segment(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        raw_text: str,
        normalized_text: str = "",
        confidence: float = 1.0,
        speaker: str = "CANDIDATE",
        question_id: str | None = None,
    ) -> TranscriptSegment:
        consent = s.scalar(
            select(InterviewConsent)
            .where(InterviewConsent.interview_session_id == sess.id)
            .order_by(InterviewConsent.consented_at.desc())
        )
        consented = bool(consent and consent.transcription_consented) if consent else True
        seg = TranscriptSegment(
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            question_id=question_id,
            speaker=speaker,
            raw_text=raw_text,
            normalized_text=normalized_text or raw_text,
            confidence=confidence,
            low_confidence_flag=(confidence < 0.65),
            consented=consented,
        )
        s.add(seg)
        return seg

    def submit_answer(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        raw_transcript: str,
        normalized_transcript: str = "",
        confidence: float = 1.0,
        candidate_correction: str = "",
        actor: str = "candidate",
    ) -> dict:
        self._require_not_killed()
        if not (raw_transcript or "").strip():
            raise ValueError("Please provide an answer before submitting.")
        qs = self._get_session_questions(s, sess)
        cur_q = self.get_current_question(s, sess)
        if cur_q is None:
            raise ValueError("No active question found for this session.")

        existing_ans = s.scalar(
            select(InterviewAnswer).where(
                InterviewAnswer.interview_session_id == sess.id,
                InterviewAnswer.question_id == cur_q.question_id,
            )
        )
        if existing_ans is not None:
            return {
                "action": "ALREADY_SUBMITTED",
                "ai_message": "Your answer for this question has already been saved.",
                "status": sess.status,
                "answer_id": existing_ans.id,
                "current_question_seq": sess.current_question_seq,
            }

        has_next = sess.current_question_seq < len(qs)
        reply = self.ai.handle_candidate_utterance(
            utterance=raw_transcript,
            current_question=cur_q,
            has_next_question=has_next,
            has_coding_assessment=bool(sess.coding_assessment_id),
        )

        self.record_transcript_segment(
            s,
            sess,
            raw_text=raw_transcript,
            normalized_text=normalized_transcript or raw_transcript,
            confidence=confidence,
            speaker="CANDIDATE",
            question_id=cur_q.question_id,
        )

        if reply.action == "WITHDRAW":
            self._transition(s, sess, IS.INTERVIEW_WITHDRAWN, actor=actor, reason="candidate_withdrew")
            sess.jitsi_room_closed = True
            sess.completed_at = _utcnow()
            self.generate_report(s, sess, actor=actor)
            return {"action": reply.action, "ai_message": reply.message, "status": sess.status}

        if reply.action == "PAUSE":
            self.pause_session(s, sess, reason="candidate_break", actor=actor)
            return {"action": reply.action, "ai_message": reply.message, "status": sess.status}

        if reply.action == "ESCALATE":
            self.pause_session(s, sess, reason="accommodation_requested", actor=actor)
            self._audit(s, sess, "ACCOMMODATION_ESCALATED", actor=actor, payload={"utterance": raw_transcript})
            return {"action": reply.action, "ai_message": reply.message, "status": sess.status}

        if reply.action in {"REPEAT", "CLARIFY", "REFUSE_ANSWER"}:
            ev_map = {"REPEAT": "REPEATED", "CLARIFY": "CLARIFIED", "REFUSE_ANSWER": "CLARIFIED"}
            self._record_q_event(s, sess, cur_q.question_id, ev_map[reply.action])
            self.record_transcript_segment(s, sess, raw_text=reply.message, speaker="AI", question_id=cur_q.question_id)
            return {"action": reply.action, "ai_message": reply.message, "status": sess.status}

        warnings = ["LOW_TRANSCRIPT_CONFIDENCE"] if confidence < 0.65 else []
        ans = InterviewAnswer(
            id=_new_id("ANS"),
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            question_id=cur_q.question_id,
            raw_transcript=raw_transcript,
            normalized_transcript=normalized_transcript or raw_transcript,
            candidate_correction=candidate_correction,
            confidence=confidence,
            recognition_warnings=warnings,
            completion_status="COMPLETE",
            ended_at=_utcnow(),
        )
        s.add(ans)
        self._record_q_event(s, sess, cur_q.question_id, "COMPLETED", f"complete-{sess.id}-{cur_q.question_id}")
        self._transition(s, sess, IS.ANSWER_CAPTURED, actor=actor)

        if reply.advance_question:
            sess.current_question_seq += 1
            if sess.current_question_seq <= len(qs):
                self._transition(s, sess, IS.QUESTION_PRESENTED, actor="ai_interviewer")
                nxt_q = self.get_current_question(s, sess)
                if nxt_q:
                    nxt_q.presented = True
                    self._record_q_event(s, sess, nxt_q.question_id, "PRESENTED", f"present-{sess.id}-{nxt_q.question_id}-{sess.current_question_seq}")
            elif reply.open_coding and sess.coding_assessment_id:
                self._transition(s, sess, IS.CODING_ASSESSMENT_READY, actor="ai_interviewer")
                self._transition(s, sess, IS.CODING_ASSESSMENT_IN_PROGRESS, actor="ai_interviewer")
            elif reply.complete_interview:
                self.complete_session(s, sess, actor=actor)

        self.record_transcript_segment(s, sess, raw_text=reply.message, speaker="AI", question_id=cur_q.question_id)
        return {
            "action": reply.action,
            "ai_message": reply.message,
            "status": sess.status,
            "answer_id": ans.id,
            "current_question_seq": sess.current_question_seq,
        }

    def save_draft_code(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        assessment_id: str | None,
        language: str,
        source_code: str,
    ) -> None:
        target_id = assessment_id or sess.coding_assessment_id
        if not target_id:
            return
        task = s.scalar(
            select(SessionCodingTask).where(
                SessionCodingTask.interview_session_id == sess.id,
                SessionCodingTask.assessment_id == target_id,
            )
        )
        if task and not task.is_submitted:
            task.latest_language = language
            task.draft_code = source_code

    def save_audio_recording(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        audio_bytes: bytes,
        media_type: str = "audio/webm",
        question_id: str | None = None,
    ) -> RecordingArtifact:
        consent = s.scalar(
            select(InterviewConsent)
            .where(InterviewConsent.interview_session_id == sess.id)
            .order_by(InterviewConsent.consented_at.desc())
        )
        if not (consent and consent.recording_consented and self.ctx.settings.interview_recording_enabled):
            raise PermissionError("Audio recording is not consented or recording is disabled.")
        rel_key = f"interviews/{sess.id}/audio_{_new_id('AUD')}.webm"
        dest = self.ctx.settings.local_storage_dir / rel_key
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(audio_bytes)
        art = RecordingArtifact(
            id=_new_id("REC"),
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            media_type=media_type,
            storage_key=rel_key,
            consented=True,
        )
        s.add(art)
        self._audit(s, sess, "AUDIO_RECORDING_SAVED", actor="candidate", payload={"question_id": question_id, "key": rel_key})
        return art

    def _ensure_coding_task_unlocked(self, s: Session, sess: InterviewSession, assessment_id: str) -> None:
        tasks = list(
            s.scalars(
                select(SessionCodingTask)
                .where(SessionCodingTask.interview_session_id == sess.id)
                .order_by(SessionCodingTask.sequence.asc())
            ).all()
        )
        target = next((t for t in tasks if t.assessment_id == assessment_id), None)
        if target is None:
            return
        for t in tasks:
            if t.sequence < target.sequence and not t.is_submitted:
                raise ValueError("Complete and submit the previous coding question before unlocking this one.")

    def run_code(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        language: str,
        source_code: str,
        assessment_id: str | None = None,
        actor: str = "candidate",
    ) -> dict:
        self._require_not_killed()
        target_id = assessment_id or sess.coding_assessment_id
        if not target_id:
            raise ValueError("No coding assessment is configured for this interview session.")
        self._ensure_coding_task_unlocked(s, sess, target_id)
        existing_final = s.scalar(
            select(CodingSubmission).where(
                CodingSubmission.interview_session_id == sess.id,
                CodingSubmission.assessment_id == target_id,
                CodingSubmission.is_final == True,  # noqa: E712
            )
        )
        if existing_final:
            raise ValueError("Final coding submission is already frozen; no further runs allowed.")

        assessment = s.get(CodingAssessment, target_id)
        if assessment is None:
            raise ValueError("Coding assessment definition not found.")
        self.save_draft_code(s, sess, assessment_id=target_id, language=language, source_code=source_code)

        prior_count = len(
            s.scalars(
                select(CodeExecutionRun).where(CodeExecutionRun.interview_session_id == sess.id)
            ).all()
        )
        run_id = _new_id("RUN")
        sbx_id = _new_id("SBX")
        sbx = SandboxSession(
            id=sbx_id,
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            run_id=run_id,
            backend=self.ctx.settings.sandbox_mode,
            status="RUNNING",
        )
        s.add(sbx)
        s.flush()

        res = self.sandbox.execute(
            language=language,
            source_code=source_code,
            sample_tests=list(assessment.sample_tests or []),
            hidden_tests=list(assessment.hidden_tests or []),
            entrypoint=getattr(assessment, "entrypoint", "solve") or "solve",
            timeout_seconds=assessment.time_limit_seconds,
        )
        sbx.status = "DESTROYED"
        sbx.destroyed_at = _utcnow()

        run_row = CodeExecutionRun(
            id=run_id,
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            assessment_id=assessment.id,
            run_number=prior_count + 1,
            language=language,
            source_code=source_code,
            status=res.status,
            exit_code=res.exit_code,
            stdout=res.stdout,
            stderr=res.stderr,
            duration_ms=res.duration_ms,
            visible_passed=res.visible_passed,
            visible_total=res.visible_total,
            hidden_passed=res.hidden_passed,
            hidden_total=res.hidden_total,
            security_flags=res.security_flags,
        )
        s.add(run_row)
        for o in res.outcomes:
            s.add(
                CodeTestResult(
                    run_id=run_id,
                    interview_session_id=sess.id,
                    application_id=sess.application_id,
                    interview_round_id=sess.interview_round_id,
                    case_name=o.case_name,
                    is_hidden=o.is_hidden,
                    passed=o.passed,
                    actual_output=o.actual_output,
                    error_message=o.error_message,
                )
            )
        if res.security_flags:
            self._audit(s, sess, "SANDBOX_SECURITY_FLAG", actor=actor, payload={"run_id": run_id, "flags": res.security_flags})

        return {
            "run_id": run_id,
            "run_number": run_row.run_number,
            "status": res.status,
            "stdout": res.stdout,
            "stderr": res.stderr,
            "duration_ms": res.duration_ms,
            "visible_passed": res.visible_passed,
            "visible_total": res.visible_total,
            "visible_results": [
                {
                    "name": o.case_name,
                    "passed": o.passed,
                    "actual_output": o.actual_output,
                    "error": o.error_message,
                }
                for o in res.outcomes
                if not o.is_hidden
            ],
            "security_flags": res.security_flags,
        }

    def submit_code(
        self,
        s: Session,
        sess: InterviewSession,
        *,
        language: str,
        source_code: str,
        assessment_id: str | None = None,
        actor: str = "candidate",
    ) -> CodingSubmission:
        self._require_not_killed()
        target_id = assessment_id or sess.coding_assessment_id
        if not target_id:
            raise ValueError("No coding assessment configured.")
        self._ensure_coding_task_unlocked(s, sess, target_id)
        existing = s.scalar(
            select(CodingSubmission).where(
                CodingSubmission.interview_session_id == sess.id,
                CodingSubmission.assessment_id == target_id,
                CodingSubmission.is_final == True,  # noqa: E712
            )
        )
        if existing:
            raise ValueError("Final coding submission is already frozen.")

        # Execute final run against sample + hidden tests
        self.run_code(s, sess, language=language, source_code=source_code, assessment_id=target_id, actor=actor)
        sub = CodingSubmission(
            id=_new_id("SUB"),
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            assessment_id=target_id,
            language=language,
            source_code=source_code,
            code_sha256=hashlib.sha256(source_code.encode("utf-8")).hexdigest(),
            is_final=True,
        )
        s.add(sub)
        task = s.scalar(
            select(SessionCodingTask).where(
                SessionCodingTask.interview_session_id == sess.id,
                SessionCodingTask.assessment_id == target_id,
            )
        )
        if task:
            task.is_submitted = True
            task.latest_language = language
            task.draft_code = source_code
        if IS(sess.status) in {
            IS.CODING_ASSESSMENT_READY, IS.CODING_ASSESSMENT_IN_PROGRESS,
            IS.CODE_EXECUTION_PENDING, IS.CODE_EXECUTION_RUNNING, IS.CODE_EXECUTION_COMPLETED,
            IS.QUESTION_PRESENTED, IS.ANSWER_CAPTURED, IS.INTERVIEW_IN_PROGRESS,
        }:
            self._transition(s, sess, IS.CODING_SUBMISSION_FINALIZED, actor=actor)
        self._audit(s, sess, "CODING_SUBMISSION_FINALIZED", actor=actor, payload={"submission_id": sub.id, "sha256": sub.code_sha256})
        return sub

    def record_proctor_presence(
        self, s: Session, sess: InterviewSession, *, proctor_email: str, presence_state: str
    ) -> ProctorSession:
        ps = s.scalar(
            select(ProctorSession).where(
                ProctorSession.interview_session_id == sess.id,
                ProctorSession.proctor_email == proctor_email.strip().lower(),
            )
        )
        if ps is None:
            raise PermissionError("Proctor is not assigned to this interview session.")
        ps.presence_state = presence_state.upper()
        if ps.presence_state == "PRESENT" and not ps.joined_at:
            ps.joined_at = _utcnow()
        elif ps.presence_state in {"DISCONNECTED", "LEFT"}:
            ps.left_at = _utcnow()
        self._audit(s, sess, "PROCTOR_PRESENCE", actor=proctor_email, payload={"state": ps.presence_state})
        return ps

    def record_proctor_incident(
        self, s: Session, sess: InterviewSession, *, proctor_email: str, category: str, note: str, escalated: bool = False
    ) -> ProctorIncident:
        ps = s.scalar(
            select(ProctorSession).where(
                ProctorSession.interview_session_id == sess.id,
                ProctorSession.proctor_email == proctor_email.strip().lower(),
            )
        )
        if ps is None:
            raise PermissionError("Proctor is not assigned to this interview session.")
        inc = ProctorIncident(
            interview_session_id=sess.id,
            application_id=sess.application_id,
            interview_round_id=sess.interview_round_id,
            proctor_email=proctor_email.strip().lower(),
            category=category or "operational",
            note=note.strip(),
            escalated=escalated,
        )
        s.add(inc)
        self._audit(s, sess, "PROCTOR_INCIDENT", actor=proctor_email, payload={"category": category, "escalated": escalated})
        return inc

    def complete_session(self, s: Session, sess: InterviewSession, *, interrupted: bool = False, actor: str = "candidate") -> InterviewReport:
        if interrupted:
            if IS(sess.status) not in {IS.INTERVIEW_INTERRUPTED, IS.REPORT_READY}:
                self._transition(s, sess, IS.INTERVIEW_INTERRUPTED, actor=actor, reason="interrupted")
        else:
            if IS(sess.status) not in {IS.INTERVIEW_COMPLETED, IS.ARTIFACTS_PENDING, IS.REPORT_PENDING, IS.REPORT_READY}:
                self._transition(s, sess, IS.INTERVIEW_COMPLETING, actor=actor)
                self._transition(s, sess, IS.INTERVIEW_COMPLETED, actor=actor)
        sess.jitsi_room_closed = True
        sess.completed_at = sess.completed_at or _utcnow()
        return self.generate_report(s, sess, actor=actor)

    def generate_report(self, s: Session, sess: InterviewSession, *, actor: str = "system",
                        notify: bool | None = None) -> InterviewReport:
        """notify=None: the Phase 3 admin e-mail is sent unless the consolidated evaluation e-mail (Review Update
        Part 2) replaces it - i.e. CONSOLIDATED_EVALUATION_EMAIL=true and Phase 4 will send the single e-mail."""
        existing = s.scalar(select(InterviewReport).where(InterviewReport.interview_session_id == sess.id))
        app = s.get(Application, sess.application_id)
        cand = s.get(Candidate, app.candidate_id) if app else None
        job = s.get(JobOpening, app.job_id) if app else None
        q_set = self._get_session_questions(s, sess)
        c_tasks = list(
            s.scalars(
                select(SessionCodingTask)
                .where(SessionCodingTask.interview_session_id == sess.id)
                .order_by(SessionCodingTask.sequence.asc())
            ).all()
        )
        answers = list(s.scalars(select(InterviewAnswer).where(InterviewAnswer.interview_session_id == sess.id)).all())
        segments = list(s.scalars(select(TranscriptSegment).where(TranscriptSegment.interview_session_id == sess.id).order_by(TranscriptSegment.id.asc())).all())
        runs = list(s.scalars(select(CodeExecutionRun).where(CodeExecutionRun.interview_session_id == sess.id).order_by(CodeExecutionRun.run_number.asc())).all())
        subs = list(s.scalars(select(CodingSubmission).where(CodingSubmission.interview_session_id == sess.id, CodingSubmission.is_final == True)).all())  # noqa: E712
        incidents = list(s.scalars(select(ProctorIncident).where(ProctorIncident.interview_session_id == sess.id)).all())
        consents = list(s.scalars(select(InterviewConsent).where(InterviewConsent.interview_session_id == sess.id)).all())

        sub = subs[-1] if subs else None
        summary = {
            "session_id": sess.id,
            "selected_set": sess.selected_set,
            "question_bank_version": sess.question_bank_version,
            "final_status": sess.status,
            "started_at": sess.started_at.isoformat() if sess.started_at else None,
            "completed_at": sess.completed_at.isoformat() if sess.completed_at else None,
            "ai_provider": sess.ai_provider,
            "ai_model": sess.ai_model,
            "consent_recorded": bool(consents),
            "transcription_consented": bool(consents and consents[-1].transcription_consented),
            "recording_consented": bool(consents and consents[-1].recording_consented),
            "questions_answered": len(answers),
            "answers": [
                {
                    "question_id": a.question_id,
                    "raw_transcript": a.raw_transcript,
                    "normalized_transcript": a.normalized_transcript,
                    "confidence": a.confidence,
                    "warnings": a.recognition_warnings,
                    "status": a.completion_status,
                }
                for a in answers
            ],
            "transcript_segment_count": len(segments),
            "coding": {
                "total_runs": len(runs),
                "final_submitted": bool(sub),
                "submissions_count": len(subs),
                "final_language": sub.language if sub else None,
                "final_code_sha256": sub.code_sha256 if sub else None,
                "latest_visible_passed": runs[-1].visible_passed if runs else 0,
                "latest_visible_total": runs[-1].visible_total if runs else 0,
                "latest_hidden_passed": runs[-1].hidden_passed if runs else 0,
                "latest_hidden_total": runs[-1].hidden_total if runs else 0,
                "security_flags": sorted({f for r in runs for f in (r.security_flags or [])}),
            },
            "submissions": [
                {
                    "assessment_id": sb.assessment_id,
                    "language": sb.language,
                    "source_code": sb.source_code,
                    "code_sha256": sb.code_sha256,
                }
                for sb in subs
            ],
            "proctor_incidents": [
                {"category": i.category, "note": i.note, "escalated": i.escalated, "at": i.occurred_at.isoformat()}
                for i in incidents
            ],
        }
        exp_level = str((app.profile_snapshot or {}).get("experience_level") or "Mid-Level") if app else "Mid-Level"
        evaluation = evaluate_interview_performance(
            candidate_name=cand.full_name if cand else "Candidate",
            candidate_id=cand.id if cand else sess.application_id,
            job_title=job.title if job else "Role",
            experience_level=exp_level,
            session_id=sess.id,
            session_status=sess.status,
            started_at=summary["started_at"],
            completed_at=summary["completed_at"],
            questions_asked=[
                {
                    "question_id": q.question_id,
                    "sequence": q.sequence,
                    "difficulty": q.difficulty,
                    "source_type": q.source_type,
                    "competency": q.competency,
                    "question_text": q.question_text,
                }
                for q in q_set
            ],
            answers=summary["answers"],
            coding_tasks=[{"assessment_id": t.assessment_id, "question_type": t.question_type} for t in c_tasks],
            runs=[
                {
                    "assessment_id": r.assessment_id,
                    "language": r.language,
                    "visible_passed": r.visible_passed,
                    "visible_total": r.visible_total,
                    "hidden_passed": r.hidden_passed,
                    "hidden_total": r.hidden_total,
                }
                for r in runs
            ],
            submissions=summary["submissions"],
            proctor_incidents=summary["proctor_incidents"],
        )

        pdf_bytes = build_interview_pdf_bytes(summary, evaluation)
        pdf_rel = f"interviews/{sess.id}/report.pdf"
        pdf_dest = self.ctx.settings.local_storage_dir / pdf_rel
        pdf_dest.parent.mkdir(parents=True, exist_ok=True)
        pdf_dest.write_bytes(pdf_bytes)

        payload_bytes = json.dumps(summary, sort_keys=True).encode("utf-8")
        art_key = f"interviews/{sess.id}/report.json"
        s.add(
            InterviewArtifact(
                id=_new_id("ART"),
                interview_session_id=sess.id,
                application_id=sess.application_id,
                interview_round_id=sess.interview_round_id,
                artifact_type="REPORT",
                storage_key=art_key,
                content_sha256=hashlib.sha256(payload_bytes).hexdigest(),
            )
        )
        s.add(
            InterviewArtifact(
                id=_new_id("PDF"),
                interview_session_id=sess.id,
                application_id=sess.application_id,
                interview_round_id=sess.interview_round_id,
                artifact_type="REPORT_PDF",
                storage_key=pdf_rel,
                content_sha256=hashlib.sha256(pdf_bytes).hexdigest(),
            )
        )
        if existing:
            existing.session_status = sess.status
            existing.summary = summary
            existing.evaluation = evaluation
            existing.pdf_storage_key = pdf_rel
            rep = existing
        else:
            rep = InterviewReport(
                id=_new_id("REP"),
                interview_session_id=sess.id,
                application_id=sess.application_id,
                interview_round_id=sess.interview_round_id,
                interview_id=sess.interview_id,
                session_status=sess.status,
                summary=summary,
                evaluation=evaluation,
                pdf_storage_key=pdf_rel,
            )
            s.add(rep)

        if IS(sess.status) in {IS.INTERVIEW_COMPLETED, IS.ARTIFACTS_PENDING, IS.REPORT_PENDING}:
            self._transition(s, sess, IS.REPORT_READY, actor=actor)
        if notify is None:
            notify = not (self.ctx.settings.consolidated_evaluation_email and self.ctx.settings.evaluation_enabled)
        if notify:
            self._enqueue_admin_report_email(s, sess, rep, evaluation)
        return rep

    def _enqueue_admin_report_email(
        self, s: Session, sess: InterviewSession, rep: InterviewReport, evaluation: dict
    ) -> None:
        admins = self.ctx.settings.scheduling_admins
        if not admins:
            return
        pdf_url = f"{self.ctx.settings.app_base_url}/dashboard/{sess.application_id}/interview/{sess.id}/report.pdf"
        dash_url = f"{self.ctx.settings.app_base_url}/dashboard/{sess.application_id}"
        cand_name = evaluation.get("candidate_name") or "Candidate"
        job_title = evaluation.get("job_title") or "Role"
        overall = evaluation.get("overall_score_out_of_10", 0.0)
        cat_rows = "".join(
            f"<tr><td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;'>{html.escape(str(c['name']))}</td>"
            f"<td style='padding:6px 10px;border-bottom:1px solid #e2e8f0;font-weight:700;color:#1d4ed8;'>{c['score']} / {c['max']}</td></tr>"
            for c in evaluation.get("categories", [])
        )
        body_text = (
            f"AI Interview Performance Report Ready\n\n"
            f"Candidate: {cand_name}\n"
            f"Role: {job_title}\n"
            f"Session: {sess.id} ({sess.status})\n"
            f"Overall Score: {overall} / 10\n\n"
            f"Download PDF Report: {pdf_url}\n"
            f"View in Dashboard: {dash_url}\n"
        )
        body_html = f"""<!DOCTYPE html>
<html lang="en"><body style="margin:0;padding:24px;font-family:Arial,sans-serif;background:#f4f7fb;color:#0f172a;">
  <div style="max-width:640px;margin:0 auto;background:#fff;border:1px solid #e2e8f0;border-radius:12px;overflow:hidden;">
    <div style="background:#0f172a;color:#fff;padding:22px 26px;border-bottom:4px solid #2563eb;">
      <div style="font-size:11px;letter-spacing:1.2px;text-transform:uppercase;color:#93c5fd;font-weight:700;">{html.escape(self.ctx.settings.company_name)}</div>
      <h2 style="margin:6px 0 0;font-size:20px;">AI Interview Performance Report – {html.escape(cand_name)}</h2>
    </div>
    <div style="padding:24px 26px;font-size:14px;line-height:1.6;">
      <div style="background:#f8fafc;border:1px solid #cbd5e1;border-left:4px solid #2563eb;border-radius:8px;padding:14px 16px;margin-bottom:18px;">
        <div><strong>Candidate:</strong> {html.escape(cand_name)} &middot; <strong>Role:</strong> {html.escape(job_title)}</div>
        <div><strong>Session:</strong> {html.escape(sess.id)} &middot; <strong>Status:</strong> {html.escape(sess.status)}</div>
        <div style="margin-top:6px;font-size:16px;"><strong>Overall Score:</strong> <span style="color:#1d4ed8;">{overall} / 10</span></div>
      </div>
      <table style="width:100%;border-collapse:collapse;font-size:13px;margin-bottom:18px;">
        <thead><tr style="background:#f1f5f9;"><th style="text-align:left;padding:8px 10px;">Category</th><th style="text-align:left;padding:8px 10px;">Score</th></tr></thead>
        <tbody>{cat_rows}</tbody>
      </table>
      <p style="margin:20px 0;">
        <a href="{html.escape(pdf_url)}" style="display:inline-block;background:#2563eb;color:#fff;text-decoration:none;padding:11px 20px;border-radius:8px;font-weight:600;margin-right:8px;">Download PDF Report</a>
        <a href="{html.escape(dash_url)}" style="display:inline-block;background:#0f172a;color:#fff;text-decoration:none;padding:11px 20px;border-radius:8px;font-weight:600;">View in Dashboard</a>
      </p>
      <p style="font-size:12px;color:#64748b;">Note: AI evaluations are evidence-based summaries for authorized human review only.</p>
    </div>
  </div>
</body></html>"""
        for admin_email in admins:
            idemp = f"p3-admin-report-{sess.id}-{admin_email}"
            if s.scalar(select(EmailOutbox).where(EmailOutbox.idempotency_key == idemp)):
                continue
            s.add(
                EmailOutbox(
                    id=_new_id("OUT"),
                    idempotency_key=idemp,
                    category="INTERVIEW_REPORT",
                    template_key="phase3_admin_report",
                    template_version="v1",
                    application_id=sess.application_id,
                    to_addr=admin_email,
                    subject=f"Interview Report Ready – {cand_name} ({job_title})",
                    body_text=body_text,
                    body_html=body_html,
                    rfc822_message_id=f"<p3-rep-{sess.id}@vtabsquare.local>",
                    status="PENDING",
                )
            )

    def get_workspace_state(self, s: Session, sess: InterviewSession) -> dict:
        app = s.get(Application, sess.application_id)
        cand = s.get(Candidate, app.candidate_id) if app else None
        job = s.get(JobOpening, app.job_id) if app else None
        qs = self._get_session_questions(s, sess)
        cur_q = self.get_current_question(s, sess)
        consent = s.scalar(
            select(InterviewConsent)
            .where(InterviewConsent.interview_session_id == sess.id)
            .order_by(InterviewConsent.consented_at.desc())
        )
        dc = s.scalar(
            select(InterviewDeviceCheck)
            .where(InterviewDeviceCheck.interview_session_id == sess.id)
            .order_by(InterviewDeviceCheck.checked_at.desc())
        )
        c_tasks = list(
            s.scalars(
                select(SessionCodingTask)
                .where(SessionCodingTask.interview_session_id == sess.id)
                .order_by(SessionCodingTask.sequence.asc())
            ).all()
        )
        coding_tasks_view: list[dict] = []
        prior_all_submitted = True
        for t in c_tasks:
            ca = s.get(CodingAssessment, t.assessment_id)
            if ca is None:
                continue
            locked = not prior_all_submitted
            if not t.is_submitted:
                prior_all_submitted = False
            coding_tasks_view.append({
                "sequence": t.sequence,
                "id": ca.id,
                "title": ca.title,
                "difficulty": t.difficulty,
                "question_type": t.question_type,
                "problem_statement": ca.problem_statement,
                "constraints": ca.constraints,
                "supported_languages": ca.supported_languages,
                "starter_code": ca.starter_code,
                "sample_tests": ca.sample_tests,
                "time_limit_seconds": ca.time_limit_seconds,
                "final_submitted": t.is_submitted,
                "locked": locked,
                "latest_language": t.latest_language,
                "latest_code": t.draft_code,
            })

        assessment = s.get(CodingAssessment, sess.coding_assessment_id) if sess.coding_assessment_id else None
        sub = s.scalar(
            select(CodingSubmission).where(
                CodingSubmission.interview_session_id == sess.id,
                CodingSubmission.is_final == True,  # noqa: E712
            )
        )
        runs = list(
            s.scalars(
                select(CodeExecutionRun)
                .where(CodeExecutionRun.interview_session_id == sess.id)
                .order_by(CodeExecutionRun.run_number.desc())
            ).all()
        )
        proctor = s.scalar(select(ProctorSession).where(ProctorSession.interview_session_id == sess.id))
        segments = list(
            s.scalars(
                select(TranscriptSegment)
                .where(TranscriptSegment.interview_session_id == sess.id)
                .order_by(TranscriptSegment.id.asc())
            ).all()
        )
        first_task = coding_tasks_view[0] if coding_tasks_view else None
        return {
            "session_id": sess.id,
            "application_id": sess.application_id,
            "selected_set": sess.selected_set,
            "question_bank_version": sess.question_bank_version,
            "status": sess.status,
            "candidate_name": cand.full_name if cand else "",
            "job_title": job.title if job else "",
            "jitsi": {
                "domain": sess.jitsi_domain,
                "room_name": sess.jitsi_room_name,
                "closed": sess.jitsi_room_closed,
            },
            "consent": {
                "recorded": consent is not None,
                "transcription_consented": bool(consent and consent.transcription_consented),
                "recording_consented": bool(consent and consent.recording_consented),
                "proctoring_acknowledged": bool(consent and consent.proctoring_acknowledged),
            },
            "device_check": {
                "completed": dc is not None,
                "microphone_ok": bool(dc and dc.microphone_ok),
                "camera_ok": bool(dc and dc.camera_ok),
                "speaker_ok": bool(dc and dc.speaker_ok),
                "network_ok": bool(dc and dc.network_ok),
            },
            "total_questions": len(qs),
            "current_question_seq": sess.current_question_seq,
            "current_question": {
                "id": cur_q.question_id,
                "sequence": cur_q.sequence,
                "text": cur_q.question_text,
                "difficulty": cur_q.difficulty,
                "source_type": cur_q.source_type,
                "competency": cur_q.competency,
                "type": "technical" if cur_q.source_type == "BANK_A" else "scenario",
            } if cur_q else None,
            "transcript_segments": [
                {"speaker": seg.speaker, "text": seg.raw_text, "confidence": seg.confidence}
                for seg in segments[-30:]
            ],
            "coding_tasks": coding_tasks_view,
            "available_runtimes": detect_installed_runtimes(),
            "coding_assessment": first_task or ({
                "id": assessment.id,
                "title": assessment.title,
                "problem_statement": assessment.problem_statement,
                "constraints": assessment.constraints,
                "supported_languages": assessment.supported_languages,
                "starter_code": assessment.starter_code,
                "sample_tests": assessment.sample_tests,  # hidden_tests NEVER sent to candidate
                "time_limit_seconds": assessment.time_limit_seconds,
                "final_submitted": bool(sub),
                "latest_code": sub.source_code if sub else (runs[0].source_code if runs else (assessment.starter_code or {}).get("python", "")),
            } if assessment else None),
            "proctor_present": bool(proctor and proctor.presence_state == "PRESENT"),
            "proctor_assigned": bool(proctor),
        }
