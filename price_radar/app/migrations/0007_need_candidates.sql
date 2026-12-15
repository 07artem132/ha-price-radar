ALTER TABLE watches
    ADD COLUMN candidates_checked_at timestamptz,
    ADD COLUMN candidate_unit text CHECK (candidate_unit IN ('kg', 'l', 'pcs'));
