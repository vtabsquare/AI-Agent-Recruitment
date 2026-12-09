-- Interview Workflow Improvements - Phase 3: resume-based AI interview question sections.
-- Additive only: existing rows keep NULL (section is derived from question_mode / competency at read time).
BEGIN;

ALTER TABLE session_question_sets ADD COLUMN IF NOT EXISTS question_category VARCHAR(16);

INSERT INTO schema_migrations (version, description, applied_at)
SELECT '0012', 'Resume-based AI interview question sections', NOW()
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '0012');

COMMIT;
