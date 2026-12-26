-- До цієї міграції єдиним джерелом prices були звичайні скани стежень.
-- Невідомі історичні умови й одиниці не відновлюємо з поточних offers.
ALTER TABLE prices
    ADD COLUMN watch_seen boolean NOT NULL DEFAULT true,
    ADD COLUMN catalog_seen boolean NOT NULL DEFAULT false,
    ADD COLUMN winner_source text NOT NULL DEFAULT 'watch'
        CHECK (winner_source IN ('watch', 'catalog', 'unknown')),
    ADD COLUMN conditional_offer text,
    ADD COLUMN unit_price_unit text CHECK (unit_price_unit IN ('kg', 'l', 'pcs')),
    ADD COLUMN public_quantity jsonb,
    ADD COLUMN quantity_terms jsonb NOT NULL DEFAULT '[]',
    ADD CONSTRAINT prices_membership CHECK (watch_seen OR catalog_seen);

ALTER TABLE prices
    ALTER COLUMN watch_seen DROP DEFAULT,
    ALTER COLUMN catalog_seen DROP DEFAULT,
    ALTER COLUMN winner_source DROP DEFAULT;
