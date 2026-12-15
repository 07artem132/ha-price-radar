ALTER TABLE offers ADD COLUMN weighted boolean NOT NULL DEFAULT false;
UPDATE offers o SET weighted = true
FROM products p WHERE p.product_key = o.product_key AND p.size_value IS NULL AND o.unit_price_unit = 'kg';

CREATE TABLE plans (
    plan_id uuid PRIMARY KEY,
    payload jsonb NOT NULL,
    created_at timestamptz NOT NULL
);
CREATE INDEX plans_created_at_idx ON plans (created_at);
