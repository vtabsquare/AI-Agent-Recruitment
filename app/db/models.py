"""Database schema (works on PostgreSQL/Supabase and SQLite). All timestamps are naive UTC."""
from __future__ import annotations

import secrets
from datetime import datetime, timezone

from sqlalchemy import (
    JSON, Boolean, CheckConstraint, DateTime, Float, ForeignKey, Index, Integer, String, Text,
    UniqueConstraint, text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.domain.states import AppState, SchedState


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_id(prefix: str) -> str:
    return f"{prefix}-{utcnow():%Y%m%d}-{secrets.token_hex(4).upper()}"


class Base(DeclarativeBase):
    pass


_STATE_VALUES = ",".join(f"'{s.value}'" for s in AppState)


class JobOpening(Base):
    __tablename__ = "job_openings"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    title: Mapped[str] = mapped_column(String(200))
    aliases: Mapped[list] = mapped_column(JSON, default=list)
    department: Mapped[str] = mapped_column(String(200), default="")
    location: Mapped[str] = mapped_column(String(200), default="")
    employment_type: Mapped[str] = mapped_column(String(100), default="")
    status: Mapped[str] = mapped_column(String(16), default="ACTIVE")
    public_description: Mapped[str] = mapped_column(Text, default="")
    required_documents: Mapped[list] = mapped_column(JSON, default=list)
    authorized_reviewers: Mapped[list] = mapped_column(JSON, default=list)
    rubric_version: Mapped[str] = mapped_column(String(32))
    policy_version: Mapped[str] = mapped_column(String(32))
    template_version: Mapped[str] = mapped_column(String(32))
    shortlist_threshold: Mapped[float] = mapped_column(Float, default=70.0)
    config_hash: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (CheckConstraint("status IN ('ACTIVE','PAUSED','CLOSED')", name="ck_job_status"),)


class JobRequirement(Base):
    __tablename__ = "job_requirements"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    job_id: Mapped[str] = mapped_column(ForeignKey("job_openings.id"), index=True)
    criterion_key: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(32))
    required: Mapped[bool] = mapped_column(Boolean, default=False)
    weight: Mapped[int] = mapped_column(Integer)
    aliases: Mapped[list] = mapped_column(JSON, default=list)
    min_years: Mapped[float | None] = mapped_column(Float, nullable=True)
    rubric_description: Mapped[str] = mapped_column(Text, default="")
    rubric_version: Mapped[str] = mapped_column(String(32))
    __table_args__ = (
        UniqueConstraint("job_id", "criterion_key", "rubric_version", name="uq_job_criterion_version"),
        CheckConstraint("category IN ('SKILL','EXPERIENCE','EDUCATION','CERTIFICATION')", name="ck_req_category"),
        CheckConstraint("weight >= 0 AND weight <= 100", name="ck_req_weight"),
    )


class Candidate(Base):
    __tablename__ = "candidates"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True)
    full_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    name_source: Mapped[str] = mapped_column(String(32), default="EMAIL_HEADER")
    phone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    profile: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class Application(Base):
    __tablename__ = "applications"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    candidate_id: Mapped[str | None] = mapped_column(ForeignKey("candidates.id"), nullable=True, index=True)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("job_openings.id"), nullable=True, index=True)
    job_hint: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(48), default=AppState.APPLICATION_RECEIVED.value)
    version: Mapped[int] = mapped_column(Integer, default=1)
    source: Mapped[str] = mapped_column(String(32), default="GMAIL")
    source_message_id: Mapped[str] = mapped_column(String(255))
    thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    reply_to_addr: Mapped[str] = mapped_column(String(320))
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    profile_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    primary_document_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    duplicate_of: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint(f"state IN ({_STATE_VALUES})", name="ck_application_state"),
        Index("ix_app_candidate_job", "candidate_id", "job_id"),
    )


class EmailMessage(Base):
    __tablename__ = "email_messages"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    direction: Mapped[str] = mapped_column(String(3))
    provider_message_id: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    rfc822_message_id: Mapped[str] = mapped_column(String(512), default="", index=True)
    thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    in_reply_to: Mapped[str] = mapped_column(String(512), default="")
    references: Mapped[str] = mapped_column(Text, default="")
    from_addr: Mapped[str] = mapped_column(String(320), index=True)
    from_name: Mapped[str] = mapped_column(String(320), default="")
    to_addrs: Mapped[list] = mapped_column(JSON, default=list)
    subject: Mapped[str] = mapped_column(Text, default="")
    body_text: Mapped[str] = mapped_column(Text, default="")
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    auth_results: Mapped[str] = mapped_column(Text, default="")
    headers: Mapped[dict] = mapped_column(JSON, default=dict)
    intent: Mapped[str | None] = mapped_column(String(48), nullable=True)
    intent_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    intent_reasons: Mapped[list] = mapped_column(JSON, default=list)
    processing_status: Mapped[str] = mapped_column(String(32), default="NEW")
    application_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approval_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (CheckConstraint("direction IN ('IN','OUT')", name="ck_email_direction"),)


class EmailAttachment(Base):
    __tablename__ = "email_attachments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email_message_id: Mapped[int] = mapped_column(ForeignKey("email_messages.id"), index=True)
    original_filename: Mapped[str] = mapped_column(String(512))
    declared_mime: Mapped[str] = mapped_column(String(255))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64), index=True)
    storage_path: Mapped[str] = mapped_column(String(512))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CandidateDocument(Base):
    __tablename__ = "candidate_documents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attachment_id: Mapped[str] = mapped_column(ForeignKey("email_attachments.id"))
    original_filename: Mapped[str] = mapped_column(String(512))
    detected_type: Mapped[str] = mapped_column(String(16))
    size_bytes: Mapped[int] = mapped_column(Integer)
    sha256: Mapped[str] = mapped_column(String(64))
    storage_path: Mapped[str] = mapped_column(String(512))
    page_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    validation_status: Mapped[str] = mapped_column(String(16))
    validation_errors: Mapped[list] = mapped_column(JSON, default=list)
    malware_scan: Mapped[str] = mapped_column(String(32), default="NOT_SCANNED")
    text_source: Mapped[str] = mapped_column(String(16), default="NONE")
    text_quality: Mapped[str] = mapped_column(String(16), default="NONE")
    extracted_text: Mapped[str] = mapped_column(Text, default="")
    resume_likelihood: Mapped[float] = mapped_column(Float, default=0.0)
    is_primary_resume: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        UniqueConstraint("application_id", "sha256", name="uq_document_per_application"),
        CheckConstraint("validation_status IN ('VALID','INVALID')", name="ck_doc_validation"),
    )


