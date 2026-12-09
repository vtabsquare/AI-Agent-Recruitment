-- Migration 0011: Automated daily interview slots + cross-application slot reservation lock (PostgreSQL / Supabase).
-- Interview Workflow Improvements - Phase 1.
-- Additive only: one new table; no existing table, column or CHECK constraint is modified.
-- The application applies the same change automatically via run_migrations() (schema_migrations version '0011').

BEGIN;

CREATE TABLE IF NOT EXISTS interview_slot_reservations (
	id VARCHAR(64) NOT NULL,
	resource_key VARCHAR(320) NOT NULL,
	slot_date VARCHAR(10) NOT NULL,
	slot_key VARCHAR(32) NOT NULL,
	start_utc TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	end_utc TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	timezone VARCHAR(64) NOT NULL,
	application_id VARCHAR(64) NOT NULL,
	scheduling_request_id VARCHAR(64) NOT NULL,
	admin_slot_id VARCHAR(64),
	interview_id VARCHAR(64),
	status VARCHAR(16) NOT NULL,
	held_by VARCHAR(320) NOT NULL,
	confirmed_by VARCHAR(320),
	confirmed_at TIMESTAMP WITHOUT TIME ZONE,
	released_reason TEXT,
	created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT ck_slot_reservation_status CHECK (status IN ('HELD','CONFIRMED','RELEASED')),
	CONSTRAINT ck_slot_reservation_order CHECK (end_utc > start_utc)
);

CREATE INDEX IF NOT EXISTS ix_slot_reservation_window ON interview_slot_reservations (resource_key, slot_date);
-- Database-level double-booking guard: only one HELD/CONFIRMED reservation per (resource, start time).
CREATE UNIQUE INDEX IF NOT EXISTS uq_slot_reservation_active ON interview_slot_reservations (resource_key, start_utc)
	WHERE status IN ('HELD','CONFIRMED');
CREATE INDEX IF NOT EXISTS ix_interview_slot_reservations_application_id ON interview_slot_reservations (application_id);
CREATE INDEX IF NOT EXISTS ix_interview_slot_reservations_scheduling_request_id ON interview_slot_reservations (scheduling_request_id);

INSERT INTO schema_migrations (version, description, applied_at)
SELECT '0011', 'Automated daily interview slots + slot reservation lock', NOW()
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '0011');

COMMIT;
