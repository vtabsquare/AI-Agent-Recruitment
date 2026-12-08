-- Migration 0010: Phase 4 Evaluation, Follow-up (onboarding) and Recovery Agent tables (PostgreSQL / Supabase).

-- Additive only: no existing table, column or CHECK constraint is modified. Safe to run once; the application

-- applies the same change automatically via run_migrations() (schema_migrations version '0010').

BEGIN;

CREATE TABLE IF NOT EXISTS evaluation_rubrics (
	id SERIAL NOT NULL, 
	rubric_id VARCHAR(64) NOT NULL, 
	version VARCHAR(32) NOT NULL, 
	job_id VARCHAR(64) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	scale_max FLOAT NOT NULL, 
	criteria JSON NOT NULL, 
	content_sha256 VARCHAR(64) NOT NULL, 
	approved_by VARCHAR(320) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_rubric_version UNIQUE (rubric_id, version), 
	CONSTRAINT ck_rubric_status CHECK (status IN ('DRAFT','APPROVED','RETIRED'))
);

CREATE INDEX IF NOT EXISTS ix_evaluation_rubrics_job_id ON evaluation_rubrics (job_id);

CREATE INDEX IF NOT EXISTS ix_evaluation_rubrics_rubric_id ON evaluation_rubrics (rubric_id);

CREATE TABLE IF NOT EXISTS recovery_incidents (
	id VARCHAR(64) NOT NULL, 
	fingerprint VARCHAR(255) NOT NULL, 
	incident_type VARCHAR(64) NOT NULL, 
	failure_class VARCHAR(32) NOT NULL, 
	severity VARCHAR(8) NOT NULL, 
	status VARCHAR(40) NOT NULL, 
	service VARCHAR(64) NOT NULL, 
	environment VARCHAR(16) NOT NULL, 
	summary TEXT NOT NULL, 
	context JSON NOT NULL, 
	correlation_id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64), 
	interview_session_id VARCHAR(64), 
	task_id INTEGER, 
	outbox_id VARCHAR(64), 
	occurrence_count INTEGER NOT NULL, 
	recovery_attempts INTEGER NOT NULL, 
	processing_paused BOOLEAN NOT NULL, 
	quarantined BOOLEAN NOT NULL, 
	requires_ack BOOLEAN NOT NULL, 
	verify_after TIMESTAMP WITHOUT TIME ZONE, 
	first_seen_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	last_seen_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	acknowledged_by VARCHAR(320), 
	acknowledged_at TIMESTAMP WITHOUT TIME ZONE, 
	resolved_at TIMESTAMP WITHOUT TIME ZONE, 
	resolution_note TEXT, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_incident_status CHECK (status IN ('INCIDENT_DETECTED','INCIDENT_CLASSIFIED','RECOVERY_IN_PROGRESS','RECOVERY_VERIFICATION_PENDING','RECOVERED','ESCALATION_PENDING','ADMIN_NOTIFIED','ACKNOWLEDGED','RESOLUTION_IN_PROGRESS','RESOLVED','CLOSED')), 
	CONSTRAINT ck_incident_severity CHECK (severity IN ('SEV-1','SEV-2','SEV-3','SEV-4'))
);

CREATE INDEX IF NOT EXISTS ix_recovery_incidents_application_id ON recovery_incidents (application_id);

CREATE INDEX IF NOT EXISTS ix_recovery_incidents_fingerprint ON recovery_incidents (fingerprint);

CREATE INDEX IF NOT EXISTS ix_recovery_incidents_incident_type ON recovery_incidents (incident_type);

CREATE INDEX IF NOT EXISTS ix_recovery_incidents_status ON recovery_incidents (status);

CREATE TABLE IF NOT EXISTS admin_alerts (
	id VARCHAR(64) NOT NULL, 
	incident_id VARCHAR(64) NOT NULL, 
	escalation_number INTEGER NOT NULL, 
	recipient VARCHAR(320) NOT NULL, 
	channel VARCHAR(16) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	outbox_id VARCHAR(64), 
	message_id VARCHAR(512), 
	last_error TEXT, 
	acknowledged_by VARCHAR(320), 
	acknowledged_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	sent_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_admin_alert UNIQUE (incident_id, escalation_number, recipient), 
	CONSTRAINT ck_admin_alert_status CHECK (status IN ('PENDING','SENT','FAILED','FALLBACK_LOGGED','CANCELLED')), 
	FOREIGN KEY(incident_id) REFERENCES recovery_incidents (id)
);

