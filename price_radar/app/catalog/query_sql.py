"""Порт читання PostgreSQL v1, без залежності від фізичної схеми власників.

`candidate_sql` — статичний SELECT, bind-и власника $8+; його SELECT-поля:
- text NOT NULL: chain, store_id, product_key, variant_key, family_key, source
  ('offers', 'catalog', 'archive'), stock;
- timestamptz: observed_at NOT NULL, published_at (NOT NULL для catalog),
  not_found_since (лише підтверджений публічний негативний стан), promo_ends_at
  (nullable; підтверджене закінчення ціни з цього спостереження);
- numeric nullable: price, unit_price; text nullable: unit_price_unit, verdict;
- boolean NOT NULL: public_evidence, collection_visible (D13 для фонових джерел;
  true для звичайних offers); text[] NOT NULL: category_keys (підтверджені зв'язки);
- jsonb NOT NULL: resolved_attributes (лише відомі типізовані значення D8; невідомі,
  конфліктні й незастосовні відсутні), card (лише публічна незмінна версія картки);
- jsonb nullable: review ({mean:number, count:integer, source:text,
  observed_at:ISO timestamptz}, тільки підтверджений відгук точного variant_key).
- публічні DTO: publication_until, review_at, stock_observed_at, evaluation,
  old_price, scope_id, stock_qty, conditional_offer, public_quantity, promo_from,
  promo_until, field_states і matches_text (перевірка пошукового запиту власником),
  group_key, family_title (чинні старі ключі суміжних SKU дій).

Один рядок на (chain,store_id,product_key,source); лише вказане останнє повне
покоління на магазин, повтори коренів дедупліковані. Не відкидати відсутність,
NULL ціну чи пізніший NOT_FOUND за умовами ціни перед merge; неповну публікацію,
MCP/невідоме походження, імпортовану довідку та старий offers не підкладати замість
чинної пропозиції. Архівна картка не є станом ціни; надається явно як archive.
`variant_key` спільний лише за перевіреною ідентичністю, `family_key` стабільний;
для одиночного варіанта без родини передати його variant_key. Ключі курсора в
межах 1024 символів; незалежний варіант не належить до двох родин.

Описуємо лише SQL читання: контекст, джерельні дані й чинні описи D8 читаються
в одній транзакції. Приватні записи приєднуються безпосередньо за підтвердженим
власником у PostgreSQL і ніколи не матеріалізуються клієнтом цілком.
"""

from functools import lru_cache


@lru_cache(maxsize=16)
def page_sql(candidate_sql: str, *, priorities: bool) -> str:
    ordering = _PRIORITY_ORDER if priorities else _DEFAULT_ORDER
    return f"WITH input_rows AS ({candidate_sql}),\n" + _FILTER + ordering + _PAGE


# Спільний вибір для списку та точного читання: спочатку останнє свідчення,
# тільки потім — придатність ціни. Прострочення не відроджує дешевший старий запис.
RANKED_PRICES_SQL = """
candidates AS (
    SELECT DISTINCT ON (i.chain, i.store_id, i.product_key) i.*,
        max(i.not_found_since) FILTER (WHERE i.source <> 'archive' AND i.not_found_since <= c.now)
            OVER (PARTITION BY i.chain, i.store_id, i.product_key) AS latest_absence
    FROM eligible i CROSS JOIN config c
    WHERE i.observed_at <= c.now AND (i.source <> 'catalog' OR i.published_at <= c.now)
    ORDER BY i.chain, i.store_id, i.product_key, (i.source = 'archive'), i.observed_at DESC,
             CASE i.source WHEN 'offers' THEN 0 WHEN 'catalog' THEN 1 ELSE 2 END
), ranked_prices AS (
    SELECT i.*, LEAST(i.observed_at + interval '24 hours', i.promo_ends_at, i.publication_until) AS price_until,
        CASE
            WHEN i.source = 'archive' THEN 'archive'
            WHEN i.latest_absence >= i.observed_at THEN 'not_found'
            WHEN i.stock = 'out_of_stock' THEN 'out_of_stock'
            WHEN i.stock NOT IN ('in_stock', 'running_out') THEN 'unknown_stock'
            WHEN i.price IS NULL OR i.price <= 0 THEN 'missing_price'
            WHEN i.promo_ends_at <= c.now THEN 'promotion_ended'
            WHEN i.observed_at + interval '24 hours' <= c.now THEN 'stale_price'
            ELSE 'live'
        END AS visibility
    FROM candidates i CROSS JOIN config c
)
"""


