"""Посторінковий огляд чеків і повторюваних покупок без реквізитів чека."""

from datetime import date, timedelta
from typing import TYPE_CHECKING

from .catalog.taxonomy import category_for
from .catalog_registry import active_catalog_tree

if TYPE_CHECKING:
    from .db import Database

_DAYS = 90
_PAGE_SIZE = 10
_TOP_SIZE = 10

_PAGE = """
    WITH receipt_days AS (
        SELECT receipt_id, max(day) AS day
        FROM purchases WHERE day BETWEEN $1 AND $2 GROUP BY receipt_id
    ), page AS (
        SELECT d.receipt_id, d.day, r.imported_at,
               CASE WHEN r.source IN ('checkbox', 'account:silpo') THEN r.source ELSE 'text' END AS source
        FROM receipt_days d JOIN receipts r ON r.id = d.receipt_id
        ORDER BY d.day DESC, r.imported_at DESC, d.receipt_id
        LIMIT $4 OFFSET $3
    ), details AS (
        SELECT page.receipt_id, page.day, page.imported_at, page.source, sum(p.total) AS total,
               jsonb_agg(jsonb_build_object('title', p.title, 'qty', p.qty,
                                           'price', p.price, 'total', p.total) ORDER BY p.line_no) AS items
        FROM page JOIN purchases p USING (receipt_id)
        WHERE p.day BETWEEN $1 AND $2
        GROUP BY page.receipt_id, page.day, page.imported_at, page.source
    )
    SELECT (SELECT count(*) FROM receipt_days) AS count,
           COALESCE(jsonb_agg(jsonb_build_object('day', day, 'source', source, 'items', items, 'total', total)
                              ORDER BY day DESC, imported_at DESC, receipt_id), '[]'::jsonb) AS receipts
    FROM details
"""

# SKU з чека має перевагу над локальним ключем, навіть якщо його ще немає в каталозі.
_PURCHASED = """
    SELECT p.receipt_id, p.title, COALESCE(r.chain || ':' || p.chain_product_id, p.product_key) AS product_key
    FROM purchases p JOIN receipts r ON r.id = p.receipt_id
    WHERE p.day BETWEEN $1 AND $2 AND p.qty > 0 AND p.price > 0 AND p.total > 0
"""

_PRODUCTS = f"""
    WITH purchased AS ({_PURCHASED}), named AS (
        SELECT *, CASE WHEN product_key IS NULL
                       THEN lower(btrim(regexp_replace(title, '[[:space:]]+', ' ', 'g'))) COLLATE "C"
                  END AS full_title
        FROM purchased
    )
    SELECT min(title COLLATE "C") AS title, count(DISTINCT receipt_id) AS count
    FROM named
    GROUP BY product_key, full_title
    HAVING count(DISTINCT receipt_id) >= 2
    ORDER BY count DESC, title, product_key COLLATE "C", full_title
    LIMIT $3
"""

_CATEGORIZED = f"""
    SELECT bought.receipt_id, card.chain, card.category AS native
    FROM ({_PURCHASED}) bought JOIN products card USING (product_key)
    WHERE card.category IS NOT NULL
"""

_NATIVE_CATEGORIES = f"SELECT DISTINCT chain, native FROM ({_CATEGORIZED}) categorized"
_CATEGORIES = f"""
    SELECT mapped.key, mapped.title, count(DISTINCT bought.receipt_id) AS count
    FROM ({_CATEGORIZED}) bought
    JOIN jsonb_to_recordset($3::jsonb) AS mapped(chain text, native text, key text, title text) USING (chain, native)
    GROUP BY mapped.key, mapped.title
    HAVING count(DISTINCT bought.receipt_id) >= 2
    ORDER BY count DESC, mapped.title COLLATE "C", mapped.key COLLATE "C"
    LIMIT $4
"""


async def receipt_history(database: 'Database', today: date, *, offset: int = 0) -> dict:
    """Повертає огляд за 90 календарних днів, включно з переданим київським днем."""
    since = today - timedelta(days=_DAYS - 1)
    async with database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        count, receipts = await conn.fetchrow(_PAGE, since, today, offset, _PAGE_SIZE)
        products, categories = [], []
        if count:
            products = [dict(row) for row in await conn.fetch(_PRODUCTS, since, today, _TOP_SIZE)]
            native_categories = await conn.fetch(_NATIVE_CATEGORIES, since, today)
            if native_categories:
                tree, _ = await active_catalog_tree(conn)
                titles = {category.key: category.title for category in tree}
                mapped = [
                    {"chain": chain, "native": native, "key": key, "title": titles[key]}
                    for chain, native in native_categories if (key := category_for(chain, native)) in titles
                ]
                if mapped:
                    categories = [dict(row) for row in await conn.fetch(_CATEGORIES, since, today, mapped, _TOP_SIZE)]

    next_offset = offset + len(receipts)
    return {
        "days": _DAYS,
        "count": count,
        "receipts": receipts,
        "products": products,
        "categories": categories,
        "next_offset": next_offset if next_offset < count else None,
    }
