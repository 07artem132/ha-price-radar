ALTER TABLE prices ADD COLUMN package jsonb;
CREATE INDEX prices_package_family_idx ON prices (scope_id, (package->>'family'), day)
    WHERE package->>'family' IS NOT NULL;
CREATE INDEX prices_package_gtin_idx ON prices (scope_id, (package->>'gtin'), day)
    WHERE package->>'gtin' IS NOT NULL;

CREATE TABLE package_decisions (
    chain text NOT NULL,
    scope_id text NOT NULL,
    before_gtin text NOT NULL,
    after_gtin text NOT NULL,
    evidence text NOT NULL,
    decision text NOT NULL CHECK (decision IN ('confirmed', 'rejected')),
    PRIMARY KEY (chain, scope_id, before_gtin, after_gtin, evidence)
);
