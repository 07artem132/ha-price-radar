"""Об'єднання власників каталогу; фільтрація і keyset належать query_sql."""

from ..bootstrap_cards import ARCHIVE_CARDS_SQL
from .offer_projection import ORDINARY_ROWS_SQL
from .publication import PUBLICATION_ROWS_SQL


CANDIDATE_SQL = f"""
WITH terms AS (
    SELECT to_tsquery('simple', string_agg(quote_literal(t.lexeme) || ':*', ' & ')) AS needle
    FROM unnest(tsvector_to_array(to_tsvector('simple', $2::text::jsonb->>'text'))) AS t(lexeme)
), matched_cards AS MATERIALIZED (
    SELECT c.product_key, c.content_hash
    FROM catalog_cards c CROSS JOIN terms
    WHERE numnode(needle) > 0 AND
        to_tsvector('simple', coalesce(c.title, '') || ' ' || coalesce(c.brand, '') || ' ' || coalesce(c.ean, '')) @@ needle
), archive_rows AS (
    SELECT a.* FROM ({ARCHIVE_CARDS_SQL}) a
    WHERE $2::text::jsonb->>'text' = '' OR
          to_tsvector('simple', concat_ws(' ', a.search_text, a.card->>'brand')) @@ (SELECT needle FROM terms)
), search_keys AS (
    -- Збіг будь-якої версії потребує ВСІХ чинних версій SKU. Інакше старіша
    -- назва з каталогу або архіву може витіснити новішу, яка вже не збігається.
    SELECT product_key FROM matched_cards
    UNION ALL SELECT product_key FROM archive_rows
    UNION ALL
    -- Назву родини визначає вся група GTIN, не лише збіги пошуку.
    SELECT peer.product_key FROM matched_cards m
    JOIN catalog_display_keys hit ON (hit.product_key, hit.card_hash) = (m.product_key, m.content_hash)
    JOIN catalog_display_keys peer ON peer.group_key = hit.group_key
    WHERE hit.group_key LIKE 'gtin:%'
    UNION ALL
    -- Підтверджений варіант може бути прихованим за даними іншої картки D8.
    SELECT peer.product_key FROM matched_cards m
    JOIN catalog_food_projection hit ON (hit.product_key, hit.card_hash) = (m.product_key, m.content_hash)
    JOIN catalog_food_projection peer ON peer.variant_key = hit.variant_key
    WHERE $2::text::jsonb->'hidden' <> '[]'::jsonb
), owner_rows AS (
    SELECT chain, store_id, product_key, scope_id, card_hash, card, category_keys, source,
           observed_at, published_at, publication_until, not_found_since, promo_ends_at,
           stock, stock_qty, price, old_price, unit_price, unit_price_unit, conditional_offer,
           public_quantity, promo_from, promo_until, review, evaluation, verdict
    FROM ({ORDINARY_ROWS_SQL}) ordinary
    UNION ALL
    SELECT chain, store_id, product_key, scope_id, card_hash, card, category_keys, source,
           observed_at, published_at, publication_until, not_found_since, promo_ends_at,
           stock, stock_qty, price, old_price, unit_price, unit_price_unit, conditional_offer,
           public_quantity, promo_from, promo_until, review, evaluation, verdict
    FROM ({PUBLICATION_ROWS_SQL}) published
    WHERE $2::text::jsonb->>'text' = '' OR published.product_key IN (SELECT product_key FROM search_keys)
), evaluated AS (
    SELECT * FROM jsonb_to_recordset($10::text::jsonb) AS e(product_key text, store_id text,
        evaluation jsonb)
), classified AS (
    SELECT r.*, d.variant_key, d.family_key, d.field_states, d.resolved_attributes,
        l.group_key, l.family_title, l.display_family,
        CASE WHEN l.group_key LIKE 'gtin:%' THEN l.group_key
            ELSE 'sku:' || encode(sha256(convert_to(jsonb_build_array(r.product_key,r.card_hash)::text,'UTF8')), 'hex') END AS sku,
        ARRAY(SELECT DISTINCT k FROM unnest(r.category_keys || coalesce(d.category_keys, '{{}}') ||
            ARRAY[$11::text::jsonb->r.chain->>(r.card->>'category')]) k WHERE k IS NOT NULL ORDER BY k) AS categories,
        a.observed_at AS confirmed_absence,
        CASE WHEN v.observed_at BETWEEN r.observed_at AND $1 THEN v.stock END AS confirmed_stock,
        CASE WHEN v.observed_at BETWEEN r.observed_at AND $1 THEN v.stock_qty END AS confirmed_qty,
        v.observed_at AS stock_observed_at,
        CASE WHEN r.review IS NOT NULL THEN (r.review->>'observed_at')::timestamptz END AS review_at,
        e.evaluation AS ordinary_evaluation, m.product_key IS NOT NULL AS matched
    FROM owner_rows r
    LEFT JOIN catalog_food_projection d ON (d.product_key,d.card_hash) = (r.product_key,r.card_hash)
    LEFT JOIN catalog_display_keys l ON (l.product_key,l.card_hash,l.unit) =
        (r.product_key,r.card_hash,coalesce(r.unit_price_unit,''))
    LEFT JOIN catalog_offer_absences a ON (a.product_key,a.store_id) = (r.product_key,r.store_id)
    LEFT JOIN catalog_offer_availability v ON (v.product_key,v.store_id) = (r.product_key,r.store_id)
    LEFT JOIN evaluated e ON r.source = 'offers' AND (e.product_key,e.store_id) = (r.product_key,r.store_id)
    LEFT JOIN matched_cards m ON (m.product_key,m.content_hash) = (r.product_key,r.card_hash)
)
SELECT chain, store_id, product_key, coalesce(variant_key, sku) AS variant_key,
       coalesce(family_key, variant_key, min(display_family) OVER (PARTITION BY sku), sku) AS family_key,
       source, observed_at, published_at,
       greatest(not_found_since, confirmed_absence) AS not_found_since, promo_ends_at,
       coalesce(confirmed_stock, stock) AS stock, price, unit_price, unit_price_unit,
       coalesce(verdict, ordinary_evaluation->>'verdict') AS verdict, true AS public_evidence,
       true AS collection_visible, categories AS category_keys,
       coalesce(resolved_attributes, '{{}}'::jsonb) AS resolved_attributes,
       CASE WHEN source = 'catalog' AND ($12::text::jsonb->>'enrich')::boolean THEN
           card || jsonb_build_object('card_version', card_hash)
           ELSE card END AS card,
       CASE WHEN review_at <= $1 AND review_at + interval '720 hours' > $1 THEN review END AS review,
       least(publication_until, published_at + interval '36 hours') AS publication_until,
       coalesce(evaluation, ordinary_evaluation) AS evaluation, old_price, scope_id,
       CASE WHEN confirmed_stock IS NULL THEN stock_qty ELSE confirmed_qty END AS stock_qty,
       conditional_offer, public_quantity, promo_from, promo_until,
       coalesce(field_states, '{{}}'::jsonb) AS field_states, matched AS matches_text,
       review_at, stock_observed_at, group_key, family_title
FROM classified
UNION ALL
SELECT a.chain, a.store_id, a.product_key, a.variant_key, a.family_key, a.source, a.observed_at,
       a.published_at, a.not_found_since, a.promo_ends_at, a.stock, a.price, a.unit_price, a.unit_price_unit,
       a.verdict, a.public_evidence,
       a.collection_visible AND (NOT ($12::text::jsonb->>'restricted')::boolean OR (
           a.category_keys && ARRAY(SELECT jsonb_array_elements_text($12::text::jsonb->'allowed')) AND
           NOT (a.category_keys && ARRAY(SELECT jsonb_array_elements_text($12::text::jsonb->'blocked'))))),
       a.category_keys, a.resolved_attributes, a.card, a.review,
       NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, '{{}}'::jsonb,
       true, NULL, NULL, NULL, NULL
FROM archive_rows a
"""
