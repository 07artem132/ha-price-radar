-- Початкові контракти 1.7 — нова версія, а не редагування активного опису.
DO $$
DECLARE
    previous bigint;
    next_version bigint;
    old_revision bigint;
    at_time timestamptz := statement_timestamp();
    explanation text := 'Початкові контракти молока, сирів і ковбаси';
BEGIN
    SELECT active_version, revision INTO STRICT previous, old_revision FROM catalog_registry_state WHERE singleton FOR UPDATE;
    INSERT INTO catalog_registry_versions (base_revision, author, reason, created_at)
        VALUES (old_revision, 'system', explanation, at_time) RETURNING version INTO next_version;
    INSERT INTO catalog_registry_categories
        SELECT next_version, key, position, title, parent FROM catalog_registry_categories WHERE version = previous;
    INSERT INTO catalog_registry_fields
        SELECT next_version, key, category, title, kind, unit, basis, multiple, minimum, maximum, filters, matching_role, handler
        FROM catalog_registry_fields WHERE version = previous;
    INSERT INTO catalog_registry_values
        SELECT next_version, field, key, title FROM catalog_registry_values WHERE version = previous;
    INSERT INTO catalog_registry_labels (version, field, value_key, locale, title)
        SELECT next_version, field, value_key, locale, title FROM catalog_registry_labels WHERE version = previous;

    WITH descriptors(key, category, title, kind, unit, basis, minimum, maximum, role, dictionary) AS (VALUES
        ('milk_species', 'milk', 'Вид сировини', 'enum', NULL, NULL, NULL, NULL, 'essential',
            '{"cow":"Коров’яче","goat":"Козяче","sheep":"Овече","buffalo":"Буйволине","mixed":"Суміш"}'),
        ('milk_processing', 'milk', 'Обробка молока', 'enum', NULL, NULL, NULL, NULL, 'essential',
            '{"raw":"Сире","pasteurized":"Пастеризоване","uht":"Ультрапастеризоване","sterilized":"Стерилізоване","baked":"Пряжене"}'),
        ('milk_fat_pct', 'milk', 'Жирність', 'decimal', 'percent', 'product', 0, 100, 'essential', NULL),
        ('milk_lactose', 'milk', 'Лактоза', 'enum', NULL, NULL, NULL, NULL, 'essential',
            '{"free":"Без лактози","contains":"Містить лактозу","reduced":"Знижений вміст лактози"}'),
        ('milk_gtin', 'milk', 'GTIN одиниці продажу', 'text', NULL, NULL, NULL, NULL, 'none', NULL),
        ('cheese_kind', 'cheese', 'Вид сиру', 'enum', NULL, NULL, NULL, NULL, 'essential',
            '{"hard":"Твердий","semi_hard":"Напівтвердий","brined":"Розсільний","cream":"Крем-сир","cottage":"Кисломолочний","processed":"Плавлений","soft":"М’який","other":"Інший"}'),
        ('cheese_milk', 'cheese', 'Види молока', 'enum_set', NULL, NULL, NULL, NULL, 'essential',
            '{"cow":"Коров’яче","goat":"Козяче","sheep":"Овече","buffalo":"Буйволине"}'),
        ('cheese_aging_days', 'cheese', 'Тривалість визрівання', 'integer', 'days', NULL, 0, NULL, 'essential', NULL),
        ('cheese_fat_product_pct', 'cheese', 'Жирність у продукті', 'decimal', 'percent', 'product', 0, 100, 'none', NULL),
        ('cheese_fat_dry_pct', 'cheese', 'Жирність у сухій речовині', 'decimal', 'percent', 'dry_matter', 0, 100, 'none', NULL),
        ('cheese_fat_unbased_pct', 'cheese', 'Жирність без зазначення основи', 'decimal', 'percent', NULL, 0, 100, 'none', NULL),
        ('cheese_gtin', 'cheese', 'GTIN одиниці продажу', 'text', NULL, NULL, NULL, NULL, 'none', NULL),
        ('sausage_kind', 'sausage', 'Вид ковбаси', 'enum', NULL, NULL, NULL, NULL, 'essential',
            '{"sausage":"Ковбаса","salami":"Салямі","frankfurter":"Сосиски","small_sausage":"Сардельки","other":"Інший"}'),
        ('sausage_processing', 'sausage', 'Обробка ковбаси', 'enum', NULL, NULL, NULL, NULL, 'essential',
            '{"cooked":"Варена","cooked_smoked":"Варено-копчена","semi_smoked":"Напівкопчена","raw_smoked":"Сирокопчена","dry_cured":"Сиров’ялена"}'),
        ('sausage_meat', 'sausage', 'Види м’яса', 'enum_set', NULL, NULL, NULL, NULL, 'essential',
            '{"pork":"Свинина","beef":"Яловичина","chicken":"Курятина","turkey":"Індичка","duck":"Качатина","lamb":"Баранина"}'),
        ('sausage_sliced', 'sausage', 'Нарізана', 'boolean', NULL, NULL, NULL, NULL, 'essential', NULL),
        ('sausage_weighted', 'sausage', 'Продаж на вагу', 'boolean', NULL, NULL, NULL, NULL, 'essential', NULL),
        ('sausage_gtin', 'sausage', 'GTIN одиниці продажу', 'text', NULL, NULL, NULL, NULL, 'none', NULL)
    ), added AS (
        INSERT INTO catalog_registry_fields
        SELECT next_version, d.key, d.category, d.title, d.kind, d.unit, d.basis, d.kind = 'enum_set',
            d.minimum, d.maximum,
            CASE WHEN d.kind IN ('decimal', 'integer') AND d.key <> 'cheese_fat_unbased_pct' THEN ARRAY['equals', 'range']
                 WHEN d.kind IN ('enum', 'boolean') THEN ARRAY['equals']
                 WHEN d.kind = 'enum_set' THEN ARRAY['contains'] ELSE ARRAY[]::text[] END,
            d.role, 'typed'
        FROM descriptors d JOIN catalog_registry_categories c ON c.version = next_version AND c.key = d.category
        ON CONFLICT DO NOTHING RETURNING key
    )
    INSERT INTO catalog_registry_values
    SELECT next_version, d.key, v.key, v.value FROM added JOIN descriptors d USING (key),
        LATERAL jsonb_each_text(d.dictionary::jsonb) v;

    INSERT INTO catalog_registry_seals VALUES (next_version);
    WITH RECURSIVE ancestry(category, ancestor) AS (
        SELECT key, key FROM catalog_registry_categories WHERE version = next_version
        UNION ALL
        SELECT a.category, c.parent FROM ancestry a
        JOIN catalog_registry_categories c ON c.version = next_version AND c.key = a.ancestor
        WHERE c.parent IS NOT NULL
    )
    INSERT INTO catalog_registry_projected_fields
    SELECT next_version, a.category, f.key FROM ancestry a
    JOIN catalog_registry_fields f ON f.version = next_version AND f.category = a.ancestor;
    INSERT INTO catalog_registry_projections VALUES (next_version, previous);
    UPDATE catalog_registry_state SET active_version = next_version, revision = revision + 1,
        draft_revision = draft_revision + 1, draft_version = NULL WHERE singleton;
    INSERT INTO catalog_registry_audit (action, revision, version, author, reason, at)
        VALUES ('activate', old_revision + 1, next_version, 'system', explanation, at_time);
