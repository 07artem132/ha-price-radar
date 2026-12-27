CREATE TABLE reference_prices (
    source text NOT NULL,
    chain text NOT NULL,
    gtin text NOT NULL CHECK (gtin ~ '^[0-9]{13}$' AND gtin <> '0000000000000'),
    source_scope text NOT NULL CHECK (source_scope <> ''),
    price_kind text NOT NULL CHECK (price_kind <> ''),
    day date NOT NULL,
    price numeric(10,2) NOT NULL CHECK (price > 0),
    old_price numeric(10,2) CHECK (old_price > 0),
    promo text NOT NULL CHECK (promo IN ('yes', 'no', 'unknown')),
    promo_until date,
    region text,
    source_url text,
    fetched_at timestamptz,
    source_updated_at timestamptz,
    input_sha256 text,
    row_id text,
    rules_version text,
    PRIMARY KEY (source, chain, gtin, source_scope, price_kind, day)
);
CREATE INDEX reference_prices_gtin_day_idx ON reference_prices (gtin, day);
CREATE INDEX reference_prices_source_day_idx ON reference_prices (source, day);

CREATE TABLE reference_index (
    source text NOT NULL,
    key text NOT NULL,
    ref jsonb NOT NULL,
    checked_at timestamptz NOT NULL,
    backfilled_at timestamptz,
    PRIMARY KEY (source, key)
);

-- Незалежно від строку зберігання цін: NULL fact_digest означає маркер відкликання.
CREATE TABLE reference_revisions (
    source text NOT NULL,
    chain text NOT NULL,
    gtin text NOT NULL CHECK (gtin ~ '^[0-9]{13}$' AND gtin <> '0000000000000'),
    source_scope text NOT NULL,
    price_kind text NOT NULL,
    day date NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    release_id text NOT NULL,
    fact_digest text,
    PRIMARY KEY (source, chain, gtin, source_scope, price_kind, day)
);

-- Стан звірки має бути свіжим для поточного запуску, навіть після відновлення БД.
CREATE TABLE reference_checkpoints (
    source text PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    session_id uuid
);
