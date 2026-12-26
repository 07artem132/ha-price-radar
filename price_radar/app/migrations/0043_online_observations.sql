CREATE TABLE online_selection (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0 CHECK (revision >= 0),
    targets jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(targets) = 'array')
);
INSERT INTO online_selection DEFAULT VALUES;

-- Це підтвердження джерела, не offer стеження і не картка фізичного магазину.
CREATE TABLE online_observations (
    product_key text PRIMARY KEY,
    source text NOT NULL,
    native_category text,
    identity jsonb NOT NULL,
    facts jsonb NOT NULL,
    observed_at timestamptz NOT NULL,
    expires_at timestamptz NOT NULL,
    closed_at timestamptz,
    quarantined boolean NOT NULL DEFAULT false
);
CREATE INDEX online_observations_source ON online_observations (source, product_key);
CREATE INDEX online_observations_public_url ON online_observations (source, (facts->>'url'));
CREATE INDEX online_observations_gtin ON online_observations ((facts->>'gtin')) WHERE facts->>'gtin' IS NOT NULL;

CREATE TABLE online_target_observations (
    target_id text NOT NULL,
    product_key text NOT NULL REFERENCES online_observations ON DELETE CASCADE,
    PRIMARY KEY (target_id, product_key)
);
CREATE INDEX online_target_observations_product ON online_target_observations (product_key, target_id);

-- Одна атомарна публікація та контрольна точка на вибірку в межах вікна.
CREATE TABLE online_runs (
    window_day date NOT NULL,
    selection_revision bigint NOT NULL,
    policy_revision bigint NOT NULL,
    classification_version bigint NOT NULL,
    registry_revision bigint NOT NULL,
    target_id text NOT NULL,
    source text NOT NULL,
    finished_at timestamptz NOT NULL,
    status text NOT NULL,
    reason text,
    requests integer NOT NULL CHECK (requests >= 0),
    inspected integer NOT NULL CHECK (inspected >= 0),
    accepted integer NOT NULL CHECK (accepted >= 0),
    excluded integer NOT NULL CHECK (excluded >= 0),
    unselected integer NOT NULL CHECK (unselected >= 0),
    unclassified integer NOT NULL CHECK (unclassified >= 0),
    unresolved integer NOT NULL CHECK (unresolved >= 0),
    PRIMARY KEY (window_day, selection_revision, policy_revision, classification_version, registry_revision, target_id)
);
