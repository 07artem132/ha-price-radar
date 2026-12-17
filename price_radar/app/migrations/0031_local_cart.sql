CREATE TABLE local_cart (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0)
);
INSERT INTO local_cart DEFAULT VALUES;

CREATE TABLE local_cart_lines (
    id uuid PRIMARY KEY,
    added_revision bigint NOT NULL UNIQUE,
    kind text NOT NULL CHECK (kind IN ('need', 'sku')),
    title text NOT NULL,
    quantity numeric NOT NULL CHECK (quantity > 0),
    unit text NOT NULL,
    chain text,
    store_id text,
    product_key text,
    search_seen_at timestamptz,
    search_expires_at timestamptz,
    CHECK ((kind = 'need' AND chain IS NULL AND store_id IS NULL AND product_key IS NULL AND search_seen_at IS NULL)
        OR (kind = 'sku' AND chain IS NOT NULL AND store_id IS NOT NULL AND product_key IS NOT NULL
            AND unit IN ('piece', 'pack', 'kg'))),
    CHECK ((search_seen_at IS NULL) = (search_expires_at IS NULL))
);

CREATE TABLE local_cart_receipts (
    mutation_id uuid PRIMARY KEY,
    fingerprint bytea NOT NULL
);