_FILTER = """
config AS (
    SELECT $1::timestamptz AS now, p, $7::text AS owner,
           ARRAY(SELECT jsonb_array_elements_text(p->'hidden')) AS hidden_keys,
           CASE WHEN p->>'category' IS NOT NULL THEN
                ARRAY(SELECT jsonb_array_elements_text(p->'category')) END AS target_keys
    FROM (SELECT $2::text::jsonb AS p) AS request
), scope AS (
    SELECT loc->>0 AS chain, loc->>1 AS store_id
    FROM config CROSS JOIN LATERAL jsonb_array_elements(p->'locations') AS x(loc)
), scoped AS (
    SELECT i.* FROM input_rows i JOIN scope s USING (chain, store_id)
    WHERE i.public_evidence AND i.collection_visible
), hidden_evidence AS (
    SELECT DISTINCT i.variant_key, i.chain, i.product_key FROM scoped i CROSS JOIN config c
    WHERE cardinality(c.hidden_keys) > 0 AND i.category_keys && c.hidden_keys
        AND i.source <> 'archive' AND i.observed_at <= c.now
        AND (i.source <> 'catalog' OR (i.published_at <= c.now AND i.publication_until > c.now))
), eligible AS (
    SELECT i.* FROM scoped i CROSS JOIN config c
    WHERE (c.p->>'chain' IS NULL OR i.chain = c.p->>'chain')
        AND (i.source <> 'catalog' OR i.publication_until > c.now)
        AND (i.source <> 'archive' OR (c.p->>'include_archive')::boolean AND NOT EXISTS (
            SELECT 1 FROM scoped l
            WHERE (l.chain,l.product_key) = (i.chain,i.product_key) AND l.source <> 'archive'
              AND l.observed_at <= c.now
              AND (l.source <> 'catalog' OR (l.published_at <= c.now AND l.publication_until > c.now))))
), """ + RANKED_PRICES_SQL + """, selected AS (
    SELECT i.* FROM ranked_prices i CROSS JOIN config c
    WHERE NOT (i.category_keys && c.hidden_keys)
      AND NOT EXISTS (SELECT 1 FROM hidden_evidence h WHERE h.variant_key = i.variant_key)
      AND NOT EXISTS (SELECT 1 FROM hidden_evidence h WHERE (h.chain,h.product_key) = (i.chain,i.product_key))
      AND (c.target_keys IS NULL OR i.category_keys && c.target_keys)
      AND (c.p->>'text' = '' OR i.matches_text)
      AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(c.p->'filters') AS f(data)
          CROSS JOIN LATERAL (SELECT i.resolved_attributes -> (f.data->>'key') AS value) AS a
          WHERE (CASE
              WHEN f.data->>'type' IN ('integer', 'decimal') AND jsonb_typeof(a.value) = 'number' THEN
                  CASE f.data->>'op'
                      WHEN 'eq' THEN (a.value#>>'{}')::numeric = (f.data->>'value')::numeric
                      WHEN 'gte' THEN (a.value#>>'{}')::numeric >= (f.data->>'value')::numeric
                      WHEN 'lte' THEN (a.value#>>'{}')::numeric <= (f.data->>'value')::numeric
                  END
              WHEN f.data->>'type' = 'enum_set' AND jsonb_typeof(a.value) = 'array' THEN
                  a.value @> (f.data->'value') AND (f.data->>'op' = 'contains' OR (f.data->'value') @> a.value)
              WHEN f.data->>'type' IN ('boolean', 'enum', 'text') THEN a.value = f.data->'value'
          END) IS DISTINCT FROM true
      )
), deadlines AS (
    -- BEFORE stock/deal filters, ranking, keyset and LIMIT. The source projection
    -- must not pre-page: even an unseen candidate can alter the selection at expiry.
    SELECT min(moment) AS valid_until
    FROM (
        SELECT d.moment FROM selected i CROSS JOIN config c
        CROSS JOIN LATERAL (VALUES (i.publication_until), (i.review_at + interval '720 hours'),
            (CASE WHEN i.visibility = 'live' THEN i.price_until END),
            (CASE WHEN i.source = 'offers' AND i.evaluation IS NOT NULL
                THEN ((c.now AT TIME ZONE 'Europe/Kyiv')::date + 1)::timestamp AT TIME ZONE 'Europe/Kyiv' END)) AS d(moment)
        WHERE d.moment > c.now
        UNION ALL
        SELECT d.moment FROM eligible i CROSS JOIN config c
        CROSS JOIN LATERAL (VALUES (i.observed_at), (i.published_at), (i.not_found_since),
                                  (i.stock_observed_at), (i.review_at),
                                  (CASE WHEN i.source = 'offers' THEN i.observed_at + interval '24 hours' END)) AS d(moment)
        WHERE i.source <> 'archive' AND d.moment > c.now
        UNION ALL
        SELECT d.moment FROM scoped i CROSS JOIN config c
        CROSS JOIN LATERAL (VALUES (i.observed_at), (i.published_at), (i.publication_until)) AS d(moment)
        WHERE cardinality(c.hidden_keys) > 0 AND i.category_keys && c.hidden_keys
          AND i.source <> 'archive' AND d.moment > c.now
    ) transitions
), visible AS (
    SELECT i.*, CASE WHEN i.visibility = 'live' THEN
                        CASE WHEN i.stock = 'running_out' THEN 'in_stock' ELSE i.stock END
                     WHEN i.visibility = 'out_of_stock' THEN 'out_of_stock' ELSE 'unknown' END AS stock_filter
    FROM selected i CROSS JOIN config c
    WHERE (c.p->>'mode' NOT IN ('deals', 'recommendations') OR i.visibility = 'live')
      AND (CASE
          WHEN c.p->>'deal' = 'good' THEN i.visibility = 'live' AND i.verdict IN ('good', 'great')
          WHEN c.p->>'deal' = 'fake' THEN i.visibility = 'live' AND i.verdict = 'fake'
          WHEN c.p->>'mode' = 'deals' THEN i.visibility = 'live' AND i.verdict IN ('good', 'great', 'fake')
          ELSE true
      END)
), filtered AS (
    SELECT i.* FROM visible i CROSS JOIN config c
    WHERE c.p->>'stock' IS NULL OR i.stock_filter = c.p->>'stock'
), variants AS (
    SELECT variant_key, family_key, max(observed_at) AS observed_at
    FROM filtered GROUP BY variant_key, family_key
), baseline AS (
    SELECT v.*, max(v.observed_at) OVER family AS family_at, count(*) OVER family AS family_count,
           row_number() OVER (family ORDER BY v.observed_at DESC, v.variant_key COLLATE "C") AS position
    FROM variants v WINDOW family AS (PARTITION BY v.family_key)
),
"""