class ConversationContext(Base):
    __tablename__ = "conversation_context"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    last_inbound_email_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_outbound_email_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    summary: Mapped[list] = mapped_column(JSON, default=list)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (UniqueConstraint("application_id", name="uq_conversation_application"),)


class ScreeningResult(Base):
    __tablename__ = "screening_results"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    job_id: Mapped[str] = mapped_column(String(64))
    rubric_version: Mapped[str] = mapped_column(String(32))
    report: Mapped[dict] = mapped_column(JSON)
    weighted_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    suggested_outcome: Mapped[str] = mapped_column(String(32))
    superseded: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ApprovalRequest(Base):
    __tablename__ = "approval_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    screening_result_id: Mapped[str] = mapped_column(String(64))
    job_id: Mapped[str] = mapped_column(String(64))
    reviewers: Mapped[list] = mapped_column(JSON)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    decision: Mapped[str | None] = mapped_column(String(32), nullable=True)
    decided_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decision_source_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    candidate_question: Mapped[str | None] = mapped_column(Text, nullable=True)
    human_review_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    policy_version: Mapped[str] = mapped_column(String(32))
    rubric_version: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    reissue_count: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('PENDING','DECIDED','EXPIRED','CANCELLED','SUPERSEDED')", name="ck_approval_status"),
    )


class WorkflowEvent(Base):
    __tablename__ = "workflow_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    application_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    from_state: Mapped[str | None] = mapped_column(String(48), nullable=True)
    to_state: Mapped[str | None] = mapped_column(String(48), nullable=True)
    source: Mapped[str] = mapped_column(String(32), default="SYSTEM")
    source_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    actor: Mapped[str] = mapped_column(String(320), default="agent")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    idempotency_key: Mapped[str | None] = mapped_column(String(255), unique=True, nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AgentTask(Base):
    __tablename__ = "agent_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_type: Mapped[str] = mapped_column(String(64), index=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=5)
    next_run_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True)
    locked_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    locked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    application_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('PENDING','RUNNING','DONE','DEAD','CANCELLED')", name="ck_task_status"),
    )


class EmailOutbox(Base):
    __tablename__ = "email_outbox"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), unique=True)
    category: Mapped[str] = mapped_column(String(32))
    template_key: Mapped[str] = mapped_column(String(64))
    template_version: Mapped[str] = mapped_column(String(32))
    application_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    to_addr: Mapped[str] = mapped_column(String(320))
    subject: Mapped[str] = mapped_column(Text)
    body_text: Mapped[str] = mapped_column(Text)
    body_html: Mapped[str] = mapped_column(Text, default="")
    thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    in_reply_to: Mapped[str] = mapped_column(String(512), default="")
    references: Mapped[str] = mapped_column(Text, default="")
    rfc822_message_id: Mapped[str] = mapped_column(String(512))
    status: Mapped[str] = mapped_column(String(16), default="PENDING", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    max_attempts: Mapped[int] = mapped_column(Integer, default=6)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    on_sent_action: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approval_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scheduling_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sending_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    attachment_paths: Mapped[list | None] = mapped_column(JSON, nullable=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    email_thread_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    __table_args__ = (
        CheckConstraint(
            "status IN ('PENDING','SENDING','SENT','DEAD','BLOCKED','CANCELLED')", name="ck_outbox_status"),
    )


class EmailThread(Base):
    """Canonical continuous email thread per (application, role_scope, recipient_email) (migration 0013)."""
    __tablename__ = "email_threads"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    recruiter_id: Mapped[str | None] = mapped_column(String(320), nullable=True)
    role_scope: Mapped[str] = mapped_column(String(16))  # CANDIDATE | RECRUITER
    recipient_email: Mapped[str] = mapped_column(String(320), index=True)
    subject: Mapped[str] = mapped_column(String(255))
    provider_thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    root_message_id: Mapped[str] = mapped_column(String(512), default="")
    last_message_id: Mapped[str] = mapped_column(String(512), default="")
    references: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        UniqueConstraint("application_id", "role_scope", "recipient_email", name="uq_email_thread_scope"),
        CheckConstraint("role_scope IN ('CANDIDATE','RECRUITER')", name="ck_email_thread_role_scope"),
    )


class AgentExecutionLog(Base):
    __tablename__ = "agent_execution_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    agent: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    application_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class IntegrationState(Base):
    __tablename__ = "integration_state"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SystemSetting(Base):
    __tablename__ = "system_settings"
    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_by: Mapped[str] = mapped_column(String(320), default="system")
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"
    version: Mapped[str] = mapped_column(String(64), primary_key=True)
    description: Mapped[str] = mapped_column(String(255), default="")
    applied_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# =====================================================================================================
# Phase 2 - Scheduling Agent tables. Every row links to application_id (+ round / request where relevant).
# Earlier attempts, offers, approvals and responses are never overwritten: each reschedule is a new row.
# =====================================================================================================
_SCHED_STATES = ",".join(f"'{s.value}'" for s in SchedState)


class InterviewRound(Base):
    __tablename__ = "interview_rounds"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    job_id: Mapped[str] = mapped_column(String(64))
    round_key: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    round_order: Mapped[int] = mapped_column(Integer, default=1)
    interview_type: Mapped[str] = mapped_column(String(32), default="VIDEO")
    duration_minutes: Mapped[int] = mapped_column(Integer, default=120)
    buffer_minutes: Mapped[int] = mapped_column(Integer, default=15)
    timezone: Mapped[str] = mapped_column(String(64))
    interviewers: Mapped[list] = mapped_column(JSON, default=list)       # all required attendees (panel)
    coordinator: Mapped[str] = mapped_column(String(320))                 # admin who approves availability
    alternate_admins: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    booking_lock: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        UniqueConstraint("application_id", "round_key", name="uq_round_per_application"),
        CheckConstraint("status IN ('PENDING','SCHEDULING','SCHEDULED','ON_HOLD','CLOSED')", name="ck_round_status"),
        CheckConstraint("duration_minutes > 0 AND duration_minutes <= 480", name="ck_round_duration"),
    )


