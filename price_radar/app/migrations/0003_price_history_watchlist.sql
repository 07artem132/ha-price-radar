CREATE TABLE products (
    product_key text GENERATED ALWAYS AS (chain || ':' || product_id) STORED PRIMARY KEY,
    chain text NOT NULL,
    product_id text NOT NULL,
    title text NOT NULL,
    title_norm text NOT NULL,
    norm_version integer NOT NULL,
    brand text,
    ean text,
    size_value numeric(12,3),
    size_unit text CHECK (size_unit IN ('g', 'ml', 'pcs')),
    unit_kind text GENERATED ALWAYS AS (
        CASE size_unit WHEN 'g' THEN 'mass' WHEN 'ml' THEN 'volume' WHEN 'pcs' THEN 'count' END
    ) STORED,
    url text NOT NULL,
    image text,
    category text,
    provider_data jsonb NOT NULL DEFAULT '{}',
    last_seen timestamptz NOT NULL,
    UNIQUE (chain, product_id)
);
CREATE INDEX products_ean_idx ON products (ean);
CREATE INDEX products_title_idx ON products (chain, title_norm);

CREATE TABLE offers (
    product_key text NOT NULL REFERENCES products ON DELETE CASCADE,
    store_id text NOT NULL,
    price numeric(10,2) NOT NULL,
    old_price numeric(10,2),
    unit_price numeric(10,2),
    unit_price_unit text CHECK (unit_price_unit IN ('kg', 'l', 'pcs')),
    stock text NOT NULL CHECK (stock IN ('in_stock', 'running_out', 'out_of_stock', 'unknown')),
    stock_qty numeric(12,3),
    conditional_offer jsonb,
    seen_at timestamptz NOT NULL,
    not_found_since timestamptz,
    PRIMARY KEY (product_key, store_id)
);

CREATE TABLE prices (
    product_key text NOT NULL REFERENCES products ON DELETE CASCADE,
    scope_id text NOT NULL,
    day date NOT NULL,
    price numeric(10,2) NOT NULL,
    old_price numeric(10,2),
    seen_at timestamptz NOT NULL,
    PRIMARY KEY (product_key, scope_id, day)
);
CREATE INDEX prices_day_idx ON prices (day);

CREATE TABLE watches (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('product', 'need')),
    title text NOT NULL,
    query_norm text UNIQUE,
    product_key text UNIQUE REFERENCES products,
    dismissed boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL,
    CHECK ((kind = 'product' AND product_key IS NOT NULL AND query_norm IS NULL)
        OR (kind = 'need' AND product_key IS NULL AND query_norm IS NOT NULL))
);

CREATE TABLE watch_sources (
    watch_id bigint NOT NULL REFERENCES watches ON DELETE CASCADE,
    source text NOT NULL CHECK (source IN ('manual', 'todo', 'receipt')),
    ref text NOT NULL,
    added_at timestamptz NOT NULL,
    PRIMARY KEY (watch_id, source, ref)
);

CREATE TABLE watch_products (
    watch_id bigint NOT NULL REFERENCES watches ON DELETE CASCADE,
    product_key text NOT NULL REFERENCES products ON DELETE CASCADE,
    role text NOT NULL CHECK (role IN ('self', 'match', 'candidate', 'excluded')),
    habitual boolean NOT NULL DEFAULT false,
    refreshed_at timestamptz NOT NULL,
    PRIMARY KEY (watch_id, product_key)
);
CREATE INDEX watch_products_product_idx ON watch_products (product_key);
