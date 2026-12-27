CREATE TABLE reference_collection (
    source text PRIMARY KEY,
    state text NOT NULL DEFAULT 'ok' CHECK (state IN ('ok', 'paused', 'error')),
    last_run timestamptz,
    reason text,
    diagnostics jsonb NOT NULL DEFAULT '{}',
    indexed_at timestamptz,
    index_scope text,
    invalid_index_day date,
    invalid_index_scope text,
    budget_day date,
    requests integer NOT NULL DEFAULT 0 CHECK (requests BETWEEN 0 AND 300)
);

ALTER TABLE reference_index
    ADD COLUMN graph_day date,
    ADD COLUMN backfill_months date[] NOT NULL DEFAULT '{}';

-- Зміна представника мережі не дає новому GTIN ціни попереднього товару.
-- Спостереження зв'язку зберігається навіть після вилучення картки з пошуку.
CREATE TABLE reference_minfin_bindings (
    page_url text NOT NULL,
    chain text NOT NULL,
    gtin text NOT NULL,
    verified_from date,
    PRIMARY KEY (page_url, chain)
);