class SchedulingRequest(Base):
    __tablename__ = "scheduling_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    interview_round_id: Mapped[str] = mapped_column(ForeignKey("interview_rounds.id"), index=True)
    parent_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    attempt_number: Mapped[int] = mapped_column(Integer, default=1)
    kind: Mapped[str] = mapped_column(String(16), default="INITIAL")  # INITIAL | RESCHEDULE | REBOOK
    status: Mapped[str] = mapped_column(String(48), default="SCHEDULING_REQUIRED")
    version: Mapped[int] = mapped_column(Integer, default=1)
    assigned_admin: Mapped[str] = mapped_column(String(320))
    candidate_preference: Mapped[dict] = mapped_column(JSON, default=dict)
    candidate_timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    window_start: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    window_end: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reason: Mapped[str] = mapped_column(Text, default="")
    hold_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    close_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint(f"status IN ({_SCHED_STATES})", name="ck_sched_request_status"),
        CheckConstraint("kind IN ('INITIAL','RESCHEDULE','REBOOK')", name="ck_sched_request_kind"),
    )


class SchedulingAttempt(Base):
    __tablename__ = "scheduling_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    scheduling_request_id: Mapped[str] = mapped_column(ForeignKey("scheduling_requests.id"), unique=True)
    parent_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    attempt_number: Mapped[int] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text, default="")
    outcome: Mapped[str | None] = mapped_column(String(48), nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AdminAvailabilityRequest(Base):
    __tablename__ = "admin_availability_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scheduling_request_id: Mapped[str] = mapped_column(ForeignKey("scheduling_requests.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    admin_email: Mapped[str] = mapped_column(String(320))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    purpose: Mapped[str] = mapped_column(String(32), default="AVAILABILITY")  # AVAILABILITY | CONFIRM
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    reminder_count: Mapped[int] = mapped_column(Integer, default=0)
    escalated_from: Mapped[str | None] = mapped_column(String(320), nullable=True)
    response_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    response_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    sent_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (
        CheckConstraint("status IN ('PENDING','RESPONDED','DECLINED','UNAVAILABLE','EXPIRED','SUPERSEDED',"
                        "'CLARIFICATION_REQUESTED','ESCALATED')", name="ck_aar_status"),
    )


class AdminAvailabilitySlot(Base):
    __tablename__ = "admin_availability_slots"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scheduling_request_id: Mapped[str] = mapped_column(ForeignKey("scheduling_requests.id"), index=True)
    admin_request_id: Mapped[str] = mapped_column(String(64))
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    start_utc: Mapped[datetime] = mapped_column(DateTime)
    end_utc: Mapped[datetime] = mapped_column(DateTime)
    timezone: Mapped[str] = mapped_column(String(64))
    source_text: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="PROPOSED")
    approved_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    approved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    invalid_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('PROPOSED','APPROVED','INVALID','OFFERED','BOOKING','BOOKED','WITHDRAWN',"
                        "'EXPIRED','UNAVAILABLE','RELEASED')", name="ck_slot_status"),
        CheckConstraint("end_utc > start_utc", name="ck_slot_order"),
    )


class CandidateSlotOffer(Base):
    __tablename__ = "candidate_slot_offers"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    scheduling_request_id: Mapped[str] = mapped_column(ForeignKey("scheduling_requests.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    options: Mapped[list] = mapped_column(JSON)  # [{"n": 1, "slot_id": "SLT-..."}]
    status: Mapped[str] = mapped_column(String(24), default="ACTIVE")
    display_timezone: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    reminder_count: Mapped[int] = mapped_column(Integer, default=0)
    response_kind: Mapped[str | None] = mapped_column(String(32), nullable=True)
    response_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    selected_slot_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    responded_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('ACTIVE','ACCEPTED','RESCHEDULE_REQUESTED','REJECTED','EXPIRED','SUPERSEDED',"
                        "'WITHDRAWN')", name="ck_offer_status"),
    )


class InterviewSlotReservation(Base):
    """Cross-application interview slot lock (migration 0011).

    A candidate's "Yes, I'm available" places a HELD reservation; the recruiter's "Confirm Interview" turns it
    CONFIRMED. A partial UNIQUE index on (resource_key, start_utc) for HELD/CONFIRMED rows makes double-booking of
    the same slot impossible at the database level on both SQLite and PostgreSQL; overlapping windows with a
    different start are rejected by an atomic INSERT ... WHERE NOT EXISTS (plus an advisory lock on PostgreSQL).
    """
    __tablename__ = "interview_slot_reservations"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    resource_key: Mapped[str] = mapped_column(String(320), default="global")
    slot_date: Mapped[str] = mapped_column(String(10))          # YYYY-MM-DD in the round timezone
    slot_key: Mapped[str] = mapped_column(String(32))           # MORNING | AFTERNOON | CUSTOM
    start_utc: Mapped[datetime] = mapped_column(DateTime)
    end_utc: Mapped[datetime] = mapped_column(DateTime)
    timezone: Mapped[str] = mapped_column(String(64))
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    scheduling_request_id: Mapped[str] = mapped_column(String(64), index=True)
    admin_slot_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    interview_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="HELD")
    held_by: Mapped[str] = mapped_column(String(320), default="")
    confirmed_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    released_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('HELD','CONFIRMED','RELEASED')", name="ck_slot_reservation_status"),
        CheckConstraint("end_utc > start_utc", name="ck_slot_reservation_order"),
        Index("uq_slot_reservation_active", "resource_key", "start_utc", unique=True,
              sqlite_where=text("status IN ('HELD','CONFIRMED')"),
              postgresql_where=text("status IN ('HELD','CONFIRMED')")),
        Index("ix_slot_reservation_window", "resource_key", "slot_date"),
    )


class Interview(Base):
    __tablename__ = "interviews"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    interview_round_id: Mapped[str] = mapped_column(ForeignKey("interview_rounds.id"), index=True)
    scheduling_request_id: Mapped[str] = mapped_column(String(64))
    slot_id: Mapped[str] = mapped_column(String(64))
    booking_key: Mapped[str] = mapped_column(String(128), unique=True)
    start_utc: Mapped[datetime] = mapped_column(DateTime)
    end_utc: Mapped[datetime] = mapped_column(DateTime)
    timezone: Mapped[str] = mapped_column(String(64))
    interview_type: Mapped[str] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), default="BOOKING")
    meet_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    calendar_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    previous_interview_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancel_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('BOOKING','SCHEDULED','RESCHEDULED','CANCELLED','FAILED')",
                        name="ck_interview_status"),
    )


class InterviewAttendee(Base):
    __tablename__ = "interview_attendees"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_id: Mapped[str] = mapped_column(ForeignKey("interviews.id"), index=True)
    email: Mapped[str] = mapped_column(String(320))
    role: Mapped[str] = mapped_column(String(16))  # CANDIDATE | INTERVIEWER
    invitation_status: Mapped[str] = mapped_column(String(16), default="PENDING")
    __table_args__ = (UniqueConstraint("interview_id", "email", name="uq_attendee"),)


