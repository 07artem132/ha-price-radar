"""Картка B як окремий кандидат каталогу, без доказу ціни чи наявності."""

# Контекст locations визначив довірений власник запиту. Для мережевої картки
# потрібна одна стабільна локація; міняти D13 слід у спільному шарі кандидатів.
ARCHIVE_CARDS_SQL = """
    SELECT a.chain, targets.store_id, a.product_key,
           a.product_key AS variant_key, a.product_key AS family_key,
           'archive'::text AS source, concat_ws(' ', a.card->>'title', a.card->>'ean') AS search_text,
           'unknown'::text AS stock, a.observed_at, NULL::timestamptz AS published_at,
           NULL::timestamptz AS not_found_since, NULL::timestamptz AS promo_ends_at,
           NULL::numeric AS price, NULL::numeric AS unit_price, NULL::text AS unit_price_unit,
           NULL::text AS verdict, true AS public_evidence, true AS collection_visible,
           array_remove(ARRAY[a.category_key], NULL) AS category_keys,
           '{}'::jsonb AS resolved_attributes, a.card, NULL::jsonb AS review
    FROM bootstrap_cards a
    JOIN (
        SELECT loc->>0 AS chain, min((loc->>1) COLLATE "C") AS store_id
        FROM jsonb_array_elements($2::text::jsonb->'locations') AS items(loc)
        GROUP BY loc->>0
    ) targets USING (chain)
    WHERE ($2::text::jsonb->>'include_archive')::boolean
"""
