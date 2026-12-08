-- VTAB Square recruitment agent - Phase 1 schema (generated)

CREATE TABLE agent_execution_logs (
	id SERIAL NOT NULL, 
	agent VARCHAR(64) NOT NULL, 
	action VARCHAR(128) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	application_id VARCHAR(64), 
	task_id INTEGER, 
	duration_ms INTEGER, 
	detail JSON NOT NULL, 
	error TEXT, 
	correlation_id VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id)
);

CREATE INDEX ix_agent_execution_logs_application_id ON agent_execution_logs (application_id);

CREATE TABLE agent_tasks (
	id SERIAL NOT NULL, 
	task_type VARCHAR(64) NOT NULL, 
	payload JSON NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	attempts INTEGER NOT NULL, 
	max_attempts INTEGER NOT NULL, 
	next_run_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	last_error TEXT, 
	idempotency_key VARCHAR(255) NOT NULL, 
	locked_by VARCHAR(64), 
	locked_at TIMESTAMP WITHOUT TIME ZONE, 
	application_id VARCHAR(64), 
	correlation_id VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_task_status CHECK (status IN ('PENDING','RUNNING','DONE','DEAD','CANCELLED')), 
	UNIQUE (idempotency_key)
);

CREATE INDEX ix_agent_tasks_task_type ON agent_tasks (task_type);

CREATE INDEX ix_agent_tasks_next_run_at ON agent_tasks (next_run_at);

CREATE INDEX ix_agent_tasks_status ON agent_tasks (status);

CREATE TABLE candidates (
	id VARCHAR(64) NOT NULL, 
	email VARCHAR(320) NOT NULL, 
	full_name VARCHAR(200), 
	name_source VARCHAR(32) NOT NULL, 
	phone VARCHAR(64), 
	profile JSON NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (email)
);

CREATE TABLE conversation_context (
	id SERIAL NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	thread_id VARCHAR(255), 
	last_inbound_email_id INTEGER, 
	last_outbound_email_id INTEGER, 
	summary JSON NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_conversation_application UNIQUE (application_id)
);

CREATE INDEX ix_conversation_context_application_id ON conversation_context (application_id);

CREATE TABLE email_messages (
	id SERIAL NOT NULL, 
	direction VARCHAR(3) NOT NULL, 
	provider_message_id VARCHAR(255), 
	rfc822_message_id VARCHAR(512) NOT NULL, 
	thread_id VARCHAR(255), 
	in_reply_to VARCHAR(512) NOT NULL, 
	"references" TEXT NOT NULL, 
	from_addr VARCHAR(320) NOT NULL, 
	from_name VARCHAR(320) NOT NULL, 
	to_addrs JSON NOT NULL, 
	subject TEXT NOT NULL, 
	body_text TEXT NOT NULL, 
	received_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	auth_results TEXT NOT NULL, 
	headers JSON NOT NULL, 
	intent VARCHAR(48), 
	intent_confidence FLOAT, 
	intent_reasons JSON NOT NULL, 
	processing_status VARCHAR(32) NOT NULL, 
	application_id VARCHAR(64), 
	candidate_id VARCHAR(64), 
	approval_request_id VARCHAR(64), 
	correlation_id VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_email_direction CHECK (direction IN ('IN','OUT')), 
	UNIQUE (provider_message_id)
);

CREATE INDEX ix_email_messages_thread_id ON email_messages (thread_id);

CREATE INDEX ix_email_messages_from_addr ON email_messages (from_addr);

CREATE INDEX ix_email_messages_application_id ON email_messages (application_id);

CREATE INDEX ix_email_messages_rfc822_message_id ON email_messages (rfc822_message_id);

CREATE TABLE email_outbox (
	id VARCHAR(64) NOT NULL, 
	idempotency_key VARCHAR(255) NOT NULL, 
	category VARCHAR(32) NOT NULL, 
	template_key VARCHAR(64) NOT NULL, 
	template_version VARCHAR(32) NOT NULL, 
	application_id VARCHAR(64), 
	to_addr VARCHAR(320) NOT NULL, 
	subject TEXT NOT NULL, 
	body_text TEXT NOT NULL, 
	thread_id VARCHAR(255), 
	in_reply_to VARCHAR(512) NOT NULL, 
	"references" TEXT NOT NULL, 
	rfc822_message_id VARCHAR(512) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	attempts INTEGER NOT NULL, 
	max_attempts INTEGER NOT NULL, 
	next_attempt_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	last_error TEXT, 
	provider_message_id VARCHAR(255), 
	on_sent_action VARCHAR(64), 
	approval_request_id VARCHAR(64), 
	correlation_id VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	sending_started_at TIMESTAMP WITHOUT TIME ZONE, 
	sent_at TIMESTAMP WITHOUT TIME ZONE, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_outbox_status CHECK (status IN ('PENDING','SENDING','SENT','DEAD','BLOCKED','CANCELLED')), 
	UNIQUE (idempotency_key)
);