class CalendarEvent(Base):
    __tablename__ = "calendar_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_id: Mapped[str] = mapped_column(ForeignKey("interviews.id"), index=True)
    provider: Mapped[str] = mapped_column(String(32))
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    provider_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    html_link: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="CREATING")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MeetingLink(Base):
    __tablename__ = "meeting_links"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_id: Mapped[str] = mapped_column(ForeignKey("interviews.id"), index=True)
    provider_event_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")  # PENDING | READY | FAILED
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)


class SchedulingReminder(Base):
    __tablename__ = "scheduling_reminders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    scheduling_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    interview_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    target_id: Mapped[str] = mapped_column(String(64))  # AAR-/OFR-/INT- the reminder refers to
    recipient_type: Mapped[str] = mapped_column(String(24))  # ADMIN | CANDIDATE | INTERVIEW
    recipient: Mapped[str] = mapped_column(String(320))
    sequence: Mapped[int] = mapped_column(Integer)
    is_final: Mapped[bool] = mapped_column(Boolean, default=False)
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (
        CheckConstraint("status IN ('PENDING','SENT','CANCELLED','SKIPPED')", name="ck_reminder_status"),
    )


class SchedulingEvent(Base):
    """Immutable scheduling lifecycle log."""
    __tablename__ = "scheduling_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scheduling_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    event_type: Mapped[str] = mapped_column(String(64))
    from_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    actor: Mapped[str] = mapped_column(String(320), default="agent")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# =========================================================================== Phase 3 (AI Interview & Coding)
class InterviewSession(Base):
    __tablename__ = "interview_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # IVW-YYYYMMDD-...
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    interview_id: Mapped[str] = mapped_column(ForeignKey("interviews.id"), index=True)
    interview_round_id: Mapped[str] = mapped_column(ForeignKey("interview_rounds.id"), index=True)
    status: Mapped[str] = mapped_column(String(48), default="INTERVIEW_READY", index=True)
    jitsi_domain: Mapped[str] = mapped_column(String(255), default="meet.jit.si")
    jitsi_room_name: Mapped[str] = mapped_column(String(128), unique=True)
    jitsi_room_closed: Mapped[bool] = mapped_column(Boolean, default=False)
    question_plan_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    selected_set: Mapped[str] = mapped_column(String(8), default="A")  # A | B
    question_bank_version: Mapped[int] = mapped_column(Integer, default=1)
    coding_assessment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    current_question_seq: Mapped[int] = mapped_column(Integer, default=0)
    token_hash: Mapped[str] = mapped_column(String(128), default="")
    token_expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    paused_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ai_provider: Mapped[str] = mapped_column(String(64), default="deterministic")
    ai_model: Mapped[str] = mapped_column(String(128), default="policy-v1")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # --- Live Jitsi interview (migration 0007) ---
    meeting_status: Mapped[str] = mapped_column(String(32), default="SCHEDULED")  # SCHEDULED | LIVE | LIVE_ENDED | RESCHEDULED
    recruiter_token_hash: Mapped[str | None] = mapped_column(String(128), nullable=True)
    active_question_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tab_switch_count: Mapped[int] = mapped_column(Integer, default=0)
    live_started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    live_ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    live_report_pdf_path: Mapped[str | None] = mapped_column(String(512), nullable=True)


class InterviewParticipant(Base):
    __tablename__ = "interview_participants"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(24))  # CANDIDATE | AI_INTERVIEWER | PROCTOR | OBSERVER
    email: Mapped[str] = mapped_column(String(320), default="")
    display_name: Mapped[str] = mapped_column(String(255), default="")
    joined_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    left_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    is_present: Mapped[bool] = mapped_column(Boolean, default=False)


