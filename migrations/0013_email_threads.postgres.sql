-- Migration 0013: Email thread consolidation (PostgreSQL / Supabase).
-- Additive only: new email_threads table + nullable candidate_id / email_thread_id on email_outbox.
BEGIN;

CREATE TABLE IF NOT EXISTS email_threads (
    id VARCHAR(64) NOT NULL,
    application_id VARCHAR(64) NOT NULL REFERENCES applications(id),
    candidate_id VARCHAR(64),
    recruiter_id VARCHAR(320),
    role_scope VARCHAR(16) NOT NULL,
    recipient_email VARCHAR(320) NOT NULL,
    subject VARCHAR(255) NOT NULL,
    provider_thread_id VARCHAR(255),
    root_message_id VARCHAR(512) NOT NULL DEFAULT '',
    last_message_id VARCHAR(512) NOT NULL DEFAULT '',
    "references" TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_email_thread_scope UNIQUE (application_id, role_scope, recipient_email),
    CONSTRAINT ck_email_thread_role_scope CHECK (role_scope IN ('CANDIDATE','RECRUITER'))
);

CREATE INDEX IF NOT EXISTS ix_email_threads_application_id ON email_threads (application_id);
CREATE INDEX IF NOT EXISTS ix_email_threads_candidate_id ON email_threads (candidate_id);
CREATE INDEX IF NOT EXISTS ix_email_threads_recipient_email ON email_threads (recipient_email);

ALTER TABLE email_outbox ADD COLUMN IF NOT EXISTS candidate_id VARCHAR(64);
ALTER TABLE email_outbox ADD COLUMN IF NOT EXISTS email_thread_id VARCHAR(64);
CREATE INDEX IF NOT EXISTS ix_email_outbox_candidate_id ON email_outbox (candidate_id);
CREATE INDEX IF NOT EXISTS ix_email_outbox_email_thread_id ON email_outbox (email_thread_id);

INSERT INTO schema_migrations (version, description, applied_at)
SELECT '0013', 'Email thread consolidation (email_threads + outbox thread columns)', NOW()
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '0013');

COMMIT;
