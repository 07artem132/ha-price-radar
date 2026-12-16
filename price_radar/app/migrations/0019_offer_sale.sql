ALTER TABLE offers
    ADD COLUMN sale_kind text NOT NULL DEFAULT 'unknown'
        CHECK (sale_kind IN ('piece', 'packaged', 'weighted', 'unknown')),
    ADD COLUMN pack_count integer CHECK (pack_count > 0);

UPDATE offers SET sale_kind = 'weighted' WHERE weighted;