class InterviewQuestionPlan(Base):
    __tablename__ = "interview_question_plans"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    question_set: Mapped[str] = mapped_column(String(8), default="A")  # A | B
    interview_round_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    approval_status: Mapped[str] = mapped_column(String(24), default="APPROVED")
    title: Mapped[str] = mapped_column(String(255), default="")
    has_coding_assessment: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InterviewQuestion(Base):
    __tablename__ = "interview_questions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    plan_id: Mapped[str] = mapped_column(ForeignKey("interview_question_plans.id"), index=True)
    sequence: Mapped[int] = mapped_column(Integer)
    question_text: Mapped[str] = mapped_column(Text)
    spoken_form: Mapped[str] = mapped_column(Text, default="")
    competency: Mapped[str] = mapped_column(String(128), default="general")
    question_type: Mapped[str] = mapped_column(String(32), default="technical")
    expected_duration_seconds: Mapped[int] = mapped_column(Integer, default=180)
    clarification_notes: Mapped[str] = mapped_column(Text, default="")
    mandatory: Mapped[bool] = mapped_column(Boolean, default=True)
    rubric: Mapped[dict] = mapped_column(JSON, default=dict)
    language: Mapped[str] = mapped_column(String(32), default="en")
    bank_type: Mapped[str] = mapped_column(String(24), default="STANDARD")  # STANDARD | PRACTICAL | CANDIDATE
    difficulty: Mapped[str] = mapped_column(String(24), default="INTERMEDIATE")  # BASIC | INTERMEDIATE | ADVANCED
    skills: Mapped[list] = mapped_column(JSON, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    # --- Common Question Bank knowledge-base answer (migration 0007) ---
    reference_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    expected_key_points: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # --- Verbal / Coding question mode (migration 0009) ---
    question_mode: Mapped[str] = mapped_column(String(16), default="VERBAL")  # VERBAL | CODING
    programming_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    coding_spec: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class InterviewQuestionEvent(Base):
    __tablename__ = "interview_question_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    question_id: Mapped[str] = mapped_column(String(64), index=True)
    event_type: Mapped[str] = mapped_column(String(32))  # PRESENTED | REPEATED | CLARIFIED | SKIPPED | COMPLETED
    idempotency_key: Mapped[str | None] = mapped_column(String(128), unique=True, nullable=True)
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InterviewAnswer(Base):
    __tablename__ = "interview_answers"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    question_id: Mapped[str] = mapped_column(String(64), index=True)
    plan_version: Mapped[int] = mapped_column(Integer, default=1)
    raw_transcript: Mapped[str] = mapped_column(Text, default="")
    normalized_transcript: Mapped[str] = mapped_column(Text, default="")
    candidate_correction: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    recognition_warnings: Mapped[list] = mapped_column(JSON, default=list)
    followups: Mapped[list] = mapped_column(JSON, default=list)
    completion_status: Mapped[str] = mapped_column(String(24), default="COMPLETE")  # COMPLETE | INTERRUPTED | TIMED_OUT
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # --- Live AI semantic evaluation (migration 0007) ---
    answer_source: Mapped[str | None] = mapped_column(String(16), nullable=True)  # TEXT | VOICE | TEXT_VOICE
    audio_artifact_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    semantic_match_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    score_out_of_10: Mapped[int | None] = mapped_column(Integer, nullable=True)
    evaluation_result: Mapped[str | None] = mapped_column(String(16), nullable=True)  # Correct | Wrong
    ai_feedback: Mapped[str | None] = mapped_column(Text, nullable=True)
    evaluation_mode: Mapped[str | None] = mapped_column(String(24), nullable=True)  # llm_semantic | fallback
    evaluated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    recruiter_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    recruiter_override_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # --- Coding answer fields (migration 0009) ---
    submitted_code: Mapped[str | None] = mapped_column(Text, nullable=True)
    submitted_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    code_evaluation: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class TranscriptSegment(Base):
    __tablename__ = "transcript_segments"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    question_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    speaker: Mapped[str] = mapped_column(String(24), default="CANDIDATE")  # CANDIDATE | AI
    raw_text: Mapped[str] = mapped_column(Text)
    normalized_text: Mapped[str] = mapped_column(Text, default="")
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    low_confidence_flag: Mapped[bool] = mapped_column(Boolean, default=False)
    consented: Mapped[bool] = mapped_column(Boolean, default=True)
    timestamp_utc: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class RecordingArtifact(Base):
    __tablename__ = "recording_artifacts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    media_type: Mapped[str] = mapped_column(String(32), default="audio")
    storage_key: Mapped[str] = mapped_column(String(512))
    consented: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InterviewConsent(Base):
    __tablename__ = "interview_consents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    notice_version: Mapped[str] = mapped_column(String(32), default="v1.0")
    transcription_consented: Mapped[bool] = mapped_column(Boolean, default=False)
    recording_consented: Mapped[bool] = mapped_column(Boolean, default=False)
    proctoring_acknowledged: Mapped[bool] = mapped_column(Boolean, default=False)
    scope: Mapped[dict] = mapped_column(JSON, default=dict)
    consented_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InterviewDeviceCheck(Base):
    __tablename__ = "interview_device_checks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    microphone_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    camera_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    speaker_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    network_ok: Mapped[bool] = mapped_column(Boolean, default=False)
    browser_info: Mapped[str] = mapped_column(String(255), default="")
    details: Mapped[dict] = mapped_column(JSON, default=dict)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProctorSession(Base):
    __tablename__ = "proctor_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    proctor_email: Mapped[str] = mapped_column(String(320))
    presence_state: Mapped[str] = mapped_column(String(24), default="ASSIGNED")  # ASSIGNED | PRESENT | DISCONNECTED | LEFT
    joined_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    left_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class ProctorIncident(Base):
    __tablename__ = "proctor_incidents"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    proctor_email: Mapped[str] = mapped_column(String(320))
    category: Mapped[str] = mapped_column(String(64), default="operational")
    note: Mapped[str] = mapped_column(Text)
    escalated: Mapped[bool] = mapped_column(Boolean, default=False)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CodingAssessment(Base):
    __tablename__ = "coding_assessments"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    question_set: Mapped[str] = mapped_column(String(8), default="A")  # A | B
    interview_round_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    title: Mapped[str] = mapped_column(String(255))
    problem_statement: Mapped[str] = mapped_column(Text)
    constraints: Mapped[str] = mapped_column(Text, default="")
    supported_languages: Mapped[list] = mapped_column(JSON, default=lambda: ["python"])
    starter_code: Mapped[dict] = mapped_column(JSON, default=dict)
    sample_tests: Mapped[list] = mapped_column(JSON, default=list)
    hidden_tests: Mapped[list] = mapped_column(JSON, default=list)
    time_limit_seconds: Mapped[int] = mapped_column(Integer, default=5)
    memory_limit_mb: Mapped[int] = mapped_column(Integer, default=128)
    network_disabled: Mapped[bool] = mapped_column(Boolean, default=True)
    approval_status: Mapped[str] = mapped_column(String(24), default="APPROVED")
    difficulty: Mapped[str] = mapped_column(String(24), default="INTERMEDIATE")  # BASIC | INTERMEDIATE | ADVANCED
    question_type: Mapped[str] = mapped_column(String(24), default="CODING")  # CODING | SQL
    entrypoint: Mapped[str] = mapped_column(String(64), default="solve")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CodingSubmission(Base):
    __tablename__ = "coding_submissions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    assessment_id: Mapped[str] = mapped_column(ForeignKey("coding_assessments.id"))
    language: Mapped[str] = mapped_column(String(32), default="python")
    source_code: Mapped[str] = mapped_column(Text, default="")
    code_sha256: Mapped[str] = mapped_column(String(64), default="")
    is_final: Mapped[bool] = mapped_column(Boolean, default=False)
    submitted_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CodeExecutionRun(Base):
    __tablename__ = "code_execution_runs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    assessment_id: Mapped[str] = mapped_column(ForeignKey("coding_assessments.id"))
    run_number: Mapped[int] = mapped_column(Integer, default=1)
    language: Mapped[str] = mapped_column(String(32), default="python")
    source_code: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(24), default="PENDING")  # PENDING | RUNNING | COMPLETED | TIMEOUT | ERROR | BLOCKED
    exit_code: Mapped[int | None] = mapped_column(Integer, nullable=True)
    stdout: Mapped[str] = mapped_column(Text, default="")
    stderr: Mapped[str] = mapped_column(Text, default="")
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    visible_passed: Mapped[int] = mapped_column(Integer, default=0)
    visible_total: Mapped[int] = mapped_column(Integer, default=0)
    hidden_passed: Mapped[int] = mapped_column(Integer, default=0)
    hidden_total: Mapped[int] = mapped_column(Integer, default=0)
    security_flags: Mapped[list] = mapped_column(JSON, default=list)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class CodeTestResult(Base):
    __tablename__ = "code_test_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(ForeignKey("code_execution_runs.id"), index=True)
    interview_session_id: Mapped[str] = mapped_column(String(64), index=True)
    application_id: Mapped[str] = mapped_column(String(64))
    interview_round_id: Mapped[str] = mapped_column(String(64))
    case_name: Mapped[str] = mapped_column(String(128))
    is_hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    passed: Mapped[bool] = mapped_column(Boolean, default=False)
    actual_output: Mapped[str] = mapped_column(Text, default="")
    error_message: Mapped[str] = mapped_column(Text, default="")