CREATE INDEX ix_email_outbox_application_id ON email_outbox (application_id);

CREATE INDEX ix_email_outbox_status ON email_outbox (status);

CREATE TABLE integration_state (
	key VARCHAR(128) NOT NULL, 
	value JSON NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (key)
);

CREATE TABLE job_openings (
	id VARCHAR(64) NOT NULL, 
	title VARCHAR(200) NOT NULL, 
	aliases JSON NOT NULL, 
	department VARCHAR(200) NOT NULL, 
	location VARCHAR(200) NOT NULL, 
	employment_type VARCHAR(100) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	public_description TEXT NOT NULL, 
	required_documents JSON NOT NULL, 
	authorized_reviewers JSON NOT NULL, 
	rubric_version VARCHAR(32) NOT NULL, 
	policy_version VARCHAR(32) NOT NULL, 
	template_version VARCHAR(32) NOT NULL, 
	shortlist_threshold FLOAT NOT NULL, 
	config_hash VARCHAR(64) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_job_status CHECK (status IN ('ACTIVE','PAUSED','CLOSED'))
);

CREATE TABLE schema_migrations (
	version VARCHAR(64) NOT NULL, 
	description VARCHAR(255) NOT NULL, 
	applied_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (version)
);

CREATE TABLE system_settings (
	key VARCHAR(128) NOT NULL, 
	value JSON NOT NULL, 
	updated_by VARCHAR(320) NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (key)
);

CREATE TABLE workflow_events (
	id SERIAL NOT NULL, 
	event_type VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64), 
	candidate_id VARCHAR(64), 
	job_id VARCHAR(64), 
	from_state VARCHAR(48), 
	to_state VARCHAR(48), 
	source VARCHAR(32) NOT NULL, 
	source_message_id VARCHAR(255), 
	actor VARCHAR(320) NOT NULL, 
	payload JSON NOT NULL, 
	correlation_id VARCHAR(64) NOT NULL, 
	idempotency_key VARCHAR(255), 
	occurred_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	UNIQUE (idempotency_key)
);

CREATE INDEX ix_workflow_events_event_type ON workflow_events (event_type);

CREATE INDEX ix_workflow_events_application_id ON workflow_events (application_id);

CREATE TABLE applications (
	id VARCHAR(64) NOT NULL, 
	candidate_id VARCHAR(64), 
	job_id VARCHAR(64), 
	job_hint TEXT NOT NULL, 
	state VARCHAR(48) NOT NULL, 
	version INTEGER NOT NULL, 
	source VARCHAR(32) NOT NULL, 
	source_message_id VARCHAR(255) NOT NULL, 
	thread_id VARCHAR(255), 
	reply_to_addr VARCHAR(320) NOT NULL, 
	review_reason TEXT, 
	profile_snapshot JSON NOT NULL, 
	primary_document_id VARCHAR(64), 
	duplicate_of VARCHAR(64), 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_application_state CHECK (state IN ('APPLICATION_RECEIVED','DOCUMENTS_PENDING','DOCUMENTS_INVALID','DOCUMENTS_VALIDATED','PROFILE_EXTRACTION_PENDING','PROFILE_EXTRACTED','IDENTITY_REVIEW','JOB_MATCH_PENDING','JOB_MATCH_REVIEW','SCREENING_IN_PROGRESS','SCREENING_REVIEW','APPROVAL_PENDING','CLARIFICATION_PENDING','SHORTLIST_APPROVED','SHORTLISTED_AWAITING_SCHEDULING','REJECTION_APPROVED','REJECTED','WITHDRAWN','CLOSED','PROCESSING_FAILED')), 
	FOREIGN KEY(candidate_id) REFERENCES candidates (id), 
	FOREIGN KEY(job_id) REFERENCES job_openings (id)
);

CREATE INDEX ix_applications_job_id ON applications (job_id);

CREATE INDEX ix_applications_thread_id ON applications (thread_id);

CREATE INDEX ix_app_candidate_job ON applications (candidate_id, job_id);

CREATE INDEX ix_applications_candidate_id ON applications (candidate_id);

