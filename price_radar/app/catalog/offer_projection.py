"""Проєкція публічної картки, запасу й відсутності для читачів каталогу."""

from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal

from asyncpg import Connection

from ..product_groups import product_group_fields
from ..providers.base import Offer, Stock


async def record_public_absence(conn: Connection, product_key: str, store_id: str, now: datetime) -> None:
    """Зберегти явний негатив провайдера, навіть якщо звичайної ціни ще немає."""
    # Як і запис публічної ціни, спершу заблокувати товар. Пізній старий
    # негатив не повертає запис, який вже зняло новіше спостереження.
    if not await conn.fetchval("SELECT true FROM products WHERE product_key = $1 FOR NO KEY UPDATE", product_key):
        return
    await conn.execute("""
        INSERT INTO catalog_offer_absences (product_key, store_id, observed_at)
        SELECT $1, $2, $3
        WHERE NOT EXISTS (
            SELECT FROM offers o WHERE o.product_key = $1 AND o.store_id = $2
                AND o.price_origin = 'public' AND o.seen_at > $3
        )
        ON CONFLICT (product_key, store_id) DO UPDATE SET observed_at = EXCLUDED.observed_at
        WHERE catalog_offer_absences.observed_at < EXCLUDED.observed_at
        """, product_key, store_id, now)


async def clear_public_absences(conn: Connection, offers: Sequence[Offer], now: datetime) -> None:
    """Нове публічне спостереження скасовує попередній негатив того самого магазину."""
    await conn.execute("""
        DELETE FROM catalog_offer_absences a
        USING unnest($1::text[], $2::text[]) AS seen(product_key, store_id)
        JOIN offers o USING (product_key, store_id)
        WHERE (a.product_key, a.store_id) = (seen.product_key, seen.store_id)
            AND a.observed_at < $3 AND o.price_origin = 'public' AND o.seen_at > a.observed_at
        """, [offer.product_key for offer in offers], [offer.store_id for offer in offers], now)


async def record_public_availability(
    conn: Connection, store_id: str, stocks: Mapping[str, tuple[Stock, Decimal | None]], started: datetime,
) -> None:
    if not stocks:
        return
    keys, values = zip(*stocks.items(), strict=True)
    stock, quantity = zip(*values, strict=True)
    await conn.execute("""
        INSERT INTO catalog_offer_availability (product_key, store_id, stock, stock_qty, observed_at)
        SELECT p.product_key, $1, v.stock, v.qty, $2
        FROM unnest($3::text[], $4::text[], $5::numeric[]) AS v(product_key, stock, qty)
        JOIN products p USING (product_key)
        ON CONFLICT (product_key, store_id) DO UPDATE SET
            stock = EXCLUDED.stock, stock_qty = EXCLUDED.stock_qty, observed_at = EXCLUDED.observed_at
        WHERE catalog_offer_availability.observed_at <= EXCLUDED.observed_at
        """, store_id, started, keys, stock, quantity)


async def remember_public_display_keys(conn: Connection, rows: Iterable[tuple[str, str, Offer]]) -> None:
    """Проєктувати чинний product_groups для публічної незмінної картки."""
    keys, cards, units, groups, families, titles = [], [], [], [], [], []
    seen = set()
    for product_key, card_hash, offer in rows:
        unit = offer.unit_price_unit or ''
        key = product_key, card_hash, unit
        if key not in seen:
            seen.add(key)
            group = product_group_fields(offer)
            keys.append(product_key)
            cards.append(card_hash)
            units.append(unit)
            groups.append(group['group_key'])
            families.append(group['family_key'] if group['family_title'] else None)
            titles.append(group['family_title'])
    if keys:
        await conn.execute("""
            INSERT INTO catalog_display_keys (product_key, card_hash, unit, group_key, display_family, family_title)
            SELECT * FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[])
            ON CONFLICT DO NOTHING
            """, keys, cards, units, groups, families, titles)


# owner_rows: публічні спостереження. Нова перевірка без кількості скасовує попередню кількість.
OBSERVED_ROWS_SQL = """
    SELECT r.*, greatest(r.not_found_since, a.observed_at) AS absence_at,
        CASE WHEN v.observed_at BETWEEN r.observed_at AND $1 THEN v.stock ELSE r.stock END AS current_stock,
        CASE WHEN v.observed_at BETWEEN r.observed_at AND $1 THEN v.stock_qty ELSE r.stock_qty END AS current_qty,
        v.observed_at AS stock_observed_at
    FROM owner_rows r
    LEFT JOIN catalog_offer_absences a ON (a.product_key,a.store_id) = (r.product_key,r.store_id)
    LEFT JOIN catalog_offer_availability v ON (v.product_key,v.store_id) = (r.product_key,r.store_id)
"""


WATCHED_PRODUCT_SQL = """
    EXISTS (
        SELECT FROM watch_products wp JOIN watches w ON w.id = wp.watch_id
        WHERE wp.product_key = o.product_key AND wp.role <> 'excluded' AND NOT w.dismissed
          AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
    )
"""


# $9 = перевірені магазини, включно з областю ціни.
ORDINARY_ROWS_SQL = f"""
    SELECT s.chain, o.store_id, o.product_key,
           CASE s.price_scope WHEN 'chain' THEN '*' ELSE o.store_id END AS scope_id,
           o.card_hash, to_jsonb(c) AS card, '{{}}'::text[] AS category_keys,
           'offers'::text AS source, o.seen_at AS observed_at,
           NULL::timestamptz AS published_at, NULL::timestamptz AS publication_until,
           o.not_found_since,
           coalesce(o.promotion_ends_at, (o.promo_until + 1)::timestamp AT TIME ZONE 'Europe/Kyiv') AS promo_ends_at,
           o.stock, o.stock_qty, o.price, o.old_price, o.unit_price, o.unit_price_unit,
           o.conditional_offer #>> '{{}}' AS conditional_offer, o.public_quantity, o.promo_from, o.promo_until,
           CASE WHEN p.review_mean IS NOT NULL AND p.review_count BETWEEN 1 AND 2147483647
                 AND p.review_observed_at IS NOT NULL
                 AND (p.title,p.brand,p.ean,p.size_value,p.size_unit)
                     IS NOT DISTINCT FROM (c.title,c.brand,c.ean,c.size_value,c.size_unit)
                 AND p.review_variant[1] = p.title_norm
                 AND p.review_variant[2] IS NOT DISTINCT FROM c.ean
                 AND p.review_variant[3]::numeric IS NOT DISTINCT FROM c.size_value
                 AND p.review_variant[4] IS NOT DISTINCT FROM c.size_unit
                 AND p.review_variant[5] IS NOT DISTINCT FROM c.pack_count::text
                THEN jsonb_build_object('mean', p.review_mean, 'count', p.review_count,
                         'source', s.chain, 'observed_at', p.review_observed_at) END AS review,
           NULL::jsonb AS evaluation, NULL::text AS verdict
    FROM jsonb_to_recordset($9::text::jsonb) AS s(chain text, store_id text, price_scope text)
    JOIN offers o USING (store_id)
    JOIN products p ON (p.product_key,p.chain) = (o.product_key,s.chain)
    JOIN catalog_cards c ON (c.product_key,c.content_hash) = (o.product_key,o.card_hash)
    WHERE o.price_origin = 'public'
      AND (o.seen_at > $1::timestamptz - interval '24 hours' OR {WATCHED_PRODUCT_SQL})
"""