class SandboxSession(Base):
    __tablename__ = "sandbox_sessions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64))
    interview_round_id: Mapped[str] = mapped_column(String(64))
    run_id: Mapped[str] = mapped_column(String(64), index=True)
    backend: Mapped[str] = mapped_column(String(32), default="subprocess_isolated")
    status: Mapped[str] = mapped_column(String(24), default="CREATED")  # CREATED | RUNNING | DESTROYED | FAILED
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    destroyed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class InterviewArtifact(Base):
    __tablename__ = "interview_artifacts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    artifact_type: Mapped[str] = mapped_column(String(32))  # TRANSCRIPT | CODE | REPORT | RECORDING
    storage_key: Mapped[str] = mapped_column(String(512))
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class InterviewReport(Base):
    __tablename__ = "interview_reports"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), unique=True, index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    interview_id: Mapped[str] = mapped_column(String(64))
    session_status: Mapped[str] = mapped_column(String(48))
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    evaluation: Mapped[dict] = mapped_column(JSON, default=dict)
    recruiter_review: Mapped[dict] = mapped_column(JSON, default=dict)
    pdf_storage_key: Mapped[str] = mapped_column(String(512), default="")
    generated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SessionQuestionSet(Base):
    """Persisted candidate-specific verbal question set for one interview session (never regenerated on refresh)."""
    __tablename__ = "session_question_sets"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    sequence: Mapped[int] = mapped_column(Integer)
    source_type: Mapped[str] = mapped_column(String(32), default="BANK_A")  # BANK_A | BANK_B | CANDIDATE_SPECIFIC
    question_id: Mapped[str] = mapped_column(String(64), index=True)
    question_text: Mapped[str] = mapped_column(Text)
    difficulty: Mapped[str] = mapped_column(String(24), default="INTERMEDIATE")
    competency: Mapped[str] = mapped_column(String(128), default="general")
    clarification_notes: Mapped[str] = mapped_column(Text, default="")
    presented: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # --- Live interview per-session question state (migration 0007) ---
    reference_answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    expected_key_points: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # --- Verbal / Coding question mode (migration 0009) ---
    question_mode: Mapped[str] = mapped_column(String(16), default="VERBAL")  # VERBAL | CODING
    programming_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    coding_spec: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    live_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # PENDING | LAUNCHED | ANSWERED | COMPLETED
    launched_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    recruiter_checked: Mapped[bool] = mapped_column(Boolean, default=False)
    recruiter_checked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # --- Verbal / Coding selection & metadata (migration 0009) ---
    question_mode: Mapped[str] = mapped_column(String(16), default="VERBAL")  # VERBAL | CODING
    programming_language: Mapped[str | None] = mapped_column(String(32), nullable=True)
    coding_spec: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    is_selected: Mapped[bool] = mapped_column(Boolean, default=True)
    # --- Resume-based AI question sections (migration 0012, widened in 0014): TECHNICAL | SCENARIO |
    #     EXPERIENCE_PROJECT | CODING | PROBLEM_SOLVING (legacy rows may still hold VERBAL) ---
    question_category: Mapped[str | None] = mapped_column(String(32), nullable=True)


class SessionCodingTask(Base):
    """Persisted coding/SQL tasks assigned to a candidate interview session (5-10 tasks) with auto-saved drafts."""
    __tablename__ = "session_coding_tasks"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    sequence: Mapped[int] = mapped_column(Integer)
    assessment_id: Mapped[str] = mapped_column(ForeignKey("coding_assessments.id"))
    title: Mapped[str] = mapped_column(String(255))
    difficulty: Mapped[str] = mapped_column(String(24), default="INTERMEDIATE")
    question_type: Mapped[str] = mapped_column(String(24), default="CODING")  # CODING | SQL
    latest_language: Mapped[str] = mapped_column(String(32), default="python")
    draft_code: Mapped[str] = mapped_column(Text, default="")
    is_submitted: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)


class CandidateQuestionSetSelection(Base):
    """Admin-selected Set A or Set B assignment for an individual candidate application."""
    __tablename__ = "candidate_question_set_selections"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    candidate_id: Mapped[str] = mapped_column(String(64), index=True)
    job_id: Mapped[str] = mapped_column(String(64), index=True)
    selected_set: Mapped[str] = mapped_column(String(8))  # A | B
    plan_id: Mapped[str] = mapped_column(String(64))
    question_bank_version: Mapped[int] = mapped_column(Integer, default=1)
    selected_by: Mapped[str] = mapped_column(String(320), default="admin")
    selected_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(24), default="SELECTED")  # SELECTED | LOCKED | OVERRIDDEN
    override_reason: Mapped[str] = mapped_column(Text, default="")
    assigned_question_ids: Mapped[list] = mapped_column(JSON, default=list)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)


class InterviewAuditEvent(Base):
    __tablename__ = "interview_audit_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    event_type: Mapped[str] = mapped_column(String(64))
    from_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    to_status: Mapped[str | None] = mapped_column(String(48), nullable=True)
    actor: Mapped[str] = mapped_column(String(320), default="system")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


# =========================================================================== Phase 4 (Evaluation, Follow-up, Recovery)
from app.domain.phase4_states import (  # noqa: E402
    ADMIN_DECISIONS, CANDIDATE_RESPONSES, SEVERITIES, EvalState, IncidentState, OnboardingState, _vals,
)


class EvaluationRubric(Base):
    """Approved, versioned interview evaluation rubric. Rows are never edited: a change is a new version."""
    __tablename__ = "evaluation_rubrics"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rubric_id: Mapped[str] = mapped_column(String(64), index=True)       # RUBRIC-...
    version: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[str] = mapped_column(String(64), default="*", index=True)  # "*" = applies to every role
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16), default="APPROVED")
    scale_max: Mapped[float] = mapped_column(Float, default=10.0)
    criteria: Mapped[list] = mapped_column(JSON, default=list)  # [{criterion_id, name, weight, description, ...}]
    content_sha256: Mapped[str] = mapped_column(String(64), default="")
    approved_by: Mapped[str] = mapped_column(String(320), default="config")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        UniqueConstraint("rubric_id", "version", name="uq_rubric_version"),
        CheckConstraint("status IN ('DRAFT','APPROVED','RETIRED')", name="ck_rubric_status"),
    )


