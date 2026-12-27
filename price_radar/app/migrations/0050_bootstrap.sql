CREATE TABLE bootstrap_state (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    enabled boolean NOT NULL DEFAULT false,
    priority_days integer NOT NULL DEFAULT 90 CHECK (priority_days BETWEEN 1 AND 3660),
    since_day date,
    state text NOT NULL DEFAULT 'waiting',
    reason text DEFAULT 'choice_pending',
    checked_at timestamptz,
    advertised jsonb,
    head_revision bigint,
    head_sha256 text,
    applied_scope text,
    applied_revision bigint,
    applied_sha256 text,
    cards_revision bigint NOT NULL DEFAULT 0
);
INSERT INTO bootstrap_state DEFAULT VALUES;

CREATE TABLE bootstrap_parts (
    scope_hash text NOT NULL,
    sha256 text NOT NULL,
    kind text NOT NULL,
    period text NOT NULL,
    received_bytes bigint NOT NULL,
    accepted bigint NOT NULL,
    excluded bigint NOT NULL,
    unselected bigint NOT NULL,
    unclassified bigint NOT NULL,
    expired bigint NOT NULL,
    conflicts bigint NOT NULL,
    PRIMARY KEY (scope_hash, sha256)
);

CREATE TABLE bootstrap_dictionary (
    taxonomy_version text PRIMARY KEY,
    categories jsonb NOT NULL
);

CREATE TABLE bootstrap_cards (
    product_key text PRIMARY KEY,
    chain text NOT NULL,
    card jsonb NOT NULL,
    category_key text,
    observed_at timestamptz NOT NULL
);
CREATE INDEX bootstrap_cards_chain ON bootstrap_cards (chain, product_key);

CREATE TABLE bootstrap_card_parts (
    scope_hash text NOT NULL,
    sha256 text NOT NULL,
    product_key text NOT NULL,
    category_key text,
    PRIMARY KEY (scope_hash, sha256, product_key)
);

-- Аналоги та статистичні ряди не входять у власну або варіантну довідкову історію.
CREATE TABLE bootstrap_auxiliary (
    source text NOT NULL,
    fact_key text[] NOT NULL,
    revision bigint NOT NULL,
    entry jsonb NOT NULL,
    PRIMARY KEY (source, fact_key)
);
