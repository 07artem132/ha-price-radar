-- Each existing balance becomes exactly one lot in place, retaining its id and exact cost.
ALTER TABLE recipe_pantry_stock
    DROP CONSTRAINT recipe_pantry_stock_product_query_unit_key,
    ADD COLUMN opened text NOT NULL DEFAULT 'unknown' CHECK (opened IN ('unknown', 'closed', 'opened')),
    ADD COLUMN label_date date,
    ADD COLUMN date_kind text CHECK (date_kind IN ('use_by', 'best_before')),
    ADD CHECK ((label_date IS NULL) = (date_kind IS NULL));
CREATE INDEX recipe_pantry_stock_identity ON recipe_pantry_stock (product, query, unit);
