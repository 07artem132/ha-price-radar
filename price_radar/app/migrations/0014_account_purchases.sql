ALTER TABLE receipts
    ALTER COLUMN hash DROP NOT NULL,
    ADD COLUMN source text NOT NULL DEFAULT 'text',
    ADD COLUMN chain text,
    ADD COLUMN store_id text,
    ADD COLUMN external_id text,
    ADD UNIQUE (source, external_id);

CREATE TABLE receipt_external_ids (
    source text NOT NULL,
    external_id text NOT NULL,
    receipt_id text NOT NULL REFERENCES receipts (id) ON DELETE CASCADE,
    PRIMARY KEY (source, external_id)
);

ALTER TABLE purchases ADD COLUMN chain_product_id text;
