-- Явний публічний негатив існує і для SKU без звичайної ціни.
CREATE TABLE catalog_offer_absences (
    product_key text NOT NULL REFERENCES products(product_key) ON DELETE CASCADE,
    store_id text NOT NULL,
    observed_at timestamptz NOT NULL,
    PRIMARY KEY (product_key, store_id)
);
