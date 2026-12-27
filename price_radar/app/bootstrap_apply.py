"""Запис перевірених частин пакетами в одній транзакції на частину."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import replace
from datetime import date

from asyncpg import Connection

from .bootstrap import Manifest, Part, Record
from .bootstrap_records import BootstrapError, daily_point, day, normalized_title, reference_entry
from .history.storage import WriteResult, write_page as write_prices
from .products import lock_products_for_history
from .reference.storage import write_page as write_reference


async def _cards(conn: Connection, records: list[Record], scope_hash: str, part: Part) -> None:
    rows = [entry.record for entry in records]
    # Не змінюємо локальної картки: products забезпечує FK історії, а окрема
    # проєкція архіву є лише публічною версією без полів поточної пропозиції.
    await conn.execute("""
        INSERT INTO products (chain, product_id, title, title_norm, norm_version,
                              ean, size_value, size_unit, url, last_seen)
        SELECT chain, product_id, title, title_norm, 1, ean, size_value, size_unit, '', last_seen
        FROM jsonb_to_recordset($1::jsonb) AS r(chain text, product_id text,
            title text, title_norm text, ean text, size_value numeric, size_unit text, last_seen timestamptz)
        ORDER BY (chain || ':' || product_id) COLLATE "C"
        ON CONFLICT (product_key) DO NOTHING
        """, [dict(row, title_norm=normalized_title(row['title'])) for row in rows])
    changed = await conn.fetchval("""
        WITH updated AS (
            INSERT INTO bootstrap_cards (product_key, chain, card, category_key, observed_at)
            SELECT card->>'product_key', card->>'chain', card, card->>'category', (card->>'last_seen')::timestamptz
            FROM jsonb_array_elements($1::jsonb) AS r(card)
            ON CONFLICT (product_key) DO UPDATE SET card = excluded.card,
                category_key = excluded.category_key, observed_at = excluded.observed_at
            WHERE bootstrap_cards.observed_at < excluded.observed_at
            RETURNING 1
        ) SELECT EXISTS (SELECT FROM updated)
        """, rows)
    if changed:
        await conn.execute('UPDATE bootstrap_state SET cards_revision = cards_revision + 1 WHERE singleton')
    await conn.executemany("""
        INSERT INTO bootstrap_card_parts (scope_hash, sha256, product_key, category_key)
        VALUES ($1, $2, $3, $4)
        """, ((scope_hash, part.sha256, row['product_key'], row['category']) for row in rows))


async def _prices(conn: Connection, records: list[Record], scope_hash: str, part: Part, today: date) -> WriteResult:
    keys = {entry.record['product_key'] for entry in records}
    stored = dict(await conn.fetch("""
        SELECT product_key, category_key FROM bootstrap_card_parts
        WHERE scope_hash = $1 AND sha256 = ANY($2::text[]) AND product_key = ANY($3::text[])
        """, scope_hash, [name[:-9] for name in part.depends_on], list(keys)))
    if keys != stored.keys() or any(stored[entry.record['product_key']] != entry.category for entry in records):
        raise BootstrapError('missing_card_dependency')
    await lock_products_for_history(conn, sorted(keys))
    points = (replace(daily_point(entry.record), archive_source=entry.source) for entry in records)
    return await write_prices(conn, points, retention_day=today)


async def _auxiliary(conn: Connection, records: list[Record]) -> int:
    # Рівень D не дістається до reference_prices; E не стає товарною ціною.
    return await conn.fetchval("""
        WITH incoming AS (
            SELECT x.source, ARRAY(SELECT jsonb_array_elements_text(x.key)) AS fact_key,
                   x.revision, x.entry
            FROM jsonb_to_recordset($1::jsonb) AS x(source text, key jsonb, revision bigint, entry jsonb)
        ), changes AS (
            INSERT INTO bootstrap_auxiliary (source, fact_key, revision, entry) SELECT * FROM incoming
            ON CONFLICT (source, fact_key) DO UPDATE SET revision=excluded.revision, entry=excluded.entry
            WHERE bootstrap_auxiliary.revision < excluded.revision
            RETURNING source, fact_key
        ) SELECT count(*) FROM incoming i JOIN bootstrap_auxiliary a USING (source, fact_key)
          WHERE i.revision = a.revision AND i.entry->'record' <> a.entry->'record'
          AND NOT EXISTS (SELECT FROM changes c WHERE c.source = i.source AND c.fact_key = i.fact_key)
        """, [dict(source=record.source, key=record.key, revision=record.source_revision,
                      entry=record.wire) for record in records])


async def apply_batch(conn: Connection, rows: Iterable[Record | dict], manifest: Manifest, part: Part,
                      plan, scope_hash: str, since: date | None, today: date, counts: Counter,
                      *, release_id: str) -> None:
    selected: list[Record] = []
    for row in rows:
        if isinstance(row, dict):
            await conn.execute("""
                INSERT INTO bootstrap_dictionary (taxonomy_version, categories) VALUES ($1, $2)
                ON CONFLICT (taxonomy_version) DO UPDATE SET categories=excluded.categories
                WHERE bootstrap_dictionary.categories <> excluded.categories
                """, manifest.taxonomy_version, row['categories'])
            counts['accepted'] += 1
            continue
        record = row.record
        if part.kind != 'tombstone':
            if (part.kind == 'price' and (part.chain, record['scope_id']) not in plan.price_scopes
                    or since is not None and part.month != 'all' and part.month == since.strftime('%Y-%m')
                    and (point_day := record.get('day', record.get('period'))) is not None
                    and len(point_day) == 10 and day(point_day) < since):
                counts['excluded'] += 1
                continue
            compatible = manifest.taxonomy_version == plan.taxonomy_version
            decision = plan.scope.decide((row.category if compatible else None,))
            if decision != 'accepted':
                counts[decision] += 1
                continue
        selected.append(row)
    if not selected:
        return
    if part.kind == 'product':
        await _cards(conn, selected, scope_hash, part)
    elif part.kind == 'price':
        result = await _prices(conn, selected, scope_hash, part, today)
        counts['expired'] += len(result.expired)
        counts['conflicts'] += len(result.conflicts)
    elif part.kind in ('reference', 'tombstone'):
        result = await write_reference(conn, (reference_entry(row, release_id=release_id) for row in selected))
        if result.errors:
            raise BootstrapError('reference_fact_conflict')
    elif await _auxiliary(conn, selected):
        raise BootstrapError('auxiliary_fact_conflict')
    counts['accepted'] += len(selected)
