ALTER TABLE price_targets ADD COLUMN coverage jsonb NOT NULL DEFAULT '{}'::jsonb;

CREATE FUNCTION reset_price_target_coverage() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.coverage := '{}'::jsonb;
    RETURN NEW;
END;
$$;

CREATE TRIGGER reset_price_target_coverage BEFORE UPDATE OF epoch ON price_targets
    FOR EACH ROW WHEN (OLD.epoch IS DISTINCT FROM NEW.epoch) EXECUTE FUNCTION reset_price_target_coverage();
