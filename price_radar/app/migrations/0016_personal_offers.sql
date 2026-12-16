ALTER TABLE offers ADD COLUMN card_price numeric(10,2);

CREATE TABLE personal_offers (
    chain text NOT NULL REFERENCES chain_accounts(chain) ON DELETE CASCADE,
    product_key text NOT NULL REFERENCES products(product_key) ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('card', 'personal', 'coupon')),
    price numeric(10,2) CHECK (price > 0),
    auto_applied boolean NOT NULL CHECK (NOT auto_applied OR (price IS NOT NULL AND kind <> 'coupon')),
    conditions text,
    valid_until timestamptz,
    fetched_at timestamptz NOT NULL,
    store_id text,
    PRIMARY KEY (chain, product_key, kind)
);