_DEFAULT_ORDER = """
ordered AS (
    SELECT b.*, b.position AS display_position, NULL::numeric AS score, 0 AS known_count,
        0 AS weight_total, 0 AS wp, 0 AS wc, 0 AS wr, 0 AS we,
        NULL::numeric AS price_points, NULL::numeric AS amount, NULL::text AS unit,
        NULL::text AS chain, NULL::text AS store_id, NULL::integer AS composition_points,
        NULL::integer AS composition, NULL::numeric AS points, NULL::jsonb AS review,
        NULL::integer AS experience_points, NULL::integer AS experience
    FROM baseline b
),
"""

_PRIORITY_ORDER = """
price_evidence AS (
    SELECT DISTINCT ON (f.variant_key) f.variant_key,
        min(f.unit_price_unit) OVER (PARTITION BY f.variant_key) AS low_unit,
        max(f.unit_price_unit) OVER (PARTITION BY f.variant_key) AS high_unit,
        f.unit_price AS amount, f.unit_price_unit AS unit, f.chain, f.store_id
    FROM filtered f CROSS JOIN config c
    WHERE (c.p->'weights'->>'price')::integer > 0
        AND f.visibility = 'live' AND f.unit_price > 0 AND f.unit_price_unit IN ('kg', 'l', 'pcs')
    ORDER BY f.variant_key, f.unit_price, f.chain COLLATE "C", f.store_id COLLATE "C", f.product_key COLLATE "C"
), latest_reviews AS (
    SELECT DISTINCT ON (f.variant_key, f.review->>'source') f.variant_key, f.review,
       (f.review->>'observed_at')::timestamptz AS stamp
    FROM filtered f CROSS JOIN config c
    WHERE (c.p->'weights'->>'public')::integer > 0 AND f.review IS NOT NULL
    ORDER BY f.variant_key, f.review->>'source', stamp DESC, (f.review->>'count')::integer DESC,
             (f.review->>'mean')::numeric DESC
), review_evidence AS (
    SELECT DISTINCT ON (variant_key) variant_key, review,
        75 + (review->>'count')::numeric / ((review->>'count')::numeric + 20)
          * (((review->>'mean')::numeric - 1) * 25 - 75) AS points
    FROM latest_reviews
    ORDER BY variant_key, (review->>'count')::integer DESC, stamp DESC, (review->>'source') COLLATE "C"
), evidence AS (
    SELECT b.*, price.amount, price.unit, price.chain, price.store_id, review.review, review.points,
        min(price.low_unit) OVER family AS family_low_unit, max(price.high_unit) OVER family AS family_high_unit,
        min(price.amount) OVER family AS family_min_price,
        CASE WHEN (c.p->'weights'->>'composition')::integer > 0 AND btrim(e.entry->>'ingredients') <> ''
             THEN (e.entry->>'composition')::integer END AS composition,
        CASE WHEN (c.p->'weights'->>'experience')::integer > 0 THEN (e.entry->>'experience')::integer END AS experience
    FROM baseline b CROSS JOIN config c
    LEFT JOIN price_evidence price USING (variant_key)
    LEFT JOIN review_evidence review USING (variant_key)
    LEFT JOIN product_personal_entries e ON c.owner IS NOT NULL AND e.ha_user_id = c.owner
          AND e.variant_key = b.variant_key AND ((c.p->'weights'->>'composition')::integer > 0
                                              OR (c.p->'weights'->>'experience')::integer > 0)
    WINDOW family AS (PARTITION BY b.family_key)
), signals AS (
    SELECT e.*,
        CASE WHEN e.family_low_unit = e.family_high_unit THEN 100 * e.family_min_price / e.amount END AS price_points,
        (e.composition - 1) * 25 AS composition_points, (e.experience - 1) * 25 AS experience_points
    FROM evidence e
), known AS (
    SELECT s.*, s.price_points IS NOT NULL OR s.points IS NOT NULL OR s.composition_points IS NOT NULL
                         OR s.experience_points IS NOT NULL AS known
    FROM signals s
), shared AS (
    SELECT k.*,
        count(*) FILTER (WHERE k.known) OVER family AS known_count,
        bool_and(k.price_points IS NOT NULL) FILTER (WHERE k.known) OVER family AS shared_price,
        bool_and(k.points IS NOT NULL) FILTER (WHERE k.known) OVER family AS shared_public,
        bool_and(k.composition_points IS NOT NULL) FILTER (WHERE k.known) OVER family AS shared_composition,
        bool_and(k.experience_points IS NOT NULL) FILTER (WHERE k.known) OVER family AS shared_experience
    FROM known k WINDOW family AS (PARTITION BY k.family_key)
), weights AS (
    SELECT s.*,
        CASE WHEN s.shared_price AND s.known_count >= 2 THEN (c.p->'weights'->>'price')::integer ELSE 0 END AS wp,
        CASE WHEN s.shared_public AND s.known_count >= 2 THEN (c.p->'weights'->>'public')::integer ELSE 0 END AS wr,
        CASE WHEN s.shared_composition AND s.known_count >= 2 THEN (c.p->'weights'->>'composition')::integer ELSE 0 END AS wc,
        CASE WHEN s.shared_experience AND s.known_count >= 2 THEN (c.p->'weights'->>'experience')::integer ELSE 0 END AS we
    FROM shared s CROSS JOIN config c
), scores AS (
    SELECT w.*, w.wp + w.wr + w.wc + w.we AS weight_total,
        CASE WHEN w.known THEN (coalesce(w.price_points * w.wp, 0) + coalesce(w.points * w.wr, 0)
                + coalesce(w.composition_points * w.wc, 0) + coalesce(w.experience_points * w.we, 0))
                / nullif(w.wp + w.wr + w.wc + w.we, 0) END AS score
    FROM weights w
), ranked AS (
    -- Preserve the slots of variants without sufficient data; ties use baseline order.
    SELECT s.variant_key, s.family_key,
        row_number() OVER (PARTITION BY s.family_key ORDER BY s.score DESC, s.position) AS placement,
        s.position
    FROM scores s WHERE s.score IS NOT NULL
), slots AS (
    SELECT family_key, position AS slot,
        row_number() OVER (PARTITION BY family_key ORDER BY position) AS placement FROM ranked
), ordered AS (
    SELECT s.*, coalesce(sl.slot, s.position) AS display_position
    FROM scores s LEFT JOIN ranked r USING (variant_key, family_key)
    LEFT JOIN slots sl ON sl.family_key = r.family_key AND sl.placement = r.placement
),
"""