CREATE INDEX IF NOT EXISTS ix_admin_alerts_incident_id ON admin_alerts (incident_id);

CREATE TABLE IF NOT EXISTS recovery_attempts (
	id SERIAL NOT NULL, 
	incident_id VARCHAR(64) NOT NULL, 
	attempt_number INTEGER NOT NULL, 
	action VARCHAR(64) NOT NULL, 
	result VARCHAR(24) NOT NULL, 
	verification VARCHAR(24) NOT NULL, 
	detail JSON NOT NULL, 
	started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	finished_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_recovery_attempt UNIQUE (incident_id, attempt_number), 
	CONSTRAINT ck_recovery_attempt_result CHECK (result IN ('STARTED','SUCCEEDED','FAILED','SKIPPED')), 
	CONSTRAINT ck_recovery_attempt_verification CHECK (verification IN ('PENDING','PASSED','FAILED','NOT_APPLICABLE')), 
	FOREIGN KEY(incident_id) REFERENCES recovery_incidents (id)
);

CREATE INDEX IF NOT EXISTS ix_recovery_attempts_incident_id ON recovery_attempts (incident_id);

CREATE TABLE IF NOT EXISTS evaluation_runs (
	id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	candidate_id VARCHAR(64), 
	job_id VARCHAR(64), 
	interview_session_id VARCHAR(64) NOT NULL, 
	interview_round_id VARCHAR(64) NOT NULL, 
	evaluation_version INTEGER NOT NULL, 
	artifact_version VARCHAR(64) NOT NULL, 
	status VARCHAR(40) NOT NULL, 
	rubric_id VARCHAR(64), 
	rubric_version VARCHAR(32), 
	rubric_snapshot JSON NOT NULL, 
	model_provider VARCHAR(64) NOT NULL, 
	model_name VARCHAR(128) NOT NULL, 
	prompt_version VARCHAR(32) NOT NULL, 
	llm_attempts INTEGER NOT NULL, 
	evidence_refs JSON NOT NULL, 
	evidence_summary JSON NOT NULL, 
	output JSON NOT NULL, 
	validation_errors JSON NOT NULL, 
	review_reason TEXT, 
	human_review_status VARCHAR(32), 
	started_at TIMESTAMP WITHOUT TIME ZONE, 
	completed_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_eval_session_version UNIQUE (interview_session_id, evaluation_version), 
	CONSTRAINT ck_eval_run_status CHECK (status IN ('EVALUATION_PENDING','EVIDENCE_COLLECTION_PENDING','EVIDENCE_VALIDATION_PENDING','EVALUATION_IN_PROGRESS','EVALUATION_VALIDATION_PENDING','EVALUATION_REVIEW_REQUIRED','EVALUATION_COMPLETED','PDF_GENERATION_PENDING','PDF_GENERATED','ADMIN_EMAIL_PENDING','ADMIN_EMAIL_SENT','ADMIN_REVIEW_PENDING','EVALUATION_FAILED')), 
	FOREIGN KEY(application_id) REFERENCES applications (id), 
	FOREIGN KEY(interview_session_id) REFERENCES interview_sessions (id)
);

CREATE INDEX IF NOT EXISTS ix_evaluation_runs_application_id ON evaluation_runs (application_id);

CREATE INDEX IF NOT EXISTS ix_evaluation_runs_interview_session_id ON evaluation_runs (interview_session_id);

CREATE INDEX IF NOT EXISTS ix_evaluation_runs_status ON evaluation_runs (status);

CREATE TABLE IF NOT EXISTS admin_decision_requests (
	id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	evaluation_run_id VARCHAR(64) NOT NULL, 
	evaluation_report_id VARCHAR(64) NOT NULL, 
	report_version INTEGER NOT NULL, 
	reviewers JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	reminder_count INTEGER NOT NULL, 
	expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	decided_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_adr_status CHECK (status IN ('PENDING','DECIDED','EXPIRED','SUPERSEDED','CANCELLED')), 
	CONSTRAINT ck_adr_reminder_count CHECK (reminder_count IN (0, 1)), 
	FOREIGN KEY(application_id) REFERENCES applications (id), 
	FOREIGN KEY(evaluation_run_id) REFERENCES evaluation_runs (id)
);

