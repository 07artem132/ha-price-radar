CREATE TABLE catalog_enrichment_cursor (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    chain text NOT NULL DEFAULT '',
    store_id text NOT NULL DEFAULT '',
    product_key text NOT NULL DEFAULT '',
    scope_hash text NOT NULL DEFAULT '',
    resume_at timestamptz NOT NULL DEFAULT '-infinity',
    lease bigint NOT NULL DEFAULT 0,
    lease_until timestamptz
);
INSERT INTO catalog_enrichment_cursor DEFAULT VALUES;

CREATE TABLE catalog_enrichment_budget (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    day date NOT NULL,
    attempts integer NOT NULL CHECK (attempts BETWEEN 1 AND 40)
);

-- Кеш спроб окремий від доказів: збій не є негативним збігом і не затирає факти.
CREATE TABLE catalog_enrichment_checks (
    subject text NOT NULL,
    step text NOT NULL CHECK (step IN ('store_photo','off','off_photo')),
    retry_at timestamptz NOT NULL,
    PRIMARY KEY (subject, step)
);
CREATE INDEX catalog_enrichment_checks_expiry ON catalog_enrichment_checks (retry_at);

CREATE TABLE catalog_enrichment_evidence (
    subject text NOT NULL,
    source text NOT NULL,
    field text NOT NULL CHECK (field IN ('ingredients','allergens','photo','photo_candidate')),
    value_hash bytea NOT NULL,
    value jsonb NOT NULL,
    url text NOT NULL,
    ean text NOT NULL CHECK (ean ~ '^[0-9]{13}$'),
    product_key text NOT NULL,
    card_hash text NOT NULL,
    confidence text NOT NULL CHECK (confidence IN ('exact_variant','public_card')),
    observed_at timestamptz NOT NULL,
    source_updated_at timestamptz,
    valid_until timestamptz NOT NULL,
    PRIMARY KEY (subject, source, field, value_hash),
    FOREIGN KEY (product_key, card_hash) REFERENCES catalog_cards (product_key, content_hash) ON DELETE CASCADE
);
CREATE INDEX catalog_enrichment_evidence_expiry ON catalog_enrichment_evidence (valid_until);
CREATE INDEX catalog_enrichment_evidence_card ON catalog_enrichment_evidence (product_key, card_hash);