_PAGE = """
page AS MATERIALIZED (
    SELECT o.* FROM ordered o
    WHERE $3::timestamptz IS NULL OR o.family_at < $3
      OR (o.family_at = $3 AND (o.family_key COLLATE "C", o.display_position, o.variant_key COLLATE "C")
                           > ($4::text COLLATE "C", $5::bigint, $6::text COLLATE "C"))
    ORDER BY o.family_at DESC, o.family_key COLLATE "C", o.display_position, o.variant_key COLLATE "C"
    LIMIT (SELECT (p->>'page_size')::integer + 1 FROM config)
), page_items AS (
    SELECT * FROM page
    ORDER BY family_at DESC, family_key COLLATE "C", display_position, variant_key COLLATE "C"
    LIMIT (SELECT (p->>'page_size')::integer FROM config)
), offers AS (
    SELECT f.variant_key, f.family_key, jsonb_agg(jsonb_build_object(
        'chain', f.chain, 'store_id', f.store_id, 'product_key', f.product_key,
        'source', f.source, 'observed_at', f.observed_at, 'published_at', f.published_at,
        'confirmed_absent_at', f.latest_absence,
        'status', f.visibility, 'stock', f.stock_filter, 'reported_stock', f.stock,
        'price', CASE WHEN f.visibility = 'live' THEN f.price END,
        'reference_price', CASE WHEN f.visibility NOT IN ('live', 'archive') THEN f.price END,
        'valid_until', CASE WHEN f.visibility = 'live' THEN f.price_until END,
        'unit_price', CASE WHEN f.visibility = 'live' THEN f.unit_price END,
        'unit_price_unit', CASE WHEN f.visibility = 'live' THEN f.unit_price_unit END,
        'verdict', CASE WHEN f.visibility = 'live' THEN f.verdict END,
        'evaluation', CASE WHEN f.visibility = 'live' THEN f.evaluation END,
        'discount', CASE WHEN f.visibility = 'live' AND f.evaluation IS NOT NULL THEN
            (f.evaluation - 'real_pct' - 'claimed_pct') || jsonb_build_object(
                'real_discount', f.evaluation->'real_pct', 'claimed_discount', f.evaluation->'claimed_pct') END,
        'old_price', CASE WHEN f.visibility = 'live' THEN f.old_price END,
        'stock_qty', CASE WHEN f.visibility = 'live' THEN f.stock_qty END,
        'scope_id', f.scope_id,
        'conditional_offer', CASE WHEN f.visibility = 'live' THEN f.conditional_offer END,
        'public_quantity', CASE WHEN f.visibility = 'live' THEN f.public_quantity END,
        'promo_from', CASE WHEN f.visibility = 'live' THEN f.promo_from END,
        'promo_until', CASE WHEN f.visibility = 'live' THEN f.promo_until END,
        'promotion_ends_at', CASE WHEN f.visibility = 'live' THEN f.promo_ends_at END,
        'category_keys', f.category_keys, 'attributes', f.resolved_attributes, 'field_states', f.field_states,
        'card', CASE WHEN f.scope_id IS NULL THEN f.card ELSE f.card || jsonb_build_object(
            'price_scope', CASE f.scope_id WHEN '*' THEN 'chain' ELSE 'store' END,
            'group_key', f.group_key, 'family_title', f.family_title) END,
        'review', f.review
    ) ORDER BY (f.visibility <> 'live'), CASE WHEN f.visibility = 'live' THEN f.price END,
        f.chain COLLATE "C", f.store_id COLLATE "C", f.product_key COLLATE "C") AS items
    FROM filtered f JOIN page_items i USING (variant_key, family_key)
    GROUP BY f.variant_key, f.family_key
)
SELECT (SELECT valid_until FROM deadlines) AS valid_until, (SELECT count(*) FROM variants) AS total,
       (SELECT count(*) FROM filtered) AS offer_total,
       (SELECT count(*) FROM page) > (c.p->>'page_size')::integer AS more,
       coalesce((SELECT jsonb_agg(jsonb_build_object(
           'variant_key', i.variant_key, 'family_key', i.family_key, 'offers', o.items,
           'personal', e.entry,
           'ranking', jsonb_build_object('score', i.score, 'known', i.known_count, 'total', i.family_count,
               'weight_total', i.weight_total, 'shared_weights', jsonb_build_object(
                   'price', i.wp, 'composition', i.wc, 'public', i.wr, 'experience', i.we),
               'signals', jsonb_strip_nulls(jsonb_build_object(
                   'price', CASE WHEN i.price_points IS NOT NULL THEN jsonb_build_object(
                       'points', i.price_points, 'amount', i.amount, 'unit', i.unit,
                       'chain', i.chain, 'store_id', i.store_id) END,
                   'composition', CASE WHEN i.composition_points IS NOT NULL THEN jsonb_build_object(
                       'points', i.composition_points, 'value', i.composition) END,
                   'public', CASE WHEN i.points IS NOT NULL THEN jsonb_build_object(
                       'points', i.points, 'value', i.review) END,
                   'experience', CASE WHEN i.experience_points IS NOT NULL THEN jsonb_build_object(
                       'points', i.experience_points, 'value', i.experience) END))),
           'page_key', jsonb_build_object('family_at', i.family_at, 'family_key', i.family_key,
                       'position', i.display_position, 'variant_key', i.variant_key)
       ) ORDER BY i.family_at DESC, i.family_key COLLATE "C", i.display_position, i.variant_key COLLATE "C")
       FROM page_items i JOIN offers o USING (variant_key, family_key)
       LEFT JOIN product_personal_entries e ON c.owner IS NOT NULL AND e.ha_user_id = c.owner
                           AND e.variant_key = i.variant_key), '[]'::jsonb) AS items
FROM config c
"""