END;
$$;

CREATE TABLE catalog_food_heads (
    product_key text NOT NULL,
    card_hash text NOT NULL,
    registry_version bigint NOT NULL,
    category text NOT NULL,
    revision bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (product_key, card_hash, registry_version),
    FOREIGN KEY (product_key, card_hash) REFERENCES catalog_cards ON DELETE CASCADE,
    FOREIGN KEY (registry_version, category) REFERENCES catalog_registry_categories (version, key)
);

-- Похідні знімки видимого стану: типізовані докази нижче є джерелом істини.
CREATE TABLE catalog_food_revisions (
    product_key text NOT NULL,
    card_hash text NOT NULL,
    registry_version bigint NOT NULL,
    revision bigint NOT NULL CHECK (revision > 0),
    published_at timestamptz NOT NULL,
    variant_key text NOT NULL,
    family_key text NOT NULL,
    resolved_attributes jsonb NOT NULL,
    field_states jsonb NOT NULL,
    PRIMARY KEY (product_key, card_hash, registry_version, revision),
    FOREIGN KEY (product_key, card_hash, registry_version) REFERENCES catalog_food_heads ON DELETE CASCADE
);

CREATE TRIGGER catalog_food_revisions_immutable BEFORE UPDATE ON catalog_food_revisions
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_card_update();