CREATE TABLE email_attachments (
	id VARCHAR(64) NOT NULL, 
	email_message_id INTEGER NOT NULL, 
	original_filename VARCHAR(512) NOT NULL, 
	declared_mime VARCHAR(255) NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	storage_path VARCHAR(512) NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(email_message_id) REFERENCES email_messages (id)
);

CREATE INDEX ix_email_attachments_email_message_id ON email_attachments (email_message_id);

CREATE INDEX ix_email_attachments_sha256 ON email_attachments (sha256);

CREATE TABLE job_requirements (
	id SERIAL NOT NULL, 
	job_id VARCHAR(64) NOT NULL, 
	criterion_key VARCHAR(64) NOT NULL, 
	name VARCHAR(200) NOT NULL, 
	category VARCHAR(32) NOT NULL, 
	required BOOLEAN NOT NULL, 
	weight INTEGER NOT NULL, 
	aliases JSON NOT NULL, 
	min_years FLOAT, 
	rubric_description TEXT NOT NULL, 
	rubric_version VARCHAR(32) NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_job_criterion_version UNIQUE (job_id, criterion_key, rubric_version), 
	CONSTRAINT ck_req_category CHECK (category IN ('SKILL','EXPERIENCE','EDUCATION','CERTIFICATION')), 
	CONSTRAINT ck_req_weight CHECK (weight >= 0 AND weight <= 100), 
	FOREIGN KEY(job_id) REFERENCES job_openings (id)
);

CREATE INDEX ix_job_requirements_job_id ON job_requirements (job_id);

CREATE TABLE approval_requests (
	id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	screening_result_id VARCHAR(64) NOT NULL, 
	job_id VARCHAR(64) NOT NULL, 
	reviewers JSON NOT NULL, 
	token_hash VARCHAR(64) NOT NULL, 
	status VARCHAR(16) NOT NULL, 
	decision VARCHAR(32), 
	decided_by VARCHAR(320), 
	decided_at TIMESTAMP WITHOUT TIME ZONE, 
	decision_source_message_id VARCHAR(255), 
	decision_note TEXT, 
	candidate_question TEXT, 
	human_review_note TEXT, 
	policy_version VARCHAR(32) NOT NULL, 
	rubric_version VARCHAR(32) NOT NULL, 
	expires_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	reissue_count INTEGER NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT ck_approval_status CHECK (status IN ('PENDING','DECIDED','EXPIRED','CANCELLED','SUPERSEDED')), 
	FOREIGN KEY(application_id) REFERENCES applications (id), 
	UNIQUE (token_hash)
);

CREATE INDEX ix_approval_requests_application_id ON approval_requests (application_id);

CREATE TABLE candidate_documents (
	id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	candidate_id VARCHAR(64), 
	attachment_id VARCHAR(64) NOT NULL, 
	original_filename VARCHAR(512) NOT NULL, 
	detected_type VARCHAR(16) NOT NULL, 
	size_bytes INTEGER NOT NULL, 
	sha256 VARCHAR(64) NOT NULL, 
	storage_path VARCHAR(512) NOT NULL, 
	page_count INTEGER, 
	validation_status VARCHAR(16) NOT NULL, 
	validation_errors JSON NOT NULL, 
	malware_scan VARCHAR(32) NOT NULL, 
	text_source VARCHAR(16) NOT NULL, 
	text_quality VARCHAR(16) NOT NULL, 
	extracted_text TEXT NOT NULL, 
	resume_likelihood FLOAT NOT NULL, 
	is_primary_resume BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	CONSTRAINT uq_document_per_application UNIQUE (application_id, sha256), 
	CONSTRAINT ck_doc_validation CHECK (validation_status IN ('VALID','INVALID')), 
	FOREIGN KEY(application_id) REFERENCES applications (id), 
	FOREIGN KEY(attachment_id) REFERENCES email_attachments (id)
);

CREATE INDEX ix_candidate_documents_application_id ON candidate_documents (application_id);

CREATE TABLE screening_results (
	id VARCHAR(64) NOT NULL, 
	application_id VARCHAR(64) NOT NULL, 
	job_id VARCHAR(64) NOT NULL, 
	rubric_version VARCHAR(32) NOT NULL, 
	report JSON NOT NULL, 
	weighted_score FLOAT, 
	suggested_outcome VARCHAR(32) NOT NULL, 
	superseded BOOLEAN NOT NULL, 
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL, 
	PRIMARY KEY (id), 
	FOREIGN KEY(application_id) REFERENCES applications (id)
);

CREATE INDEX ix_screening_results_application_id ON screening_results (application_id);

