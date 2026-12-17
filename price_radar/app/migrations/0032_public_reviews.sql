ALTER TABLE products
    ADD COLUMN review_mean numeric,
    ADD COLUMN review_count numeric,
    ADD COLUMN review_variant text[],
    ADD COLUMN review_observed_at timestamptz,
    ADD CONSTRAINT products_review_aggregate CHECK (
        (review_mean IS NULL AND review_count IS NULL AND review_variant IS NULL)
        OR (review_mean IS NOT NULL AND review_mean BETWEEN 1 AND 5
            AND review_count IS NOT NULL AND review_count >= 1 AND review_count = trunc(review_count)
            AND review_count < 'Infinity'::numeric
            AND review_variant IS NOT NULL AND review_observed_at IS NOT NULL)
    );