CREATE INDEX IF NOT EXISTS ix_admin_decision_requests_application_id ON admin_decision_requests (application_id);

CREATE INDEX IF NOT EXISTS ix_admin_decision_requests_evaluation_run_id ON admin_decision_requests (evaluation_run_id);

CREATE TABLE IF NOT EXISTS evaluation_criteria_results (
	id SERIAL NOT NULL, 
	evaluation_run_id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	interview_session_id VARCHAR(64) NOT NULL, 
	criterion_id VARCHAR(64) NOT NULL, 
	criterion_name VARCHAR(200) NOT NULL, 
	assessment VARCHAR(24) NOT NULL, 
	score FLOAT, 
	evidence_references JSON NOT NULL, 
	reasoning TEXT NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_eval_criterion UNIQUE (evaluation_run_id, criterion_id), 
	CONSTRAINT ck_eval_criterion_assessment CHECK (assessment IN ('EXCEEDS','MEETS','PARTIALLY_MEETS','DOES_NOT_MEET','INSUFFICIENT_EVIDENCE')), 
	FOREIGN KEY(evaluation_run_id) REFERENCES evaluation_runs (id)
);

CREATE INDEX IF NOT EXISTS ix_evaluation_criteria_results_application_id ON evaluation_criteria_results (application_id);

CREATE INDEX IF NOT EXISTS ix_evaluation_criteria_results_evaluation_run_id ON evaluation_criteria_results (evaluation_run_id);

CREATE TABLE IF NOT EXISTS evaluation_reports (
	id VARCHAR(64) NOT NULL, 
	evaluation_run_id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	interview_session_id VARCHAR(64) NOT NULL, 
	report_version INTEGER NOT NULL, 
	structured_result JSON NOT NULL, 
	pdf_storage_key VARCHAR(512) NOT NULL, 
	pdf_sha256 VARCHAR(64) NOT NULL, 
	status VARCHAR(24) NOT NULL, 
	generation_attempts INTEGER NOT NULL, 
	last_error TEXT, 
	generated_at TIMESTAMP WITHOUT TIME ZONE, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_eval_report_version UNIQUE (evaluation_run_id, report_version), 
	CONSTRAINT ck_eval_report_status CHECK (status IN ('PENDING','GENERATED','STORED','FAILED')), 
	FOREIGN KEY(evaluation_run_id) REFERENCES evaluation_runs (id)
);

CREATE INDEX IF NOT EXISTS ix_evaluation_reports_application_id ON evaluation_reports (application_id);

CREATE INDEX IF NOT EXISTS ix_evaluation_reports_evaluation_run_id ON evaluation_reports (evaluation_run_id);

CREATE TABLE IF NOT EXISTS admin_decisions (
	id VARCHAR(64) NOT NULL, 
	decision_request_id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	evaluation_run_id VARCHAR(64) NOT NULL, 
	report_version INTEGER NOT NULL, 
	decision VARCHAR(32) NOT NULL, 
	approver VARCHAR(320) NOT NULL, 
	source VARCHAR(16) NOT NULL, 
	token_hash VARCHAR(64), 
	note TEXT NOT NULL, 
	onboarding_details JSON NOT NULL, 
	decided_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_admin_decision CHECK (decision IN ('APPROVE_ONBOARDING','DECLINE_ONBOARDING','REQUEST_REVIEW','REQUEST_CLARIFICATION')), 
	FOREIGN KEY(decision_request_id) REFERENCES admin_decision_requests (id), 
	UNIQUE (token_hash)
);

CREATE INDEX IF NOT EXISTS ix_admin_decisions_application_id ON admin_decisions (application_id);

CREATE INDEX IF NOT EXISTS ix_admin_decisions_decision_request_id ON admin_decisions (decision_request_id);

