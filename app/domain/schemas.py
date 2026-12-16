"""Pydantic schemas: structured contracts between agents, providers and the LLM."""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class EmailIntent(str, Enum):
    NEW_APPLICATION = "NEW_APPLICATION"
    CANDIDATE_REPLY = "CANDIDATE_REPLY"
    RESUME_OR_DOCUMENT_SUBMISSION = "RESUME_OR_DOCUMENT_SUBMISSION"
    APPLICATION_STATUS_QUERY = "APPLICATION_STATUS_QUERY"
    JOB_ROLE_QUERY = "JOB_ROLE_QUERY"
    WITHDRAWAL_REQUEST = "WITHDRAWAL_REQUEST"
    INTERVIEW_SCHEDULING_REPLY = "INTERVIEW_SCHEDULING_REPLY"
    ADMIN_RECRUITMENT_INSTRUCTION = "ADMIN_RECRUITMENT_INSTRUCTION"
    UNRELATED_EMAIL = "UNRELATED_EMAIL"
    SPAM_OR_SUSPICIOUS = "SPAM_OR_SUSPICIOUS"


# ---------------------------------------------------------------- mail provider DTOs
class RawAttachment(BaseModel):
    filename: str
    declared_mime: str = "application/octet-stream"
    data: bytes


class InboundEmail(BaseModel):
    provider_message_id: str
    thread_id: str | None = None
    rfc822_message_id: str = ""
    in_reply_to: str = ""
    references: str = ""
    from_addr: str
    from_name: str = ""
    to_addrs: list[str] = Field(default_factory=list)
    cc_addrs: list[str] = Field(default_factory=list)
    subject: str = ""
    body_text: str = ""
    received_at: datetime
    auth_results: str = ""
    auto_submitted: str = ""
    precedence: str = ""
    list_id: str = ""
    labels: list[str] = Field(default_factory=list)
    attachments: list[RawAttachment] = Field(default_factory=list)


class OutgoingEmail(BaseModel):
    to_addr: str
    subject: str
    body_text: str
    body_html: str = ""
    rfc822_message_id: str
    thread_id: str | None = None
    in_reply_to: str = ""
    references: str = ""
    outbox_id: str = ""
    attachments: list[RawAttachment] = Field(default_factory=list)


class SendResult(BaseModel):
    provider_message_id: str
    thread_id: str | None = None
    rfc822_message_id: str | None = None


# ---------------------------------------------------------------- intent
class IntentClassification(BaseModel):
    intent: EmailIntent
    confidence: float = Field(ge=0.0, le=1.0)
    rationale: str = ""


# ---------------------------------------------------------------- candidate profile
class EmploymentItem(BaseModel):
    title: str | None = None
    company: str | None = None
    start: str | None = None
    end: str | None = None
    summary: str | None = None


class ProjectItem(BaseModel):
    name: str | None = None
    description: str | None = None
    technologies: list[str] = Field(default_factory=list)


class EducationItem(BaseModel):
    degree: str | None = None
    institution: str | None = None
    year: str | None = None


class LLMProfile(BaseModel):
    """What Gemini is asked to return. Every value is verified against resume text afterwards."""
    candidate_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    total_experience_years: float | None = None
    current_role: str | None = None
    employment_history: list[EmploymentItem] = Field(default_factory=list)
    technical_skills: list[str] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)
    education: list[EducationItem] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    notice_period: str | None = None


class CandidateProfile(BaseModel):
    candidate_name: str | None = None
    email: str | None = None
    phone: str | None = None
    location: str | None = None
    total_experience_years: float | None = None
    experience_evidence: list[str] = Field(default_factory=list)
    current_role: str | None = None
    employment_history: list[EmploymentItem] = Field(default_factory=list)
    technical_skills: list[str] = Field(default_factory=list)
    projects: list[ProjectItem] = Field(default_factory=list)
    education: list[EducationItem] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    notice_period: str | None = None
    all_emails_in_resume: list[str] = Field(default_factory=list)
    source_document_ids: list[str] = Field(default_factory=list)
    missing_information: list[str] = Field(default_factory=list)
    extraction_warnings: list[str] = Field(default_factory=list)
    security_flags: list[str] = Field(default_factory=list)
    extraction_method: str = "deterministic"


# ---------------------------------------------------------------- screening
Assessment = Literal["FOUND", "PARTIAL", "NOT_FOUND", "UNKNOWN"]


class CriterionResult(BaseModel):
    criterion_key: str
    criterion: str
    category: str
    required: bool
    weight: int
    evidence: list[str] = Field(default_factory=list)
    assessment: Assessment
    score: float | None = None
    explanation: str


class ScreeningReport(BaseModel):
    application_id: str
    job_id: str
    job_title: str
    rubric_version: str
    policy_version: str
    criteria: list[CriterionResult]
    weighted_score: float | None = None
    known_weight_coverage: float = 0.0
    strengths: list[str] = Field(default_factory=list)
    gaps: list[str] = Field(default_factory=list)
    unknowns: list[str] = Field(default_factory=list)
    clarification_required: list[str] = Field(default_factory=list)
    security_flags: list[str] = Field(default_factory=list)
    extraction_warnings: list[str] = Field(default_factory=list)
    text_quality: str = "GOOD"
    suggested_outcome: Literal["LEANS_SHORTLIST", "LEANS_NOT_PROCEED", "INSUFFICIENT_EVIDENCE"]
    recommendation: Literal["REVIEW_REQUIRED"] = "REVIEW_REQUIRED"
    role_screening: dict | None = None


# ---------------------------------------------------------------- jobs config
class JobCriterionConfig(BaseModel):
    key: str
    name: str
    category: Literal["SKILL", "EXPERIENCE", "EDUCATION", "CERTIFICATION"]
    required: bool = False
    weight: int = Field(ge=0, le=100)
    aliases: list[str] = Field(default_factory=list)
    min_years: float | None = None
    rubric: str = ""


class JobConfig(BaseModel):
    job_id: str
    title: str
    aliases: list[str] = Field(default_factory=list)
    department: str = ""
    location: str = ""
    employment_type: str = ""
    status: Literal["ACTIVE", "PAUSED", "CLOSED"] = "ACTIVE"
    public_description: str = ""
    required_documents: list[str] = Field(default_factory=lambda: ["RESUME"])
    authorized_reviewers: list[str]
    rubric_version: str = "v1"
    policy_version: str = "policy-v1"
    template_version: str = "templates-v1"
    shortlist_threshold: float = 70.0
    criteria: list[JobCriterionConfig]

    @field_validator("authorized_reviewers")
    @classmethod
    def _lower(cls, v: list[str]) -> list[str]:
        return [x.strip().lower() for x in v if x.strip()]


class Decision(str, Enum):
    SHORTLIST = "SHORTLIST"
    REJECT = "REJECT"
    REQUEST_MORE_INFORMATION = "REQUEST_MORE_INFORMATION"
    HUMAN_REVIEW = "HUMAN_REVIEW"
