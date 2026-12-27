"""Довідкові ряди для публічного перегляду, не для оцінки ціни."""

from datetime import date
from uuid import UUID

import asyncpg

from ..package_history import checked_gtin
from ..payloads import json_fields
from .storage import LOCAL_SOURCES


async def read_history(
    conn: asyncpg.Connection, product_key: str, chain: str, selected_scope: str | None,
    start: date, today: date, *, session_id: UUID,
) -> list[dict]:
    """selected_scope — запитаний магазин, або None для загальномережевої ціни."""
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        product = await conn.fetchrow("""
            SELECT p.ean, s.store_id FROM products p
            JOIN store_selection sel ON sel.chain = p.chain
            JOIN stores s ON (s.chain, s.store_id) = (sel.chain, sel.store_id) AND s.gone_at IS NULL
            WHERE p.product_key = $1 AND p.chain = $2 AND ($3::text IS NULL OR s.store_id = $3)
            """, product_key, chain, selected_scope)
        if product is None:
            return []
        ean, store_id = product
        via_match = not ean
        if via_match:
            peers = await conn.fetch("""
                WITH peers AS (
                    SELECT b AS peer, checked_at FROM product_links WHERE a = $1
                    UNION ALL
                    SELECT a AS peer, checked_at FROM product_links WHERE b = $1
                )
                SELECT DISTINCT p.ean FROM peers l
                JOIN products p ON p.product_key = l.peer AND p.ean IS NOT NULL AND p.chain <> $2
                JOIN store_selection sel ON sel.chain = p.chain
                JOIN stores s ON (s.chain, s.store_id) = (sel.chain, sel.store_id) AND s.gone_at IS NULL
                WHERE EXISTS (
                    SELECT FROM product_match_checks c WHERE c.checked_at = l.checked_at AND (
                        (c.product_key, c.chain, c.store_id) = ($1, p.chain, s.store_id) AND c.ean IS NULL
                        OR (c.product_key, c.chain, c.store_id) = (p.product_key, $2, $3) AND c.ean = p.ean
                    )
                ) AND EXISTS (
                    SELECT FROM watch_products target
                    JOIN watches w ON w.id = target.watch_id AND NOT w.dismissed
                    JOIN watch_products peer ON peer.watch_id = w.id AND peer.product_key = p.product_key
                    WHERE target.product_key = $1 AND target.role <> 'excluded' AND peer.role <> 'excluded'
                      AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                )
                """, product_key, chain, store_id)
            candidates = {code for (barcode,) in peers if (code := checked_gtin(barcode)) and code != "0000000000000"}
            if len(candidates) != 1:
                return []
            ean, = candidates
        gtin = checked_gtin(ean)
        if not gtin or gtin == "0000000000000":
            return []
        rows = await conn.fetch("""
            WITH visible AS (
                SELECT p.* FROM reference_prices p
                LEFT JOIN reference_revisions r USING (source, chain, gtin, source_scope, price_kind, day)
                LEFT JOIN reference_checkpoints c ON c.source = p.source
                WHERE p.gtin = $1 AND p.day BETWEEN $3 AND $4
                  AND (p.source = ANY($5::text[]) OR p.source LIKE 'file:%')
                  AND (r.revision IS NULL OR (r.fact_digest IS NOT NULL AND r.revision <= c.revision
                                               AND c.session_id = $6))
            )
            SELECT source, chain, region, source_scope, price_kind, source_url, day, price, old_price, promo
            FROM visible
            WHERE chain = $2 OR NOT EXISTS (SELECT FROM visible WHERE chain = $2)
            ORDER BY CASE source WHEN 'minfin' THEN 0 WHEN 'pereplata' THEN 1 ELSE 2 END,
                     source, chain, source_scope, price_kind, day DESC
            """, gtin, chain, start, today, list(LOCAL_SOURCES), session_id)
    groups = {}
    for source, chain, region, scope, kind, url, day, price, old_price, promo in rows:
        series = groups.get(key := (source, chain, scope, kind))
        if series is None:
            series = groups[key] = {"source": source, "chain": chain, "region": region, "source_scope": scope,
                                    "price_kind": kind, "via_match": via_match, "source_url": url, "points": []}
        series["points"].append(json_fields({"day": day, "price": price, "old_price": old_price, "promo": promo}))
    for series in groups.values():
        series["points"].reverse()
    return list(groups.values())
