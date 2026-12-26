CREATE TABLE catalog_cards (
    product_key text NOT NULL REFERENCES products (product_key) ON DELETE CASCADE,
    content_hash text NOT NULL,
    package_hash text NOT NULL,
    title text NOT NULL,
    brand text,
    ean text,
    size_value numeric,
    size_unit text CHECK (size_unit IN ('g', 'ml', 'pcs')),
    url text NOT NULL,
    image text,
    category text,
    sale_kind text NOT NULL CHECK (sale_kind IN ('piece', 'packaged', 'weighted', 'unknown')),
    pack_count integer CHECK (pack_count > 0),
    weighted boolean NOT NULL,
    explicit_package boolean,
    explicit_pack_count integer CHECK (explicit_pack_count > 0),
    PRIMARY KEY (product_key, content_hash)
);

CREATE FUNCTION reject_catalog_card_update() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'Catalog card versions cannot be updated';
END;
$$;

CREATE TRIGGER catalog_cards_immutable BEFORE UPDATE ON catalog_cards
    FOR EACH ROW EXECUTE FUNCTION reject_catalog_card_update();

CREATE FUNCTION remember_catalog_card(
    sku text, title text, brand text, ean text, size_value numeric, size_unit text,
    url text, image text, category text, sale_kind text, pack_count integer, weighted boolean,
    explicit_package boolean, explicit_pack_count integer
) RETURNS text LANGUAGE plpgsql AS $$
DECLARE
    packaging text := encode(sha256(convert_to(jsonb_build_array(
        trim_scale(size_value), size_unit, sale_kind, pack_count, weighted, explicit_package, explicit_pack_count
    )::text, 'UTF8')), 'hex');
    version text := encode(sha256(convert_to(jsonb_build_array(
        title, brand, ean, url, image, category, packaging
    )::text, 'UTF8')), 'hex');
BEGIN
    INSERT INTO catalog_cards (
        product_key, content_hash, package_hash, title, brand, ean, size_value, size_unit,
        url, image, category, sale_kind, pack_count, weighted, explicit_package, explicit_pack_count
    ) VALUES (
        sku, version, packaging, title, brand, ean, size_value, size_unit,
        url, image, category, sale_kind, pack_count, weighted, explicit_package, explicit_pack_count
    ) ON CONFLICT DO NOTHING;
    RETURN version;
END;
$$;

ALTER TABLE offers
    ADD COLUMN price_origin text NOT NULL DEFAULT 'unknown' CHECK (price_origin IN ('public', 'account', 'unknown')),
    ADD COLUMN card_hash text;

-- Денна історія не доводить походження конкретної поточної пропозиції. Розмір у
-- products може походити з іншої філії або пізнішого пошуку, тож його не переносимо.
UPDATE offers AS o SET card_hash = remember_catalog_card(
    o.product_key, p.title, p.brand, p.ean, NULL, NULL, p.url, p.image, p.category,
    o.sale_kind, o.pack_count, o.weighted, NULL, NULL
)
FROM products AS p WHERE p.product_key = o.product_key;

ALTER TABLE offers
    ALTER COLUMN card_hash SET NOT NULL,
    ADD CONSTRAINT offers_catalog_card_fk FOREIGN KEY (product_key, card_hash)
        REFERENCES catalog_cards (product_key, content_hash);
