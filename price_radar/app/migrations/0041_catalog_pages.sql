-- Навіть A → B → A під тим самим Clock скасовує відповіді першого магазину.
CREATE SEQUENCE catalog_selection_sequence;
ALTER TABLE store_selection ADD COLUMN catalog_revision bigint NOT NULL DEFAULT nextval('catalog_selection_sequence');
CREATE FUNCTION fence_catalog_selection() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.catalog_revision := nextval('catalog_selection_sequence');
    RETURN NEW;
END;
$$;
CREATE TRIGGER catalog_selection_changed BEFORE UPDATE OF store_id ON store_selection
    FOR EACH ROW WHEN (OLD.store_id IS DISTINCT FROM NEW.store_id) EXECUTE FUNCTION fence_catalog_selection();

CREATE TABLE catalog_runs (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    chain text NOT NULL,
    store_id text NOT NULL,
    window_day date NOT NULL REFERENCES catalog_windows,
    selection_revision bigint NOT NULL,
    policy_revision bigint NOT NULL,
    registry_revision bigint NOT NULL,
    scope_hash text NOT NULL,
    restricted boolean NOT NULL,
    format_version integer NOT NULL,
    lease bigint NOT NULL DEFAULT 0,
    state text NOT NULL CHECK (state IN ('running', 'paused', 'incomplete', 'complete')),
    reason text,
    started_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL,
    finished_at timestamptz,
    retry_at timestamptz,
    cursor text,
    collected boolean NOT NULL DEFAULT false,
    total bigint,
    pages integer NOT NULL DEFAULT 0,
    received bigint NOT NULL DEFAULT 0,
    accepted bigint NOT NULL DEFAULT 0,
    excluded bigint NOT NULL DEFAULT 0,
    unselected bigint NOT NULL DEFAULT 0,
    unclassified bigint NOT NULL DEFAULT 0,
    missing bigint NOT NULL DEFAULT 0,
    invalid bigint NOT NULL DEFAULT 0,
    duplicate_count bigint NOT NULL DEFAULT 0,
    UNIQUE (chain, store_id, window_day, selection_revision, scope_hash, format_version)
);
CREATE INDEX catalog_last_run ON catalog_runs (chain, store_id, window_day DESC, id DESC);
CREATE INDEX catalog_active_run ON catalog_runs (chain, window_day) WHERE state IN ('running', 'paused');

CREATE TABLE catalog_pages (
    run_id bigint NOT NULL REFERENCES catalog_runs ON DELETE CASCADE,
    page integer NOT NULL,
    cursor_hash bytea NOT NULL,
    content_hash bytea NOT NULL,
    root text NOT NULL,
    received integer NOT NULL,
    root_total integer,
    root_done boolean NOT NULL,
    committed_at timestamptz NOT NULL,
    PRIMARY KEY (run_id, page),
    UNIQUE (run_id, cursor_hash),
    UNIQUE (run_id, root, content_hash)
);
CREATE INDEX catalog_root_progress ON catalog_pages (run_id, root, page DESC);

-- Тимчасові відбитки для перевірки меж між сторінками. Факти й SKU
-- відфільтрованих товарів не потрапляють ані до членств, ані до історії.
CREATE TABLE catalog_page_fingerprints (
    run_id bigint NOT NULL REFERENCES catalog_runs ON DELETE CASCADE,
    root text NOT NULL,
    fingerprint bytea NOT NULL,
    PRIMARY KEY (run_id, root, fingerprint)
);

CREATE FUNCTION release_catalog_fingerprints() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM catalog_page_fingerprints WHERE run_id = NEW.id;
    RETURN NULL;
END;
$$;
CREATE TRIGGER catalog_release_fingerprints AFTER UPDATE OF state ON catalog_runs
    FOR EACH ROW WHEN (NEW.state IN ('complete', 'incomplete') AND NEW.reason IS DISTINCT FROM 'superseded')
    EXECUTE FUNCTION release_catalog_fingerprints();

-- Немає картки, ціни чи ідентифікатора відкинутого товару. Для дозволених
-- товарів дублі між коренями не множать денних точок або знімків.
CREATE TABLE catalog_members (
    run_id bigint NOT NULL REFERENCES catalog_runs ON DELETE CASCADE,
    root text NOT NULL,
    product_key text NOT NULL,
    PRIMARY KEY (run_id, root, product_key)
);
CREATE TABLE catalog_snapshot (
    run_id bigint NOT NULL REFERENCES catalog_runs ON DELETE CASCADE,
    product_key text NOT NULL,
    card_hash text NOT NULL,
    scope_id text NOT NULL,
    category_keys text[] NOT NULL,
    price numeric NOT NULL CHECK (price > 0),
    old_price numeric,
    stock text NOT NULL CHECK (stock IN ('in_stock', 'running_out', 'unknown', 'out_of_stock')),
    stock_qty numeric,
    unit_price numeric,
    unit_price_unit text,
    conditional_offer text,
    public_quantity jsonb,
    promo_from date,
    promo_until date,
    promotion_ends_at timestamptz,
    observed_at timestamptz NOT NULL,
    review jsonb,
    fact_hash bytea NOT NULL,
    PRIMARY KEY (run_id, product_key),
    FOREIGN KEY (product_key, card_hash) REFERENCES catalog_cards (product_key, content_hash)
);
CREATE INDEX catalog_snapshot_card ON catalog_snapshot (product_key, card_hash);

-- Окремі контрольні точки аналізу та покажчик повного покоління.
ALTER TABLE catalog_runs
    ADD COLUMN analysis_generation bigint NOT NULL DEFAULT 0,
    ADD COLUMN analysis_day date,
    ADD COLUMN analysis_as_of timestamptz,
    ADD COLUMN analysis_threshold numeric,
    ADD COLUMN analysis_after text,
    ADD COLUMN analysis_ready boolean NOT NULL DEFAULT false,
    ADD COLUMN publication_skus bigint,
    ADD COLUMN publication_valid_prices bigint,
    ADD COLUMN quarantine_basis bigint REFERENCES catalog_runs (id),
    ADD COLUMN quarantined_at timestamptz;

CREATE INDEX catalog_snapshot_promos ON catalog_snapshot (run_id, product_key)
    WHERE old_price > price;

CREATE TABLE catalog_evaluations (
    run_id bigint NOT NULL,
    product_key text NOT NULL,
    generation bigint NOT NULL,
    evaluation jsonb NOT NULL,
    PRIMARY KEY (run_id, product_key),
    FOREIGN KEY (run_id, product_key) REFERENCES catalog_snapshot ON DELETE CASCADE
);

CREATE TABLE catalog_publications (
    chain text NOT NULL,
    store_id text NOT NULL,
    run_id bigint NOT NULL UNIQUE REFERENCES catalog_runs (id),
    PRIMARY KEY (chain, store_id)
);

CREATE INDEX catalog_publication_baseline
    ON catalog_runs (chain, store_id, scope_hash, format_version, window_day DESC, id DESC)
    WHERE state = 'complete';
CREATE INDEX catalog_quarantine_confirmation
    ON catalog_runs (quarantine_basis, window_day DESC, id DESC)
    WHERE state = 'incomplete' AND quarantine_basis IS NOT NULL;
