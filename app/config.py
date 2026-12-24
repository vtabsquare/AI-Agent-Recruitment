"""Configuration loaded from environment variables (.env).

All secrets come from the environment only. `Settings.validate_for_mode()` performs the
explicit configuration validation required before the agent is allowed to start.
"""
from __future__ import annotations

import os
from enum import Enum
from pathlib import Path

from pydantic import BaseModel, Field

PROJECT_ROOT = Path(__file__).resolve().parent.parent


class Mode(str, Enum):
    SIMULATION = "simulation"
    TEST = "test"
    PRODUCTION = "production"


def _csv(value: str | None) -> list[str]:
    if not value:
        return []
    return [v.strip().lower() for v in value.split(",") if v.strip()]


def _bool(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _floats(value: str | None, default: list[float]) -> list[float]:
    if not value or not value.strip():
        return default
    return sorted(float(v) for v in value.split(",") if v.strip())


def _pct(value: str | None, default: float, name: str) -> float:
    """Percentage setting (0-100). A missing/invalid/out-of-range value logs a warning and falls back to default."""
    if value is None or not value.strip():
        return default
    try:
        v = float(value.strip().rstrip("%"))
    except ValueError:
        v = -1.0
    if not 0.0 <= v <= 100.0:
        import logging
        logging.getLogger("config").warning("%s=%r is not a percentage between 0 and 100 - using %s", name, value, default)
        return default
    return v


def _weight(value: str | None, default: float, name: str) -> float:
    if value is None or not value.strip():
        return default
    try:
        v = float(value.strip())
    except ValueError:
        v = -1.0
    if v < 0:
        import logging
        logging.getLogger("config").warning("%s=%r must be a non-negative number - using %s", name, value, default)
        return default
    return v


def _path(value: str | None, default: str) -> Path:
    p = Path(value or default)
    return p if p.is_absolute() else PROJECT_ROOT / p


class Settings(BaseModel):
    mode: Mode = Mode.SIMULATION
    company_name: str = "VTAB Square"

    # --- Mailbox the agent monitors (the "input" email) ---
    recruitment_mailbox: str = "careers@example.com"
    gmail_credentials_file: Path = PROJECT_ROOT / "secrets/credentials.json"
    gmail_token_file: Path = PROJECT_ROOT / "secrets/token.json"
    gmail_poll_interval_seconds: int = 45
    gmail_reconcile_interval_seconds: int = 900
    gmail_initial_lookback: str = "newer_than:1d"
    gmail_query_filter: str = ""
    gmail_required_label: str = "RESUME_TO_PROCESS"

    # --- People ---
    approver_allowlist: list[str] = Field(default_factory=list)
    forwarder_allowlist: list[str] = Field(default_factory=list)
    operator_alert_email: str = ""
    test_recipient_allowlist: list[str] = Field(default_factory=list)
    require_sender_auth: bool = True

    # --- OfficeAgent360 intern sync (accepted internship offers become interns there) ---
    officehub_sync_url: str = ""      # e.g. https://officeagent360.vtabsquare.com (blank = sync off)
    officehub_sync_secret: str = ""   # same value as ONBOARDING_SYNC_SECRET on the OfficeAgent360 server

    # --- Approvals ---
    approval_secret: str = ""
    approval_expiry_hours: int = 168
    approval_max_reissues: int = 1

    # --- Persistence ---
    database_url: str = "sqlite:///var/vtab_agent.db"
    storage_backend: str = "local"
    local_storage_dir: Path = PROJECT_ROOT / "var/storage"
    supabase_url: str = ""
    supabase_service_role_key: str = ""
    supabase_bucket: str = "resumes-private"

    # --- Gemini ---
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.5-flash-lite"
    llm_enabled: bool = True
    simulation_use_real_gemini: bool = False
    intent_confidence_threshold: float = 0.75

    # --- Documents ---
    ocr_provider: str = "none"  # none | tesseract | gemini
    tesseract_cmd: str = ""
    malware_scanner: str = "none"  # none | clamav
    clamscan_path: str = "clamscan"
    require_malware_scan: bool = False
    max_attachment_mb: float = 10.0
    max_pdf_pages: int = 15
    max_attachments_per_email: int = 5
    min_text_chars: int = 200

    # --- Behaviour ---
    send_acknowledgement: bool = True
    outbound_email_enabled: bool = True
    email_thread_unify_subject: bool = True
    outbox_max_attempts: int = 6
    task_max_attempts: int = 5
    auto_reply_limit_per_day: int = 3
    retention_days: int = 180
    jobs_config_file: Path = PROJECT_ROOT / "config/jobs.json"
    sync_jobs_on_start: bool = True
    templates_dir: Path = PROJECT_ROOT / "config/templates"
    # Company policy documents attached to the Document Verification email (spec 3). Every PDF/DOC/DOCX in
    # POLICY_DOCUMENTS_DIR is attached, or list explicit files in POLICY_DOCUMENTS (comma separated).
    policy_documents_dir: Path = PROJECT_ROOT / "config/policies"
    policy_documents: list[str] = Field(default_factory=list)
    # Require the candidate's "YES, I AM INTERESTED" reply before final onboarding can be approved.
    require_policy_acceptance: bool = True

    # --- Simulation folders ---
    sim_inbox_dir: Path = PROJECT_ROOT / "var/sim/inbox"
    sim_outbox_dir: Path = PROJECT_ROOT / "var/sim/outbox"

    # --- Logging ---
    log_level: str = "INFO"
    log_format: str = "pretty"
    log_mask_pii: bool = True
    log_file: Path | None = PROJECT_ROOT / "var/logs/agent.log"

    # --- Loop ---
    loop_sleep_seconds: float = 2.0
    worker_id: str = "worker-1"
    app_base_url: str = "http://127.0.0.1:8000"

    # --- Outbound email provider (Phase 2) ---
    email_provider: str = "auto"  # auto | brevo | gmail
    brevo_api_key: str = ""
    brevo_sender_email: str = ""
    brevo_sender_name: str = ""
    brevo_api_url: str = "https://api.brevo.com/v3/smtp/email"

    # --- Scheduling (Phase 2) ---
    scheduling_enabled: bool = True
    scheduling_admin_allowlist: list[str] = Field(default_factory=list)
    hiring_manager_email: str = ""
    scheduling_timezone: str = "Asia/Kolkata"
    interview_duration_minutes: int = 120  # 2-hour interview (Phase 7)
    interview_buffer_minutes: int = 15
    interview_type: str = "VIDEO"
    scheduling_window_days: int = 10
    min_notice_hours: int = 12
    max_slot_days_ahead: int = 60
    working_hours: str = "09:00-19:00"
    working_days: list[str] = Field(default_factory=lambda: ["mon", "tue", "wed", "thu", "fri"])
    holidays: list[str] = Field(default_factory=list)
    enforce_working_hours: bool = True
    offer_expiry_hours: int = 72
    admin_reminder_hours: list[float] = Field(default_factory=lambda: [24.0, 48.0])
    candidate_reminder_hours: list[float] = Field(default_factory=lambda: [24.0, 48.0, 72.0])
    interview_reminder_hours_before: list[float] = Field(default_factory=lambda: [24.0, 1.0])
    max_reschedule_attempts: int = 3
    cancel_events_on_withdrawal: bool = True
    candidate_no_response_policy: str = "escalate"  # escalate | close
    # --- Automated daily interview slots (Interview Workflow Improvements - Phase 1) ---
    # "KEY|Label|HH:MM|HH:MM" in the round's timezone. Every selectable working day offers these fixed slots.
    default_interview_slots: list[str] = Field(default_factory=lambda: [
        "MORNING|Morning|11:00|13:00", "AFTERNOON|Afternoon|15:30|17:00"])
    default_slot_min_notice_minutes: int = 30     # a default slot must start at least this far in the future
    default_slot_search_days: int = 30            # horizon used to surface the next available date(s)
    slot_booking_scope: str = "global"            # global (one interview per slot) | interviewer (per coordinator)
    # Default-slot Yes/No flow with DB slot reservations (interview_slot_reservations).
    scheduling_recruiter_confirmation: bool = True
    # Review Update Part 1 / Section 1: candidate "Yes" locks the slot as CONFIRMED and books the interview
    # immediately (no recruiter click). False = optional manual mode: "Yes" only HOLDS the slot and the recruiter
    # clicks Confirm Interview / Decline (Section 6A).
    scheduling_auto_confirm: bool = True
    # --- Resume-based AI interview questions (Interview Workflow Improvements - Phase 3) ---
    interview_question_source: str = "ai_resume"  # ai_resume | common_bank
    ai_question_count: int = 18                   # 15-20, split over Verbal / Technical / Scenario / Coding
    # --- Phase 5: the interview clock starts only when BOTH the recruiter and the candidate are in the room ---
    live_timer_requires_both_participants: bool = True

    # --- Calendar (Phase 2) ---
    calendar_provider: str = "auto"  # auto | google | simulation
    calendar_id: str = "primary"
    calendar_token_file: Path = PROJECT_ROOT / "secrets/calendar_token.json"
    sim_calendar_file: Path = PROJECT_ROOT / "var/sim/calendar.json"

    # --- Phase 3: AI Interview, Jitsi, Coding Sandbox ---
    interview_enabled: bool = True
    interview_kill_switch: bool = False
    jitsi_domain: str = "meet.jit.si"
    jitsi_app_id: str = ""
    jitsi_jwt_secret: str = ""
    # Phase 4: "public" (meet.jit.si, dev only) | "jaas" (8x8.vc, RS256 JWT) | "self_hosted" (own domain, HS256 JWT)
    # | "auto" (jaas when a JaaS private key is configured, self_hosted for a non-public domain, else public)
    jitsi_provider: str = "auto"
    jitsi_private_key_file: str = ""   # JaaS RSA private key (PEM)
    jitsi_kid: str = ""                # JaaS API key id, e.g. vpaas-magic-cookie-xxxx/abc123
    interview_link_expiry_hours: int = 24
    interview_recording_enabled: bool = False
    proctor_required: bool = False
    proctor_grace_minutes: int = 5
    sandbox_mode: str = "subprocess_isolated"  # subprocess_isolated | docker
    sandbox_timeout_seconds: int = 5
    sandbox_memory_mb: int = 128
    sandbox_max_output_bytes: int = 16384
    sandbox_max_concurrency: int = 4

    # --- Live Jitsi Interview (custom VTAB meet tool) ---
    # "jitsi"      -> scheduling provisions a customised Jitsi room with separate Candidate / Recruiter links
    # "google_meet" -> legacy Phase 2 behaviour (Google Meet link from the calendar event)
    meeting_provider: str = "google_meet"
    live_tab_switch_warning_limit: int = 3          # violations >= limit are flagged as TAB_SWITCH_VIOLATION
    live_auto_terminate_on_violations: bool = False  # end the interview automatically once the limit is reached
    live_voice_recording_enabled: bool = True
    live_max_audio_mb: int = 15
    live_strong_hire_pct: float = 85.0
    live_proceed_pct: float = 70.0
    live_hold_pct: float = 50.0

    # --- Phase 4: Evaluation Agent ---
    evaluation_enabled: bool = True
    evaluation_admin_allowlist: list[str] = Field(default_factory=list)  # defaults to APPROVER_ALLOWLIST
    evaluation_rubrics_file: Path = PROJECT_ROOT / "config/evaluation_rubrics.json"
    evaluation_max_llm_attempts: int = 2
    evaluation_task_max_attempts: int = 6
    evaluation_decision_expiry_hours: int = 168
    evaluation_admin_reminder_hours: float = 48.0
    gemini_evaluation_model: str = ""  # defaults to GEMINI_MODEL
    # --- Review Update Part 2: AI Auto-Pilot evaluation & consolidated evaluation e-mail ---
    ai_autopilot_enabled: bool = True
    ai_manual_review_threshold_pct: float = 60.0     # 60-70% -> Manual Review; < 60% -> Not Selected
    ai_auto_select_threshold_pct: float = 70.0       # > 70% -> AI Auto-Selected (no manual review required)
    # Category weights (relative; normalised over the categories that have evidence). Education is never scored.
    ai_weight_technical: float = 40.0                 # Very High priority
    ai_weight_experience: float = 25.0                # High: previous work & project experience
    ai_weight_problem_solving: float = 25.0           # High
    ai_weight_communication: float = 10.0             # Low
    ai_communication_max_impact_pct: float = 5.0      # communication can move the overall score by at most this much
    ai_core_technical_min_pct: float = 50.0           # below this technical score a candidate is never "Recommended"
    consolidated_evaluation_email: bool = True        # ONE evaluation e-mail per interview instead of three
    consolidated_eval_fallback_minutes: int = 30      # send from live data if Phase 4 has not delivered by then
    # --- Phase 4: Follow-up Agent (onboarding) ---
    onboarding_enabled: bool = True
    onboarding_reminder_hours: float = 48.0           # the ONE reminder is sent after this many hours of silence
    onboarding_final_wait_hours: float = 48.0         # after the reminder: wait this long, then notify admin & stop
    onboarding_required_fields: list[str] = Field(default_factory=lambda: [
        "role_title", "start_date", "work_location", "reporting_contact", "required_documents",
        "onboarding_instructions", "document_submission_method", "contact_email"])
    # --- Phase 4: Recovery Agent ---
    recovery_enabled: bool = True
    recovery_alert_emails: list[str] = Field(default_factory=list)  # defaults to OPERATOR_ALERT_EMAIL
    recovery_max_attempts: int = 3
    recovery_verify_delay_seconds: int = 120
    recovery_alert_min_severity: str = "SEV-3"       # SEV-4 incidents are only logged unless repeated
    recovery_sev4_repeat_threshold: int = 5
    recovery_heartbeat_stale_seconds: int = 300
    recovery_dead_task_threshold: int = 3            # dead-lettered tasks per hour -> SEV-2
    recovery_outbox_backlog_threshold: int = 50      # PENDING outbox rows older than 30 minutes
    recovery_restart_loop_threshold: int = 5         # process starts within 10 minutes
    recovery_5xx_threshold: int = 10                 # unhandled web errors within 10 minutes
    recovery_security_threshold: int = 5             # invalid tokens / 403s within 10 minutes
    recovery_min_free_disk_mb: int = 500
    recovery_alert_cooldown_minutes: int = 60

    @property
    def evaluation_admins(self) -> list[str]:
        return self.evaluation_admin_allowlist or self.approver_allowlist

    @property
    def recovery_recipients(self) -> list[str]:
        if self.recovery_alert_emails:
            return self.recovery_alert_emails
        return [self.operator_alert_email] if self.operator_alert_email else []

    @property
    def mailbox(self) -> str:
        return self.recruitment_mailbox.strip().lower()

    @property
    def scheduling_admins(self) -> list[str]:
        """Who may provide/approve interview availability (defaults to APPROVER_ALLOWLIST)."""
        return self.scheduling_admin_allowlist or self.approver_allowlist

    @property
    def outbound_provider(self) -> str:
        if self.mode == Mode.SIMULATION:
            return "simulation"
        if self.email_provider == "auto":
            return "brevo" if self.brevo_api_key else "gmail"
        return self.email_provider

    @property
    def calendar_backend(self) -> str:
        if self.mode == Mode.SIMULATION or self.calendar_provider == "simulation":
            return "simulation"
        return "google"

    @property
    def llm_active(self) -> bool:
        if not self.llm_enabled or not self.gemini_api_key:
            return False
        if self.mode == Mode.SIMULATION and not self.simulation_use_real_gemini:
            return False
        return True

    @classmethod
    def from_env(cls, mode_override: str | None = None) -> "Settings":
        e = os.environ.get
        mode = Mode((mode_override or e("APP_MODE") or "simulation").strip().lower())
        db_url = e("DATABASE_URL") or "sqlite:///var/vtab_agent.db"
        if db_url.startswith("sqlite:///") and not db_url.startswith("sqlite:////") and ":memory:" not in db_url:
            rel = db_url[len("sqlite:///"):]
            if not Path(rel).is_absolute():
                db_url = "sqlite:///" + str((PROJECT_ROOT / rel)).replace("\\", "/")
        log_file = e("LOG_FILE", "var/logs/agent.log")
        return cls(
            mode=mode,
            company_name=e("COMPANY_NAME") or "VTAB Square",
            recruitment_mailbox=e("RECRUITMENT_MAILBOX") or "careers@example.com",
            gmail_credentials_file=_path(e("GMAIL_CREDENTIALS_FILE"), "secrets/credentials.json"),
            gmail_token_file=_path(e("GMAIL_TOKEN_FILE"), "secrets/token.json"),
            gmail_poll_interval_seconds=int(e("GMAIL_POLL_INTERVAL_SECONDS") or 45),
            gmail_reconcile_interval_seconds=int(e("GMAIL_RECONCILE_INTERVAL_SECONDS") or 900),
            gmail_initial_lookback=e("GMAIL_INITIAL_LOOKBACK") or "newer_than:1d",
            gmail_query_filter=e("GMAIL_QUERY_FILTER") or "",
            gmail_required_label=(e("GMAIL_REQUIRED_LABEL") or "RESUME_TO_PROCESS").strip(),
            approver_allowlist=_csv(e("APPROVER_ALLOWLIST")),
            forwarder_allowlist=_csv(e("FORWARDER_ALLOWLIST")),
            operator_alert_email=(e("OPERATOR_ALERT_EMAIL") or "").strip().lower(),
            test_recipient_allowlist=_csv(e("TEST_RECIPIENT_ALLOWLIST")),
            require_sender_auth=_bool(e("REQUIRE_SENDER_AUTH"), mode != Mode.SIMULATION),
            officehub_sync_url=(e("OFFICEHUB_SYNC_URL") or "").strip().rstrip("/"),
            officehub_sync_secret=(e("OFFICEHUB_SYNC_SECRET") or "").strip(),
            approval_secret=e("APPROVAL_SECRET") or "",
            approval_expiry_hours=int(e("APPROVAL_EXPIRY_HOURS") or 168),
            approval_max_reissues=int(e("APPROVAL_MAX_REISSUES") or 1),
            database_url=db_url,
            storage_backend=(e("STORAGE_BACKEND") or "local").lower(),
            local_storage_dir=_path(e("LOCAL_STORAGE_DIR"), "var/storage"),
            supabase_url=e("SUPABASE_URL") or "",
            supabase_service_role_key=e("SUPABASE_SERVICE_ROLE_KEY") or "",
            supabase_bucket=e("SUPABASE_BUCKET") or "resumes-private",
            gemini_api_key=e("GEMINI_API_KEY") or "",
            gemini_model=e("GEMINI_MODEL") or "gemini-3.5-flash-lite",
            llm_enabled=_bool(e("LLM_ENABLED"), True),
            simulation_use_real_gemini=_bool(e("SIMULATION_USE_REAL_GEMINI"), False),
            intent_confidence_threshold=float(e("INTENT_CONFIDENCE_THRESHOLD") or 0.75),
            ocr_provider=(e("OCR_PROVIDER") or "none").lower(),
            tesseract_cmd=e("TESSERACT_CMD") or "",
            malware_scanner=(e("MALWARE_SCANNER") or "none").lower(),
            clamscan_path=e("CLAMSCAN_PATH") or "clamscan",
            require_malware_scan=_bool(e("REQUIRE_MALWARE_SCAN"), False),
            max_attachment_mb=float(e("MAX_ATTACHMENT_MB") or 10),
            max_pdf_pages=int(e("MAX_PDF_PAGES") or 15),
            max_attachments_per_email=int(e("MAX_ATTACHMENTS_PER_EMAIL") or 5),
            min_text_chars=int(e("MIN_TEXT_CHARS") or 200),
            send_acknowledgement=_bool(e("SEND_ACKNOWLEDGEMENT"), True),
            outbound_email_enabled=_bool(e("OUTBOUND_EMAIL_ENABLED"), True),
            email_thread_unify_subject=_bool(e("EMAIL_THREAD_UNIFY_SUBJECT"), True),
            outbox_max_attempts=int(e("OUTBOX_MAX_ATTEMPTS") or 6),
            task_max_attempts=int(e("TASK_MAX_ATTEMPTS") or 5),
            auto_reply_limit_per_day=int(e("AUTO_REPLY_LIMIT_PER_DAY") or 3),
            retention_days=int(e("RETENTION_DAYS") or 180),
            jobs_config_file=_path(e("JOBS_CONFIG_FILE"), "config/jobs.json"),
            sync_jobs_on_start=_bool(e("SYNC_JOBS_ON_START"), True),
            templates_dir=_path(e("TEMPLATES_DIR"), "config/templates"),
            policy_documents_dir=_path(e("POLICY_DOCUMENTS_DIR"), "config/policies"),
            policy_documents=[f.strip() for f in (e("POLICY_DOCUMENTS") or "").split(",") if f.strip()],
            require_policy_acceptance=_bool(e("REQUIRE_POLICY_ACCEPTANCE"), True),
            sim_inbox_dir=_path(e("SIM_INBOX_DIR"), "var/sim/inbox"),
            sim_outbox_dir=_path(e("SIM_OUTBOX_DIR"), "var/sim/outbox"),
            log_level=(e("LOG_LEVEL") or "INFO").upper(),
            log_format=(e("LOG_FORMAT") or "pretty").lower(),
            log_mask_pii=_bool(e("LOG_MASK_PII"), True),
            log_file=_path(log_file, log_file) if log_file else None,
            loop_sleep_seconds=float(e("LOOP_SLEEP_SECONDS") or 2.0),
            worker_id=e("WORKER_ID") or "worker-1",
            app_base_url=(e("APP_BASE_URL") or "http://127.0.0.1:8000").rstrip("/"),
            email_provider=(e("EMAIL_PROVIDER") or "auto").strip().lower(),
            brevo_api_key=e("BREVO_API_KEY") or "",
            brevo_sender_email=(e("BREVO_SENDER_EMAIL") or "").strip().lower(),
            brevo_sender_name=e("BREVO_SENDER_NAME") or "",
            brevo_api_url=e("BREVO_API_URL") or "https://api.brevo.com/v3/smtp/email",
            scheduling_enabled=_bool(e("SCHEDULING_ENABLED"), True),
            scheduling_admin_allowlist=_csv(e("SCHEDULING_ADMIN_ALLOWLIST")),
            hiring_manager_email=(e("HIRING_MANAGER_EMAIL") or "").strip().lower(),
            scheduling_timezone=(e("SCHEDULING_TIMEZONE") or "Asia/Kolkata").strip(),
            interview_duration_minutes=int(e("INTERVIEW_DURATION_MINUTES") or 120),
            interview_buffer_minutes=int(e("INTERVIEW_BUFFER_MINUTES") or 15),
            interview_type=(e("INTERVIEW_TYPE") or "VIDEO").strip().upper(),
            scheduling_window_days=int(e("SCHEDULING_WINDOW_DAYS") or 10),
            min_notice_hours=int(e("MIN_NOTICE_HOURS") or 12),
            max_slot_days_ahead=int(e("MAX_SLOT_DAYS_AHEAD") or 60),
            working_hours=(e("WORKING_HOURS") or "09:00-19:00").strip(),
            working_days=_csv(e("WORKING_DAYS")) or ["mon", "tue", "wed", "thu", "fri"],
            holidays=_csv(e("HOLIDAYS")),
            enforce_working_hours=_bool(e("ENFORCE_WORKING_HOURS"), True),
            offer_expiry_hours=int(e("OFFER_EXPIRY_HOURS") or 72),
            admin_reminder_hours=_floats(e("ADMIN_REMINDER_HOURS"), [24.0, 48.0]),
            candidate_reminder_hours=_floats(e("CANDIDATE_REMINDER_HOURS"), [24.0, 48.0, 72.0]),
            interview_reminder_hours_before=_floats(e("INTERVIEW_REMINDER_HOURS_BEFORE"), [24.0, 1.0]),
            max_reschedule_attempts=int(e("MAX_RESCHEDULE_ATTEMPTS") or 3),
            cancel_events_on_withdrawal=_bool(e("CANCEL_EVENTS_ON_WITHDRAWAL"), True),
            candidate_no_response_policy=(e("CANDIDATE_NO_RESPONSE_POLICY") or "escalate").strip().lower(),
            default_interview_slots=[x for x in (e("DEFAULT_INTERVIEW_SLOTS") or "").split(",") if x.strip()]
            or ["MORNING|Morning|11:00|13:00", "AFTERNOON|Afternoon|15:30|17:00"],
            default_slot_min_notice_minutes=int(e("DEFAULT_SLOT_MIN_NOTICE_MINUTES") or 30),
            default_slot_search_days=int(e("DEFAULT_SLOT_SEARCH_DAYS") or 30),
            slot_booking_scope=(e("SLOT_BOOKING_SCOPE") or "global").strip().lower(),
            scheduling_recruiter_confirmation=_bool(e("SCHEDULING_RECRUITER_CONFIRMATION"), True),
            scheduling_auto_confirm=_bool(e("SCHEDULING_AUTO_CONFIRM"), True),
            interview_question_source=(e("INTERVIEW_QUESTION_SOURCE") or "ai_resume").strip().lower(),
            ai_question_count=max(15, min(20, int(e("AI_QUESTION_COUNT") or 18))),
            live_timer_requires_both_participants=_bool(e("LIVE_TIMER_REQUIRES_BOTH_PARTICIPANTS"), True),
            calendar_provider=(e("CALENDAR_PROVIDER") or "auto").strip().lower(),
            calendar_id=e("GOOGLE_CALENDAR_ID") or "primary",
            calendar_token_file=_path(e("CALENDAR_TOKEN_FILE"), "secrets/calendar_token.json"),
            sim_calendar_file=_path(e("SIM_CALENDAR_FILE"), "var/sim/calendar.json"),
            interview_enabled=_bool(e("INTERVIEW_ENABLED"), True),
            interview_kill_switch=_bool(e("INTERVIEW_KILL_SWITCH"), False),
            jitsi_domain=(e("JITSI_DOMAIN") or "meet.jit.si").strip(),
            jitsi_app_id=(e("JITSI_APP_ID") or "").strip(),
            jitsi_jwt_secret=(e("JITSI_JWT_SECRET") or "").strip(),
            jitsi_provider=(e("JITSI_PROVIDER") or "auto").strip().lower(),
            jitsi_private_key_file=(e("JITSI_PRIVATE_KEY_FILE") or "").strip(),
            jitsi_kid=(e("JITSI_KID") or "").strip(),
            interview_link_expiry_hours=int(e("INTERVIEW_LINK_EXPIRY_HOURS") or 24),
            interview_recording_enabled=_bool(e("INTERVIEW_RECORDING_ENABLED"), False),
            proctor_required=_bool(e("PROCTOR_REQUIRED"), False),
            proctor_grace_minutes=int(e("PROCTOR_GRACE_MINUTES") or 5),
            sandbox_mode=(e("SANDBOX_MODE") or "subprocess_isolated").strip().lower(),
            sandbox_timeout_seconds=int(e("SANDBOX_TIMEOUT_SECONDS") or 5),
            sandbox_memory_mb=int(e("SANDBOX_MEMORY_MB") or 128),
            sandbox_max_output_bytes=int(e("SANDBOX_MAX_OUTPUT_BYTES") or 16384),
            sandbox_max_concurrency=int(e("SANDBOX_MAX_CONCURRENCY") or 4),
            meeting_provider=(e("MEETING_PROVIDER") or "jitsi").strip().lower(),
            live_tab_switch_warning_limit=int(e("LIVE_TAB_SWITCH_WARNING_LIMIT") or 3),
            live_auto_terminate_on_violations=_bool(e("LIVE_AUTO_TERMINATE_ON_VIOLATIONS"), False),
            live_voice_recording_enabled=_bool(e("LIVE_VOICE_RECORDING_ENABLED"), True),
            live_max_audio_mb=int(e("LIVE_MAX_AUDIO_MB") or 15),
            live_strong_hire_pct=float(e("LIVE_STRONG_HIRE_PCT") or 85),
            live_proceed_pct=float(e("LIVE_PROCEED_PCT") or 70),
            live_hold_pct=float(e("LIVE_HOLD_PCT") or 50),
            evaluation_enabled=_bool(e("EVALUATION_ENABLED"), True),
            evaluation_admin_allowlist=_csv(e("EVALUATION_ADMIN_ALLOWLIST")),
            evaluation_rubrics_file=_path(e("EVALUATION_RUBRICS_FILE"), "config/evaluation_rubrics.json"),
            evaluation_max_llm_attempts=int(e("EVALUATION_MAX_LLM_ATTEMPTS") or 2),
            evaluation_task_max_attempts=int(e("EVALUATION_TASK_MAX_ATTEMPTS") or 6),
            evaluation_decision_expiry_hours=int(e("EVALUATION_DECISION_EXPIRY_HOURS") or 168),
            evaluation_admin_reminder_hours=float(e("EVALUATION_ADMIN_REMINDER_HOURS") or 48),
            gemini_evaluation_model=(e("GEMINI_EVALUATION_MODEL") or "").strip(),
            ai_autopilot_enabled=_bool(e("AI_AUTOPILOT_ENABLED"), True),
            ai_manual_review_threshold_pct=_pct(e("AI_MANUAL_REVIEW_THRESHOLD_PCT"), 60.0,
                                                "AI_MANUAL_REVIEW_THRESHOLD_PCT"),
            ai_auto_select_threshold_pct=_pct(e("AI_AUTO_SELECT_THRESHOLD_PCT"), 70.0,
                                              "AI_AUTO_SELECT_THRESHOLD_PCT"),
            ai_weight_technical=_weight(e("AI_WEIGHT_TECHNICAL"), 40.0, "AI_WEIGHT_TECHNICAL"),
            ai_weight_experience=_weight(e("AI_WEIGHT_EXPERIENCE"), 25.0, "AI_WEIGHT_EXPERIENCE"),
            ai_weight_problem_solving=_weight(e("AI_WEIGHT_PROBLEM_SOLVING"), 25.0, "AI_WEIGHT_PROBLEM_SOLVING"),
            ai_weight_communication=_weight(e("AI_WEIGHT_COMMUNICATION"), 10.0, "AI_WEIGHT_COMMUNICATION"),
            ai_communication_max_impact_pct=_pct(e("AI_COMMUNICATION_MAX_IMPACT_PCT"), 5.0,
                                                 "AI_COMMUNICATION_MAX_IMPACT_PCT"),
            ai_core_technical_min_pct=_pct(e("AI_CORE_TECHNICAL_MIN_PCT"), 50.0, "AI_CORE_TECHNICAL_MIN_PCT"),
            consolidated_evaluation_email=_bool(e("CONSOLIDATED_EVALUATION_EMAIL"), True),
            consolidated_eval_fallback_minutes=int(e("CONSOLIDATED_EVAL_FALLBACK_MINUTES") or 30),
            onboarding_enabled=_bool(e("ONBOARDING_ENABLED"), True),
            onboarding_reminder_hours=float(e("ONBOARDING_REMINDER_HOURS") or 48),
            onboarding_final_wait_hours=float(e("ONBOARDING_FINAL_WAIT_HOURS") or 48),
            onboarding_required_fields=[f.strip() for f in (e("ONBOARDING_REQUIRED_FIELDS") or "").split(",")
                                        if f.strip()] or [
                "role_title", "start_date", "work_location", "reporting_contact", "required_documents",
                "onboarding_instructions", "document_submission_method", "contact_email"],
            recovery_enabled=_bool(e("RECOVERY_ENABLED"), True),
            recovery_alert_emails=_csv(e("RECOVERY_ALERT_EMAILS")),
            recovery_max_attempts=int(e("RECOVERY_MAX_ATTEMPTS") or 3),
            recovery_verify_delay_seconds=int(e("RECOVERY_VERIFY_DELAY_SECONDS") or 120),
            recovery_alert_min_severity=(e("RECOVERY_ALERT_MIN_SEVERITY") or "SEV-3").strip().upper(),
            recovery_sev4_repeat_threshold=int(e("RECOVERY_SEV4_REPEAT_THRESHOLD") or 5),
            recovery_heartbeat_stale_seconds=int(e("RECOVERY_HEARTBEAT_STALE_SECONDS") or 300),
            recovery_dead_task_threshold=int(e("RECOVERY_DEAD_TASK_THRESHOLD") or 3),
            recovery_outbox_backlog_threshold=int(e("RECOVERY_OUTBOX_BACKLOG_THRESHOLD") or 50),
            recovery_restart_loop_threshold=int(e("RECOVERY_RESTART_LOOP_THRESHOLD") or 5),
            recovery_5xx_threshold=int(e("RECOVERY_5XX_THRESHOLD") or 10),
            recovery_security_threshold=int(e("RECOVERY_SECURITY_THRESHOLD") or 5),
            recovery_min_free_disk_mb=int(e("RECOVERY_MIN_FREE_DISK_MB") or 500),
            recovery_alert_cooldown_minutes=int(e("RECOVERY_ALERT_COOLDOWN_MINUTES") or 60),
        )

    def validate_for_mode(self) -> list[str]:
        """Return a list of blocking configuration errors for the selected mode."""
        errors: list[str] = []
        if len(self.approval_secret) < 32:
            if self.mode == Mode.SIMULATION:
                self.approval_secret = self.approval_secret or "simulation-only-secret-not-for-real-use-000000"
            else:
                errors.append("APPROVAL_SECRET must be set to a random string of at least 32 characters.")
        if not self.approver_allowlist:
            errors.append("APPROVER_ALLOWLIST must contain at least one authorized reviewer email.")
        if self.officehub_sync_url and len(self.officehub_sync_secret) < 32:
            errors.append("OFFICEHUB_SYNC_SECRET must be at least 32 characters when OFFICEHUB_SYNC_URL is set.")
        if "@" not in self.recruitment_mailbox:
            errors.append("RECRUITMENT_MAILBOX must be the Gmail address the agent monitors.")
        if self.storage_backend not in {"local", "supabase"}:
            errors.append("STORAGE_BACKEND must be 'local' or 'supabase'.")
        if self.storage_backend == "supabase" and not (self.supabase_url and self.supabase_service_role_key):
            errors.append("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are required when STORAGE_BACKEND=supabase.")
        if self.jitsi_provider not in {"auto", "public", "jaas", "self_hosted"}:
            errors.append("JITSI_PROVIDER must be auto, public, jaas or self_hosted.")
        if self.jitsi_provider == "jaas" and not (self.jitsi_app_id and self.jitsi_private_key_file and self.jitsi_kid):
            errors.append("JITSI_PROVIDER=jaas needs JITSI_APP_ID, JITSI_KID and JITSI_PRIVATE_KEY_FILE.")
        if self.meeting_provider not in {"jitsi", "google_meet"}:
            errors.append("MEETING_PROVIDER must be jitsi or google_meet.")
        if self.ocr_provider not in {"none", "tesseract", "gemini"}:
            errors.append("OCR_PROVIDER must be none, tesseract or gemini.")
        if self.mode in (Mode.TEST, Mode.PRODUCTION):
            if not self.gmail_credentials_file.exists():
                errors.append(f"Gmail OAuth client file not found: {self.gmail_credentials_file} (see README 'Gmail setup').")
        # ---- Phase 2: Brevo / scheduling / calendar
        if self.email_provider not in {"auto", "brevo", "gmail"}:
            errors.append("EMAIL_PROVIDER must be auto, brevo or gmail.")
        if self.email_provider == "brevo" and not self.brevo_api_key:
            errors.append("EMAIL_PROVIDER=brevo requires BREVO_API_KEY.")
        if self.scheduling_enabled:
            try:
                from zoneinfo import ZoneInfo
                ZoneInfo(self.scheduling_timezone)
            except Exception:
                errors.append(f"SCHEDULING_TIMEZONE '{self.scheduling_timezone}' is not a valid IANA timezone "
                              "(e.g. Asia/Kolkata). On Windows also run: pip install tzdata")
            if self.candidate_no_response_policy not in {"escalate", "close"}:
                errors.append("CANDIDATE_NO_RESPONSE_POLICY must be escalate or close.")
            if self.calendar_provider not in {"auto", "google", "simulation"}:
                errors.append("CALENDAR_PROVIDER must be auto, google or simulation.")
            if self.mode == Mode.PRODUCTION and self.calendar_provider == "simulation":
                errors.append("CALENDAR_PROVIDER=simulation is not allowed in production.")
            if self.mode in (Mode.TEST, Mode.PRODUCTION) and self.calendar_backend == "google" \
                    and not self.calendar_token_file.exists():
                errors.append(f"Google Calendar token not found ({self.calendar_token_file}). "
                              "Run: python run.py --auth-calendar  (or set SCHEDULING_ENABLED=false)")
        # ---- Phase 4
        if self.evaluation_enabled:
            bad = [a for a in self.evaluation_admins if a not in self.approver_allowlist]
            if bad:
                errors.append(f"EVALUATION_ADMIN_ALLOWLIST contains addresses not in APPROVER_ALLOWLIST: {bad}")
        # ---- Review Update Part 2: AI Auto-Pilot
        if not 0.0 <= float(self.ai_manual_review_threshold_pct) <= 100.0:
            errors.append("AI_MANUAL_REVIEW_THRESHOLD_PCT must be a percentage between 0 and 100.")
        if not 0.0 <= float(self.ai_auto_select_threshold_pct) <= 100.0:
            errors.append("AI_AUTO_SELECT_THRESHOLD_PCT must be a percentage between 0 and 100.")
        if float(self.ai_manual_review_threshold_pct) > float(self.ai_auto_select_threshold_pct):
            errors.append("AI_MANUAL_REVIEW_THRESHOLD_PCT must not exceed AI_AUTO_SELECT_THRESHOLD_PCT.")
        ws = (self.ai_weight_technical, self.ai_weight_experience, self.ai_weight_problem_solving,
              self.ai_weight_communication)
        if any(w < 0 for w in ws) or sum(ws) <= 0:
            errors.append("AI_WEIGHT_* values must be non-negative and at least one must be positive.")
        elif self.ai_weight_communication > min(self.ai_weight_technical, self.ai_weight_experience,
                                                self.ai_weight_problem_solving):
            errors.append("AI_WEIGHT_COMMUNICATION must not exceed the technical, experience or problem-solving "
                          "weights (communication is a low-weight category).")
        if not 0.0 <= float(self.ai_communication_max_impact_pct) <= 100.0 \
                or not 0.0 <= float(self.ai_core_technical_min_pct) <= 100.0:
            errors.append("AI_COMMUNICATION_MAX_IMPACT_PCT and AI_CORE_TECHNICAL_MIN_PCT must be between 0 and 100.")
        if self.onboarding_reminder_hours <= 0 or self.onboarding_final_wait_hours <= 0:
            errors.append("ONBOARDING_REMINDER_HOURS and ONBOARDING_FINAL_WAIT_HOURS must be positive.")
        if self.recovery_alert_min_severity not in {"SEV-1", "SEV-2", "SEV-3", "SEV-4"}:
            errors.append("RECOVERY_ALERT_MIN_SEVERITY must be SEV-1, SEV-2, SEV-3 or SEV-4.")
        if self.recovery_enabled and self.mode == Mode.PRODUCTION and not self.recovery_recipients:
            errors.append("Production requires RECOVERY_ALERT_EMAILS or OPERATOR_ALERT_EMAIL for incident escalation.")
        if self.mode == Mode.PRODUCTION:
            if self.database_url.startswith("sqlite"):
                errors.append("Production mode requires PostgreSQL/Supabase DATABASE_URL (SQLite is not allowed).")
            if not self.require_sender_auth:
                errors.append("REQUIRE_SENDER_AUTH must be true in production.")
            if self.storage_backend != "supabase":
                errors.append("Production mode requires STORAGE_BACKEND=supabase (private bucket).")
            if self.malware_scanner == "none" and self.require_malware_scan:
                errors.append("REQUIRE_MALWARE_SCAN=true but MALWARE_SCANNER=none.")
        return errors