CREATE TABLE catalog_food_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    product_key text NOT NULL,
    card_hash text NOT NULL,
    registry_version bigint NOT NULL,
    revision bigint NOT NULL,
    field text NOT NULL,
    action text NOT NULL CHECK (action IN ('evidence', 'confirm', 'revoke')),
    state text CHECK (state IN ('value', 'not_applicable')),
    value_bool boolean,
    value_number numeric,
    value_text text,
    value_set text[],
    raw text,
    source text NOT NULL CHECK (source IN ('title', 'structured', 'label', 'editor')),
    locator text,
    observed_at timestamptz NOT NULL,
    parser_version integer,
    editor text,
    reason text,
    retracted_id bigint REFERENCES catalog_food_events ON DELETE CASCADE,
    evidence_key text,
    FOREIGN KEY (registry_version, field) REFERENCES catalog_registry_fields (version, key),
    FOREIGN KEY (product_key, card_hash, registry_version, revision)
        REFERENCES catalog_food_revisions DEFERRABLE INITIALLY DEFERRED,
    FOREIGN KEY (product_key, card_hash, registry_version) REFERENCES catalog_food_heads ON DELETE CASCADE,
    CHECK (num_nonnulls(value_bool, value_number, value_text, value_set) = CASE WHEN state = 'value' THEN 1 ELSE 0 END),
    CHECK ((action = 'evidence' AND state IS NOT NULL AND source <> 'editor' AND parser_version IS NOT NULL
                AND evidence_key IS NOT NULL AND editor IS NULL AND reason IS NULL AND retracted_id IS NULL)
        OR (action = 'confirm' AND state IS NOT NULL AND source = 'editor' AND parser_version IS NULL
                AND evidence_key IS NULL AND editor IS NOT NULL AND reason IS NOT NULL AND retracted_id IS NULL)
        OR (action = 'revoke' AND state IS NULL AND source = 'editor' AND parser_version IS NULL
                AND evidence_key IS NULL AND editor IS NOT NULL AND reason IS NOT NULL AND retracted_id IS NOT NULL))
);

CREATE UNIQUE INDEX catalog_food_evidence_dedup
    ON catalog_food_events (product_key, card_hash, registry_version, evidence_key) WHERE evidence_key IS NOT NULL;
CREATE UNIQUE INDEX catalog_food_revocations ON catalog_food_events (retracted_id) WHERE retracted_id IS NOT NULL;
CREATE INDEX catalog_food_events_history ON catalog_food_events (product_key, card_hash, registry_version, revision);
CREATE TRIGGER catalog_food_events_immutable BEFORE UPDATE ON catalog_food_events
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_card_update();

CREATE TABLE catalog_food_clock (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    revision bigint NOT NULL DEFAULT 0
);
INSERT INTO catalog_food_clock DEFAULT VALUES;

CREATE VIEW catalog_food_projection AS
SELECT r.*, h.category, ARRAY[h.category] AS category_keys
FROM catalog_food_revisions r
JOIN catalog_food_heads h USING (product_key, card_hash, registry_version, revision)
JOIN catalog_registry_state s ON s.singleton AND s.active_version = h.registry_version;