class EvaluationRun(Base):
    __tablename__ = "evaluation_runs"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # EVR-...
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    interview_session_id: Mapped[str] = mapped_column(ForeignKey("interview_sessions.id"), index=True)
    interview_round_id: Mapped[str] = mapped_column(String(64))
    evaluation_version: Mapped[int] = mapped_column(Integer, default=1)
    artifact_version: Mapped[str] = mapped_column(String(64), default="")  # hash of the evidence used
    status: Mapped[str] = mapped_column(String(40), default=EvalState.EVALUATION_PENDING.value, index=True)
    rubric_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rubric_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    rubric_snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    model_provider: Mapped[str] = mapped_column(String(64), default="")
    model_name: Mapped[str] = mapped_column(String(128), default="")
    prompt_version: Mapped[str] = mapped_column(String(32), default="")
    llm_attempts: Mapped[int] = mapped_column(Integer, default=0)
    evidence_refs: Mapped[list] = mapped_column(JSON, default=list)
    evidence_summary: Mapped[dict] = mapped_column(JSON, default=dict)
    output: Mapped[dict] = mapped_column(JSON, default=dict)  # validated structured result
    validation_errors: Mapped[list] = mapped_column(JSON, default=list)
    review_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    human_review_status: Mapped[str | None] = mapped_column(String(32), nullable=True)  # HUMAN_REVIEW_REQUIRED ...
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        UniqueConstraint("interview_session_id", "evaluation_version", name="uq_eval_session_version"),
        CheckConstraint(f"status IN ({_vals(EvalState)})", name="ck_eval_run_status"),
    )


