"""Довідкові ряди для публічного перегляду, не для оцінки ціни."""

from datetime import date
from uuid import UUID

import asyncpg

from ..package_history import checked_gtin
from ..payloads import json_fields
from .storage import LOCAL_SOURCES


type ReferenceTarget = tuple[str, str, str | None]


async def branch_price_checks(
    conn: asyncpg.Connection, *, chain: str, store_id: str, gtin: str, day: date, session_id: UUID,
) -> list[dict]:
    """Лише чинний випуск C, де постачальник явно підтвердив код філії самої мережі."""
    # Ключ branch:... належить агрегатору. Навіть збіг його номера з кодом магазину не є доказом.
    rows = await conn.fetch("""
        SELECT p.source, p.source_url, p.price
        FROM reference_prices p
        JOIN reference_revisions r USING (source, chain, gtin, source_scope, price_kind, day)
        JOIN reference_checkpoints c ON c.source=p.source
        WHERE p.chain=$1 AND p.gtin=$2 AND p.day=$3 AND p.source_scope=$4
          AND p.price_kind='retail' AND p.promo='no' AND p.old_price IS NULL AND p.promo_until IS NULL
          AND p.source=ANY($5::text[]) AND r.fact_digest IS NOT NULL AND r.revision<=c.revision
          AND c.session_id=$6 ORDER BY p.source
        """, chain, gtin, day, f"retailer_branch:{store_id}", list(LOCAL_SOURCES), session_id)
    return [dict(row) for row in rows]


async def read_history(
    conn: asyncpg.Connection, product_key: str, chain: str, selected_scope: str | None,
    start: date, today: date, *, session_id: UUID,
) -> list[dict]:
    """selected_scope — запитаний магазин, або None для загальномережевої ціни."""
    target = product_key, chain, selected_scope
    result = await read_histories(conn, {target}, start, today, session_id=session_id)
    return result.get(target, [])


async def read_histories(
    conn: asyncpg.Connection, targets: set[ReferenceTarget], start: date, today: date, *, session_id: UUID,
) -> dict[ReferenceTarget, list[dict]]:
    """Один знімок для всієї видачі: точний штрихкод або єдиний підтверджений відповідник."""
    if not targets:
        return {}
    async with conn.transaction(isolation="repeatable_read", readonly=True):
        products = await conn.fetch("""
            WITH selected AS (
                SELECT x.product_key, x.chain, x.scope_id, p.ean, s.store_id
                FROM unnest($1::text[], $2::text[], $3::text[]) x(product_key, chain, scope_id)
                JOIN products p USING (product_key, chain)
                JOIN store_selection sel ON sel.chain = x.chain
                JOIN stores s ON (s.chain, s.store_id) = (sel.chain, sel.store_id) AND s.gone_at IS NULL
                WHERE x.scope_id IS NULL OR s.store_id = x.scope_id
            )
            SELECT DISTINCT product_key, chain, scope_id, ean, false AS via_match FROM selected WHERE ean <> ''
            UNION ALL
            SELECT DISTINCT x.product_key, x.chain, x.scope_id, p.ean, true FROM selected x
            JOIN LATERAL (
                SELECT b AS peer, checked_at FROM product_links WHERE a = x.product_key
                UNION ALL
                SELECT a AS peer, checked_at FROM product_links WHERE b = x.product_key
            ) l ON true
            JOIN products p ON p.product_key = l.peer AND p.ean IS NOT NULL AND p.chain <> x.chain
            JOIN store_selection sel ON sel.chain = p.chain
            JOIN stores s ON (s.chain, s.store_id) = (sel.chain, sel.store_id) AND s.gone_at IS NULL
            WHERE COALESCE(x.ean, '') = '' AND EXISTS (
                SELECT FROM product_match_checks c WHERE c.checked_at = l.checked_at AND (
                    (c.product_key, c.chain, c.store_id) = (x.product_key, p.chain, s.store_id) AND c.ean IS NULL
                    OR (c.product_key, c.chain, c.store_id) = (p.product_key, x.chain, x.store_id) AND c.ean = p.ean
                )
            ) AND EXISTS (
                SELECT FROM watch_products target
                JOIN watches w ON w.id = target.watch_id AND NOT w.dismissed
                JOIN watch_products peer ON peer.watch_id = w.id AND peer.product_key = p.product_key
                WHERE target.product_key = x.product_key AND target.role <> 'excluded' AND peer.role <> 'excluded'
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
            )
            """, *zip(*targets, strict=True))
        matches = {}
        for product_key, chain, scope, ean, via_match in products:
            if (gtin := checked_gtin(ean)) and gtin != "0000000000000":
                matches.setdefault((product_key, chain, scope), set()).add((gtin, via_match))
        resolved = {key: next(iter(codes)) for key, codes in matches.items() if len(codes) == 1}
        if not resolved:
            return {}
        rows = await conn.fetch("""
            SELECT p.gtin, p.source, p.chain, p.region, p.source_scope, p.price_kind, p.source_url,
                   p.day, p.price, p.old_price, p.promo
            FROM reference_prices p
            LEFT JOIN reference_revisions r USING (source, chain, gtin, source_scope, price_kind, day)
            LEFT JOIN reference_checkpoints c ON c.source = p.source
            WHERE p.gtin = ANY($1::text[]) AND p.day BETWEEN $2 AND $3
              AND (p.source = ANY($4::text[]) OR p.source LIKE 'file:%')
              AND (r.revision IS NULL OR (r.fact_digest IS NOT NULL AND r.revision <= c.revision
                                           AND c.session_id = $5))
            ORDER BY CASE p.source WHEN 'minfin' THEN 0 WHEN 'pereplata' THEN 1 ELSE 2 END,
                     p.source, p.chain, p.source_scope, p.price_kind, p.day DESC
            """, list({code for code, _ in resolved.values()}), start, today, list(LOCAL_SOURCES), session_id)
    groups = {}
    for gtin, source, chain, region, scope, kind, url, day, price, old_price, promo in rows:
        series_by_key = groups.setdefault(gtin, {})
        series = series_by_key.get(key := (source, chain, scope, kind))
        if series is None:
            series = series_by_key[key] = {"source": source, "chain": chain, "region": region, "source_scope": scope,
                                         "price_kind": kind, "source_url": url, "points": []}
        series["points"].append(json_fields({"day": day, "price": price, "old_price": old_price, "promo": promo}))
    for by_key in groups.values():
        for series in by_key.values():
            series["points"].reverse()
    result = {}
    for target, (gtin, via_match) in resolved.items():
        if gtin not in groups:
            continue
        series = groups[gtin].values()
        local = [row for row in series if row["chain"] == target[1]]
        result[target] = [dict(row, via_match=via_match) for row in local or series]
    return result
