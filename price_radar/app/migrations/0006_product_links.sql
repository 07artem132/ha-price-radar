CREATE TABLE product_links (
    a text COLLATE "C" NOT NULL REFERENCES products ON DELETE CASCADE,
    b text COLLATE "C" NOT NULL REFERENCES products ON DELETE CASCADE,
    method text NOT NULL CHECK (method IN ('ean', 'fuzzy')),
    score numeric NOT NULL CHECK (score BETWEEN 0 AND 1),
    checked_at timestamptz NOT NULL,
    PRIMARY KEY (a, b),
    CHECK (a < b AND split_part(a, ':', 1) <> split_part(b, ':', 1))
);
CREATE INDEX product_links_b_idx ON product_links (b);

CREATE TABLE product_match_checks (
    product_key text NOT NULL REFERENCES products ON DELETE CASCADE,
    chain text NOT NULL,
    store_id text NOT NULL,
    ean text NOT NULL,
    checked_at timestamptz NOT NULL,
    PRIMARY KEY (product_key, chain),
    FOREIGN KEY (chain, store_id) REFERENCES stores (chain, store_id)
);

ALTER TABLE watches ADD COLUMN best jsonb;