class EvaluationCriteriaResult(Base):
    __tablename__ = "evaluation_criteria_results"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    evaluation_run_id: Mapped[str] = mapped_column(ForeignKey("evaluation_runs.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_session_id: Mapped[str] = mapped_column(String(64))
    criterion_id: Mapped[str] = mapped_column(String(64))
    criterion_name: Mapped[str] = mapped_column(String(200))
    assessment: Mapped[str] = mapped_column(String(24))
    score: Mapped[float | None] = mapped_column(Float, nullable=True)
    evidence_references: Mapped[list] = mapped_column(JSON, default=list)
    reasoning: Mapped[str] = mapped_column(Text, default="")
    __table_args__ = (
        UniqueConstraint("evaluation_run_id", "criterion_id", name="uq_eval_criterion"),
        CheckConstraint("assessment IN ('EXCEEDS','MEETS','PARTIALLY_MEETS','DOES_NOT_MEET','INSUFFICIENT_EVIDENCE')",
                        name="ck_eval_criterion_assessment"),
    )


class EvaluationReport(Base):
    __tablename__ = "evaluation_reports"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # EVP-...
    evaluation_run_id: Mapped[str] = mapped_column(ForeignKey("evaluation_runs.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    interview_session_id: Mapped[str] = mapped_column(String(64))
    report_version: Mapped[int] = mapped_column(Integer, default=1)
    structured_result: Mapped[dict] = mapped_column(JSON, default=dict)
    pdf_storage_key: Mapped[str] = mapped_column(String(512), default="")
    pdf_sha256: Mapped[str] = mapped_column(String(64), default="")
    status: Mapped[str] = mapped_column(String(24), default="PENDING")
    generation_attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    generated_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        UniqueConstraint("evaluation_run_id", "report_version", name="uq_eval_report_version"),
        CheckConstraint("status IN ('PENDING','GENERATED','STORED','FAILED')", name="ck_eval_report_status"),
    )


class AdminDecisionRequest(Base):
    __tablename__ = "admin_decision_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # ADR-...
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    evaluation_run_id: Mapped[str] = mapped_column(ForeignKey("evaluation_runs.id"), index=True)
    evaluation_report_id: Mapped[str] = mapped_column(String(64))
    report_version: Mapped[int] = mapped_column(Integer, default=1)
    reviewers: Mapped[list] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    reminder_count: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('PENDING','DECIDED','EXPIRED','SUPERSEDED','CANCELLED')", name="ck_adr_status"),
        CheckConstraint("reminder_count IN (0, 1)", name="ck_adr_reminder_count"),
    )


class AdminDecision(Base):
    __tablename__ = "admin_decisions"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # ADD-...
    decision_request_id: Mapped[str] = mapped_column(ForeignKey("admin_decision_requests.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    evaluation_run_id: Mapped[str] = mapped_column(String(64))
    report_version: Mapped[int] = mapped_column(Integer)
    decision: Mapped[str] = mapped_column(String(32))
    approver: Mapped[str] = mapped_column(String(320))
    source: Mapped[str] = mapped_column(String(16), default="LINK")  # LINK | EMAIL | DASHBOARD
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)  # single-use
    note: Mapped[str] = mapped_column(Text, default="")
    onboarding_details: Mapped[dict] = mapped_column(JSON, default=dict)
    decided_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint(f"decision IN ({_vals(ADMIN_DECISIONS)})", name="ck_admin_decision"),
    )


class OnboardingRequest(Base):
    __tablename__ = "onboarding_requests"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # ONB-...
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    candidate_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    admin_decision_id: Mapped[str] = mapped_column(ForeignKey("admin_decisions.id"))
    evaluation_run_id: Mapped[str] = mapped_column(String(64))
    report_version: Mapped[int] = mapped_column(Integer, default=1)
    details_version: Mapped[int] = mapped_column(Integer, default=1)
    supersedes_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_details: Mapped[dict] = mapped_column(JSON, default=dict)
    approved_by: Mapped[str] = mapped_column(String(320))
    candidate_email: Mapped[str] = mapped_column(String(320))
    state: Mapped[str] = mapped_column(String(40), default=OnboardingState.ONBOARDING_APPROVED.value, index=True)
    template_key: Mapped[str] = mapped_column(String(64), default="p4_onboarding_invitation")
    template_version: Mapped[str] = mapped_column(String(32), default="")
    outbox_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    provider_message_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    thread_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    response_deadline: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reminder_count: Mapped[int] = mapped_column(Integer, default=0)
    reminder_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    reminder_sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    final_escalation_due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    clarification_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    last_response_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    __table_args__ = (
        # Mandatory business rule enforced by the database: at most ONE automated reminder per request.
        CheckConstraint("reminder_count IN (0, 1)", name="ck_onboarding_reminder_count"),
        CheckConstraint(f"state IN ({_vals(OnboardingState)})", name="ck_onboarding_state"),
    )


class OnboardingResponse(Base):
    __tablename__ = "onboarding_responses"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    onboarding_request_id: Mapped[str] = mapped_column(ForeignKey("onboarding_requests.id"), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    email_message_id: Mapped[int | None] = mapped_column(Integer, unique=True, nullable=True)
    response_type: Mapped[str] = mapped_column(String(32))
    confidence: Mapped[float] = mapped_column(Float, default=1.0)
    excerpt: Mapped[str] = mapped_column(Text, default="")
    is_duplicate: Mapped[bool] = mapped_column(Boolean, default=False)
    is_stale: Mapped[bool] = mapped_column(Boolean, default=False)
    action_taken: Mapped[str] = mapped_column(String(64), default="")
    received_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint(f"response_type IN ({_vals(CANDIDATE_RESPONSES)})", name="ck_onboarding_response_type"),
    )


class OnboardingReminder(Base):
    __tablename__ = "onboarding_reminders"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # UNIQUE: one reminder row - ever - per onboarding request.
    onboarding_request_id: Mapped[str] = mapped_column(ForeignKey("onboarding_requests.id"), unique=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(160), unique=True)
    due_at: Mapped[datetime] = mapped_column(DateTime, index=True)
    status: Mapped[str] = mapped_column(String(16), default="SCHEDULED")
    outbox_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    cancelled_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        CheckConstraint("status IN ('SCHEDULED','SENDING','SENT','CANCELLED','FAILED')", name="ck_onb_reminder_status"),
    )


class RecoveryIncident(Base):
    __tablename__ = "recovery_incidents"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # INC-...
    fingerprint: Mapped[str] = mapped_column(String(255), index=True)
    incident_type: Mapped[str] = mapped_column(String(64), index=True)
    failure_class: Mapped[str] = mapped_column(String(32), default="UNKNOWN")
    severity: Mapped[str] = mapped_column(String(8), default="SEV-3")
    status: Mapped[str] = mapped_column(String(40), default=IncidentState.INCIDENT_DETECTED.value, index=True)
    service: Mapped[str] = mapped_column(String(64))
    environment: Mapped[str] = mapped_column(String(16))
    summary: Mapped[str] = mapped_column(Text, default="")  # sanitized
    context: Mapped[dict] = mapped_column(JSON, default=dict)  # sanitized
    correlation_id: Mapped[str] = mapped_column(String(64), default="")
    application_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    interview_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    task_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    outbox_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    recovery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    processing_paused: Mapped[bool] = mapped_column(Boolean, default=False)
    quarantined: Mapped[bool] = mapped_column(Boolean, default=False)
    requires_ack: Mapped[bool] = mapped_column(Boolean, default=True)
    verify_after: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    acknowledged_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    resolution_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    __table_args__ = (
        CheckConstraint(f"status IN ({_vals(IncidentState)})", name="ck_incident_status"),
        CheckConstraint(f"severity IN ({_vals(SEVERITIES)})", name="ck_incident_severity"),
    )


class RecoveryAttempt(Base):
    __tablename__ = "recovery_attempts"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    incident_id: Mapped[str] = mapped_column(ForeignKey("recovery_incidents.id"), index=True)
    attempt_number: Mapped[int] = mapped_column(Integer)
    action: Mapped[str] = mapped_column(String(64))
    result: Mapped[str] = mapped_column(String(24), default="STARTED")
    verification: Mapped[str] = mapped_column(String(24), default="PENDING")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (
        UniqueConstraint("incident_id", "attempt_number", name="uq_recovery_attempt"),
        CheckConstraint("result IN ('STARTED','SUCCEEDED','FAILED','SKIPPED')", name="ck_recovery_attempt_result"),
        CheckConstraint("verification IN ('PENDING','PASSED','FAILED','NOT_APPLICABLE')",
                        name="ck_recovery_attempt_verification"),
    )


class AdminAlert(Base):
    __tablename__ = "admin_alerts"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # ALR-...
    incident_id: Mapped[str] = mapped_column(ForeignKey("recovery_incidents.id"), index=True)
    escalation_number: Mapped[int] = mapped_column(Integer, default=1)
    recipient: Mapped[str] = mapped_column(String(320))
    channel: Mapped[str] = mapped_column(String(16), default="EMAIL")
    status: Mapped[str] = mapped_column(String(16), default="PENDING")
    outbox_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    message_id: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    acknowledged_by: Mapped[str | None] = mapped_column(String(320), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    __table_args__ = (
        UniqueConstraint("incident_id", "escalation_number", "recipient", name="uq_admin_alert"),
        CheckConstraint("status IN ('PENDING','SENT','FAILED','FALLBACK_LOGGED','CANCELLED')", name="ck_admin_alert_status"),
    )


class CandidatePolicyAgreement(Base):
    """Versioned, candidate-specific VTAB Square Policy Agreement PDF + immutable approved terms snapshot."""
    __tablename__ = "candidate_policy_agreements"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # POL-...
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    policy_version: Mapped[int] = mapped_column(Integer, default=1)
    master_template_version: Mapped[str] = mapped_column(String(64), default="vtab-policy-master-v1")
    employment_type: Mapped[str] = mapped_column(String(32), default="Internship")
    status: Mapped[str] = mapped_column(String(24), default="APPROVED")  # APPROVED | SUPERSEDED
    terms_json: Mapped[dict] = mapped_column(JSON, default=dict)
    storage_key: Mapped[str] = mapped_column(String(512), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    approved_by: Mapped[str] = mapped_column(String(320), default="")
    approved_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        UniqueConstraint("application_id", "policy_version", name="uq_policy_agreement_app_version"),
        CheckConstraint("status IN ('APPROVED','SUPERSEDED')", name="ck_policy_agreement_status"),
        CheckConstraint("employment_type IN ('Internship','FTE')", name="ck_policy_agreement_emp_type"),
    )


class CandidateOfferLetter(Base):
    """Automated, versioned, candidate-specific VTAB Square Offer Letter PDF and candidate decision tracking."""
    __tablename__ = "candidate_offer_letters"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # OFR-...
    application_id: Mapped[str] = mapped_column(ForeignKey("applications.id"), index=True)
    offer_version: Mapped[int] = mapped_column(Integer, default=1)
    status: Mapped[str] = mapped_column(String(24), default="SENT")  # SENT | ACCEPTED | REJECTED | EXPIRED | SUPERSEDED
    details_json: Mapped[dict] = mapped_column(JSON, default=dict)
    storage_key: Mapped[str] = mapped_column(String(512), default="")
    filename: Mapped[str] = mapped_column(String(255), default="")
    sha256: Mapped[str] = mapped_column(String(64), default="")
    outbox_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    approved_by: Mapped[str] = mapped_column(String(320), default="")
    issued_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decision_note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    __table_args__ = (
        UniqueConstraint("application_id", "offer_version", name="uq_offer_letter_app_version"),
        CheckConstraint(
            "status IN ('SENT','ACCEPTED','REJECTED','EXPIRED','SUPERSEDED')",
            name="ck_offer_letter_status",
        ),
    )
