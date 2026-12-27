ALTER TABLE prices ADD COLUMN archive_source text;
COMMENT ON COLUMN prices.archive_source IS 'Approved Level B source identifier for the winning daily fact; NULL for own history.';
