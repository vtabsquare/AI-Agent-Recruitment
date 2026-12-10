-- Review Update Part 1 / Section 3: five interview question sections.
-- EXPERIENCE_PROJECT is 18 characters, so question_category is widened from VARCHAR(16) to VARCHAR(32).
-- Non-destructive: existing values (including legacy VERBAL rows) are kept unchanged.
BEGIN;

ALTER TABLE session_question_sets ADD COLUMN IF NOT EXISTS question_category VARCHAR(32);
ALTER TABLE session_question_sets ALTER COLUMN question_category TYPE VARCHAR(32);

INSERT INTO schema_migrations (version, description, applied_at)
SELECT '0014', 'Five interview question sections (wider question_category)', NOW()
WHERE NOT EXISTS (SELECT 1 FROM schema_migrations WHERE version = '0014');

COMMIT;
