CREATE TABLE receipts (
    id text PRIMARY KEY,
    fiscal_key text UNIQUE,
    hash text NOT NULL UNIQUE,
    imported_at timestamptz NOT NULL,
    store_text text
);

CREATE TABLE purchases (
    receipt_id text NOT NULL REFERENCES receipts (id) ON DELETE CASCADE,
    line_no integer NOT NULL,
    day date NOT NULL,
    title text NOT NULL,
    title_norm text NOT NULL,
    title_key text NOT NULL,
    qty numeric NOT NULL,
    price numeric NOT NULL,
    total numeric NOT NULL,
    product_key text REFERENCES products (product_key) ON DELETE SET NULL,
    PRIMARY KEY (receipt_id, line_no)
);

CREATE INDEX purchases_title_day ON purchases (title_key, day);
CREATE INDEX purchases_product_key ON purchases (product_key);
CREATE INDEX purchases_day ON purchases (day);

ALTER TABLE watches ADD COLUMN best_habitual jsonb;
