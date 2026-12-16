ALTER TABLE watches ADD COLUMN candidate_revision bigint NOT NULL DEFAULT 0;

UPDATE watches
SET candidates_checked_at = NULL
WHERE kind = 'need' AND candidates_checked_at IS NOT NULL;
