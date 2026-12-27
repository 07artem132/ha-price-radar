-- Ці ревізії читаються разом з власниками в repeatable read. UPDATE, DELETE і
-- повторний запис того самого timestamp не можуть залишити курсор чинним.
CREATE TABLE catalog_query_revisions (
    domain text PRIMARY KEY,
    revision bigint NOT NULL DEFAULT 0
);
INSERT INTO catalog_query_revisions(domain) VALUES
    ('offers'), ('availability'), ('generation'), ('watch'), ('reviews'), ('identity');

CREATE FUNCTION bump_catalog_query_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE catalog_query_revisions SET revision = revision + 1 WHERE domain = TG_ARGV[0];
    RETURN NULL;
END;
$$;

CREATE TRIGGER catalog_query_public_absence AFTER INSERT OR UPDATE OR DELETE ON catalog_offer_absences
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('availability');
CREATE TABLE catalog_offer_availability (
    product_key text NOT NULL REFERENCES products(product_key) ON DELETE CASCADE,
    store_id text NOT NULL,
    observed_at timestamptz NOT NULL,
    stock text NOT NULL,
    stock_qty numeric,
    PRIMARY KEY (product_key, store_id)
);
CREATE TRIGGER catalog_query_public_stock AFTER INSERT OR UPDATE OR DELETE ON catalog_offer_availability
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('availability');

CREATE TRIGGER catalog_query_offers AFTER INSERT OR UPDATE OR DELETE ON offers
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('offers');
CREATE TRIGGER catalog_query_generation AFTER INSERT OR UPDATE OR DELETE ON catalog_publications
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('generation');
CREATE TRIGGER catalog_query_watches AFTER INSERT OR UPDATE OF dismissed OR DELETE ON watches
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('watch');
CREATE TRIGGER catalog_query_watch_sources AFTER INSERT OR UPDATE OR DELETE ON watch_sources
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('watch');
CREATE TRIGGER catalog_query_watch_products AFTER INSERT OR UPDATE OR DELETE ON watch_products
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('watch');
CREATE TRIGGER catalog_query_reviews AFTER UPDATE OF review_mean, review_count, review_observed_at, review_variant ON products
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_query_revision('reviews');

CREATE TABLE catalog_display_keys (
    product_key text NOT NULL,
    card_hash text NOT NULL,
    unit text NOT NULL,
    group_key text NOT NULL,
    display_family text,
    family_title text,
    PRIMARY KEY (product_key, card_hash, unit),
    FOREIGN KEY (product_key, card_hash) REFERENCES catalog_cards(product_key, content_hash) ON DELETE CASCADE
);

CREATE FUNCTION bump_catalog_display_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT FROM catalog_display_delta) THEN
        UPDATE catalog_query_revisions SET revision = revision + 1 WHERE domain = 'identity';
    END IF;
    RETURN NULL;
END;
$$;
CREATE TRIGGER catalog_query_display_identity AFTER INSERT ON catalog_display_keys
    REFERENCING NEW TABLE AS catalog_display_delta
    FOR EACH STATEMENT EXECUTE FUNCTION bump_catalog_display_identity();

CREATE INDEX catalog_query_card_text ON catalog_cards USING gin
    (to_tsvector('simple', coalesce(title, '') || ' ' || coalesce(brand, '') || ' ' || coalesce(ean, '')));
CREATE INDEX catalog_query_public_offers_by_store ON offers(store_id, product_key) WHERE price_origin = 'public';
