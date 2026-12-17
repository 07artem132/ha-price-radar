CREATE TABLE price_targets (
    id uuid PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 1 CHECK (revision > 0),
    epoch bigint NOT NULL DEFAULT 1 CHECK (epoch > 0),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    enabled boolean NOT NULL,
    threshold_cents integer NOT NULL CHECK (threshold_cents BETWEEN 1 AND 99999999),
    definition jsonb NOT NULL,
    last_complete_above boolean,
    crossing_seq bigint NOT NULL DEFAULT 0 CHECK (crossing_seq >= 0),
    crossed_at timestamptz,
    evaluation jsonb,
    last_complete jsonb,
    valid_until timestamptz,
    observed_at timestamptz
);

CREATE FUNCTION invalidate_price_targets(chains text[] DEFAULT NULL, store_ids text[] DEFAULT NULL)
RETURNS void LANGUAGE sql AS $$
    UPDATE price_targets t SET epoch = epoch + 1, last_complete_above = NULL,
        crossing_seq = 0, crossed_at = NULL, evaluation = NULL, last_complete = NULL,
        valid_until = NULL, observed_at = NULL
    WHERE chains IS NULL OR EXISTS (
        SELECT FROM jsonb_to_recordset(t.definition->'stores') s(chain text, store_id text)
        JOIN unnest(chains, store_ids) changed(chain, store_id)
          ON changed.chain = s.chain AND (changed.store_id IS NULL OR changed.store_id = s.store_id)
    );
$$;

CREATE FUNCTION price_target_policy_changed() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    changed_key text := COALESCE(NEW.key, OLD.key);
    changed_chains text[];
BEGIN
    IF changed_key = 'policy.price_targets_enabled'
        AND COALESCE(OLD.value, 'false'::jsonb) IS DISTINCT FROM COALESCE(NEW.value, 'false'::jsonb) THEN
        PERFORM invalidate_price_targets();
    ELSIF changed_key = 'discovery' AND COALESCE(OLD.value->'chains', '[]'::jsonb)
        IS DISTINCT FROM COALESCE(NEW.value->'chains', '[]'::jsonb) THEN
        SELECT ARRAY(SELECT chain FROM store_selection
            WHERE (COALESCE(jsonb_array_length(OLD.value->'chains'), 0) = 0 OR OLD.value->'chains' ? chain)
               IS DISTINCT FROM
                  (COALESCE(jsonb_array_length(NEW.value->'chains'), 0) = 0 OR NEW.value->'chains' ? chain))
        INTO changed_chains;
        IF cardinality(changed_chains) > 0 THEN
            PERFORM invalidate_price_targets(changed_chains);
        END IF;
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER price_target_policy_changed AFTER INSERT OR UPDATE OR DELETE ON settings
    FOR EACH ROW EXECUTE FUNCTION price_target_policy_changed();

CREATE FUNCTION price_target_selection_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.store_id IS DISTINCT FROM NEW.store_id THEN
        PERFORM invalidate_price_targets(
            ARRAY[OLD.chain, NEW.chain], ARRAY[OLD.store_id, NEW.store_id]);
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER price_target_selection_changed AFTER INSERT OR UPDATE OF store_id OR DELETE ON store_selection
    FOR EACH ROW EXECUTE FUNCTION price_target_selection_changed();

CREATE FUNCTION price_target_catalogue_changed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (OLD.gone_at IS NULL) IS DISTINCT FROM (NEW.gone_at IS NULL) THEN
        PERFORM invalidate_price_targets(ARRAY[NEW.chain], ARRAY[NEW.store_id]);
    END IF;
    RETURN NULL;
END;
$$;

CREATE TRIGGER price_target_catalogue_changed AFTER UPDATE OF gone_at ON stores
    FOR EACH ROW EXECUTE FUNCTION price_target_catalogue_changed();