CREATE TABLE IF NOT EXISTS onboarding_requests (
	id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	candidate_id VARCHAR(64), 
	admin_decision_id VARCHAR(64) NOT NULL, 
	evaluation_run_id VARCHAR(64) NOT NULL, 
	report_version INTEGER NOT NULL, 
	details_version INTEGER NOT NULL, 
	supersedes_id VARCHAR(64), 
	approved_details JSON NOT NULL, 
	approved_by VARCHAR(320) NOT NULL, 
	candidate_email VARCHAR(320) NOT NULL, 
	state VARCHAR(40) NOT NULL, 
	template_key VARCHAR(64) NOT NULL, 
	template_version VARCHAR(32) NOT NULL, 
	outbox_id VARCHAR(64), 
	message_id VARCHAR(512), 
	provider_message_id VARCHAR(255), 
	thread_id VARCHAR(255), 
	sent_at TIMESTAMP WITHOUT TIME ZONE, 
	response_deadline VARCHAR(64), 
	reminder_count INTEGER NOT NULL, 
	reminder_due_at TIMESTAMP WITHOUT TIME ZONE, 
	reminder_sent_at TIMESTAMP WITHOUT TIME ZONE, 
	final_escalation_due_at TIMESTAMP WITHOUT TIME ZONE, 
	clarification_sent BOOLEAN NOT NULL, 
	last_response_at TIMESTAMP WITHOUT TIME ZONE, 
	closed_reason TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_onboarding_reminder_count CHECK (reminder_count IN (0, 1)), 
	CONSTRAINT ck_onboarding_state CHECK (state IN ('ONBOARDING_APPROVAL_PENDING','ONBOARDING_APPROVED','ONBOARDING_EMAIL_PENDING','ONBOARDING_EMAIL_SENT','AWAITING_CANDIDATE_RESPONSE','REMINDER_SCHEDULED','REMINDER_SENT','CANDIDATE_ACCEPTED','CANDIDATE_DECLINED','CANDIDATE_QUESTION_PENDING','CANDIDATE_CHANGE_REQUESTED','CANDIDATE_WITHDRAWN','NO_RESPONSE_ESCALATED','AWAITING_ADMIN_DECISION','ONBOARDING_CLOSED','ONBOARDING_EMAIL_FAILED')), 
	FOREIGN KEY(application_id) REFERENCES applications (id), 
	FOREIGN KEY(admin_decision_id) REFERENCES admin_decisions (id)
);

CREATE INDEX IF NOT EXISTS ix_onboarding_requests_application_id ON onboarding_requests (application_id);

CREATE INDEX IF NOT EXISTS ix_onboarding_requests_state ON onboarding_requests (state);

CREATE TABLE IF NOT EXISTS onboarding_reminders (
	id SERIAL NOT NULL, 
	onboarding_request_id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	idempotency_key VARCHAR(160) NOT NULL, 
	due_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	outbox_id VARCHAR(64), 
	message_id VARCHAR(512), 
	sent_at TIMESTAMP WITHOUT TIME ZONE, 
	cancelled_reason TEXT, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_onb_reminder_status CHECK (status IN ('SCHEDULED','SENDING','SENT','CANCELLED','FAILED')), 
	UNIQUE (onboarding_request_id), 
	FOREIGN KEY(onboarding_request_id) REFERENCES onboarding_requests (id), 
	UNIQUE (idempotency_key)
);

CREATE INDEX IF NOT EXISTS ix_onboarding_reminders_application_id ON onboarding_reminders (application_id);

CREATE INDEX IF NOT EXISTS ix_onboarding_reminders_due_at ON onboarding_reminders (due_at);

CREATE TABLE IF NOT EXISTS onboarding_responses (
	id SERIAL NOT NULL, 
	onboarding_request_id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	email_message_id INTEGER, 
	response_type VARCHAR(32) NOT NULL, 
	confidence FLOAT NOT NULL, 
	excerpt TEXT NOT NULL, 
	is_duplicate BOOLEAN NOT NULL, 
	is_stale BOOLEAN NOT NULL, 
	action_taken VARCHAR(64) NOT NULL, 
	received_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_onboarding_response_type CHECK (response_type IN ('ONBOARDING_ACCEPTED','ONBOARDING_DECLINED','QUESTION_OR_CLARIFICATION','REQUESTS_CHANGE','WITHDRAWAL','AMBIGUOUS_RESPONSE','NO_RESPONSE')), 
	FOREIGN KEY(onboarding_request_id) REFERENCES onboarding_requests (id), 
	UNIQUE (email_message_id)
);

CREATE INDEX IF NOT EXISTS ix_onboarding_responses_application_id ON onboarding_responses (application_id);

CREATE INDEX IF NOT EXISTS ix_onboarding_responses_onboarding_request_id ON onboarding_responses (onboarding_request_id);

INSERT INTO schema_migrations (version, description, applied_at) VALUES ('0010', 'Phase 4 Evaluation, Follow-up (onboarding) and Recovery Agent tables', now()) ON CONFLICT (version) DO NOTHING;

COMMIT;
