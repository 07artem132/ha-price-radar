"""Ізольований експеримент 6.3–6.6; запускати лише через однойменний .sh."""

import asyncio
import gzip
import hashlib
import json
import os
import stat
import sys
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext, suppress
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from math import ceil
from pathlib import Path
from statistics import median
from time import perf_counter
from urllib.parse import quote

import asyncpg
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.analysis import _pre_promo_points, evaluate
from price_radar.app.archive import ArchiveApi
from price_radar.app.clock import KYIV, ManualClock
from price_radar.app.db import Database
from price_radar.app.http import ReplayTransport
from price_radar.app.server import SCHEDULER, create_app
from price_radar.app.history import reader, retention
from price_radar.app.history.contract import (
    DailyFacts, DailyPoint, DailyQuantityOffer, DailyQuantityTerm, QuantityTier, online_product_id,
)
from price_radar.app.history.storage import _DAILY_FIELDS, _daily_point, _daily_record, write_page
from price_radar.app.providers.base import Offer
from tools.catalog_history_windows import bounds, d4_evidence, logical_read_blocks, mixed_summary, summary

PORT = 55448
DAY = timedelta(days=1)
ANCHOR = date(2025, 1, 15)
PAGE = 256
FIELDS = ', '.join(('product_key', 'scope_id', 'day', *_DAILY_FIELDS))
SEED_FIELDS = ', '.join(field for field in FIELDS.split(', ') if field != 'archive_source')
SAMPLE = ('silpo:edge', 'a')


def month(day):
    return day.replace(day=1)


def next_month(day):
    return month(day.replace(day=28) + timedelta(days=4))


def utc_at(day, hour=12):
    return datetime.combine(day, time(hour), KYIV).astimezone(UTC)


def windows(histories, offers, today):
    for key, history in histories.items():
        start, _ = _pre_promo_points(history, today) if offers[key].old_price else (today, ())
        yield key, today - timedelta(days=90), today
        yield key, start - timedelta(days=30), start


def exact_windows(histories, requests):
    return [summary([p['price'] for p in histories[key] if start <= p['day'] < end])
            for key, start, end in requests]


async def refresh_weekly(db, today, as_of):
    # Один контекст: public/catalog, один retention_day і один часовий зріз.
    # Спільний замок блокує записи у джерела до атомарної публікації.
    async with db.transaction():
        await db.execute('LOCK public.prices, public.settings IN SHARE MODE')
        await db.execute('DELETE FROM weekly.summary')
        await db.execute(f"""
            INSERT INTO weekly.summary
            SELECT product_key, scope_id, day - (extract(isodow FROM day)::int - 1),
                   min(price), max(price), count(*)
            FROM public.prices h WHERE h.day < $1 AND h.catalog_seen AND {reader._PUBLIC_FACT}
                AND h.seen_at <= $2 AND {retention.retained_sql('$1', row='h')}
            GROUP BY 1, 2, 3
            """, today, as_of)
        await db.execute('UPDATE weekly.state SET valid = true, today = $1, as_of = $2', today, as_of)


WEEKLY_SQL = """
WITH wanted AS (
    SELECT * FROM unnest($1::text[], $2::text[], $3::date[], $4::date[])
        WITH ORDINALITY AS w(product_key, scope_id, first, stop, n)
)
SELECT w.n, min(s.minimum), max(s.maximum), sum(s.observed)::bigint
FROM wanted w JOIN weekly.summary s USING (product_key, scope_id)
WHERE s.monday >= w.first AND s.monday < w.stop GROUP BY w.n
"""


def weekly_args(requests):
    return list(zip(*((*key, *bounds(start, end)) for key, start, end in requests), strict=True))


WEEKLY_STATE = 'SELECT valid AND today = $1 AND as_of = $2 FROM weekly.state'


async def weekly_windows(db, histories, requests, today):
    if not requests:
        return []
    args = weekly_args(requests)
    if args[2] == args[3] or not await db.fetchval(WEEKLY_STATE, today, utc_at(today)):
        return exact_windows(histories, requests)
    interior = {row[0]: tuple(row[1:]) for row in await db.fetch(WEEKLY_SQL, *args)}
    return [mixed_summary(histories[key], start, end, interior.get(i, (None, None, 0)))
            for i, (key, start, end) in enumerate(requests, 1)]


def point(day, price=50, *, scope=SAMPLE, hour=12, watch=True, catalog=True, **facts):
    return DailyPoint(*scope, DailyFacts(price=Decimal(price), old_price=None, seen_at=utc_at(day, hour),
                                       from_mcp=False, winner_source='catalog') if not facts else replace(
        DailyFacts(price=Decimal(price), old_price=None, seen_at=utc_at(day, hour),
                   from_mcp=False, winner_source='catalog'), **facts), watch, catalog)


async def add_products(db, ids):
    await db.execute("""
        INSERT INTO products(chain, product_id, title, title_norm, norm_version, url, last_seen)
        SELECT 'silpo', id, id, id, 1, 'https://example.invalid/' || id, '2025-01-15 UTC'
        FROM unnest($1::text[]) id ON CONFLICT DO NOTHING
        """, ids)


async def limits(db, watch, catalog):
    await db.execute("""
        INSERT INTO settings VALUES ('policy.history_retention_days', to_jsonb($1::int)),
                                    ('policy.catalog_retention_days', to_jsonb($2::int))
        ON CONFLICT (key) DO UPDATE SET value = excluded.value
        """, watch, catalog)


async def stage(db):
    # Серверний буфер на один закритий місяць/пакет, без WAL і без другого довговічного власника.
    await db.execute('CREATE TEMP TABLE IF NOT EXISTS prices (LIKE public.prices INCLUDING ALL) ON COMMIT DROP')
    await db.execute('SET LOCAL search_path TO pg_temp, public')


async def lock_month(db, start):
    # Дослідницький грубий замок за місяцем, записи з кількох місяців у порядку дат.
    await db.execute('SELECT pg_advisory_xact_lock(1199236653, $1::date - DATE \'0001-01-01\')', start)


async def cold_write(db, points, today):
    result = [[], []]
    closed = {}
    async with db.transaction():
        for p in points:
            closed.setdefault(month(p.day), []).append(p)
        for start, page in sorted(closed.items()):
            await lock_month(db, start)
            await stage(db)
            keys = {p.key for p in page} if start >= month(today) else {
                (p.product_key, p.scope_id, start) for p in page
            }
            keys = tuple(zip(*keys, strict=True))
            wanted = 'unnest($1::text[], $2::text[], $3::date[]) AS w(product_key, scope_id, day)'
            qualified = ', '.join('p.' + f for f in FIELDS.split(', '))
            if start >= month(today):
                await db.execute(f'INSERT INTO pg_temp.prices ({FIELDS}) SELECT {qualified} FROM cold.hot p '
                                 f'JOIN {wanted} USING (product_key, scope_id, day)', *keys)
                written = await write_page(db, page, retention_day=today)
                await insert_hot(db)
            else:
                pairs = keys[:2]
                wanted = 'unnest($1::text[], $2::text[]) AS w(product_key, scope_id)'
                await db.execute(f"""
                    INSERT INTO pg_temp.prices ({FIELDS}) SELECT {qualified}
                    FROM cold.prices p JOIN {wanted} USING (product_key, scope_id)
                    WHERE p.day >= $3 AND p.day < ($3::date + interval '1 month')::date
                    """, *pairs, start)
                written = await write_page(db, page, retention_day=today)
                previous = (f'SELECT {qualified} FROM cold.prices p JOIN {wanted} USING (product_key, scope_id) '
                            f'WHERE p.day >= $3 AND p.day < $4')
                staged = f'SELECT {FIELDS} FROM pg_temp.prices'
                if await db.fetchval(f'SELECT EXISTS ({staged} EXCEPT ALL {previous})',
                                     *pairs, start, next_month(start)):
                    await db.execute(f'DELETE FROM cold.hot p USING {wanted} WHERE '
                                     '(p.product_key, p.scope_id) = (w.product_key, w.scope_id) '
                                     'AND p.day >= $3 AND p.day < $4', *pairs, start, next_month(start))
                    await db.execute(f'DELETE FROM cold.blocks p USING {wanted} WHERE '
                                     '(p.product_key, p.scope_id, p.month) = (w.product_key, w.scope_id, $3)',
                                     *pairs, start)
                    await db.execute('SELECT cold.pack($1)', start)
            await db.execute('DROP TABLE pg_temp.prices')
            result[0].extend(written.conflicts)
            result[1].extend(written.expired)
    return tuple(sorted(result[0])), tuple(sorted(result[1]))


async def insert_hot(db):
    data = FIELDS.split(', ')[3:]
    assignments = ', '.join(f'{f} = EXCLUDED.{f}' for f in data)
    left = ', '.join('h.' + f for f in data)
    right = ', '.join('EXCLUDED.' + f for f in data)
    await db.execute(f"""
        INSERT INTO cold.hot AS h ({FIELDS}) SELECT {FIELDS} FROM pg_temp.prices
        ON CONFLICT (product_key, scope_id, day) DO UPDATE SET {assignments}
        WHERE ROW({left}) IS DISTINCT FROM ROW({right})
        """)


async def compact(db, start):
    # Викликається всередині транзакції; перехід з єдиним власником і перевіркою до commit.
    await lock_month(db, start)
    await stage(db)
    moved = await db.execute(f"""
        WITH moved AS (DELETE FROM cold.hot WHERE day >= $1 AND day < $2 RETURNING {FIELDS})
        INSERT INTO pg_temp.prices ({FIELDS}) SELECT {FIELDS} FROM moved
        """, start, next_month(start))
    if moved == 'INSERT 0 0':
        return
    await db.execute('SELECT cold.pack($1)', start)
    await check_transfer(db, start)


async def unpack(db, start):
    await lock_month(db, start)
    await stage(db)
    await db.execute(f"""
        INSERT INTO pg_temp.prices ({FIELDS}) SELECT {', '.join('p.'+f for f in FIELDS.split(', '))}
        FROM cold.prices p JOIN cold.blocks b USING (product_key, scope_id)
        WHERE b.month = $1 AND p.day >= $1 AND p.day < $2
        """, start, next_month(start))
    await db.execute('DELETE FROM cold.blocks WHERE month = $1', start)
    await insert_hot(db)
    await check_transfer(db, start)


async def check_transfer(db, start):
    expected = f'SELECT {FIELDS} FROM pg_temp.prices'
    actual = (f'SELECT {FIELDS} FROM cold.prices WHERE day >= $1 AND day < $2 '
              'AND (product_key, scope_id) IN (SELECT product_key, scope_id FROM pg_temp.prices)')
    if await db.fetchval(f'SELECT EXISTS(({expected} EXCEPT ALL {actual}) UNION ALL '
                         f'({actual} EXCEPT ALL {expected}))', start, next_month(start)):
        raise AssertionError('Неатомарне або неточне перенесення місяця')


async def prune_cold(db, today):
    predicate = retention.retained_sql('$1', row='p')
    async with db.transaction():
        # Такий самий порядок, як у cold_write/compact. Робочі пакетні політики тут не створюються.
        starts = await db.fetch("""
            SELECT month FROM cold.blocks UNION SELECT DISTINCT date_trunc('month', day)::date FROM cold.hot
            UNION SELECT date_trunc('month', $1::date)::date ORDER BY 1
            """, today)
        for (start,) in starts:
            await lock_month(db, start)
            await stage(db)
            await db.execute(f"""
                WITH affected AS (
                    SELECT DISTINCT p.product_key, p.scope_id FROM cold.prices p
                    JOIN cold.blocks b USING (product_key, scope_id)
                    WHERE b.month = $2 AND p.day >= $2 AND p.day < $3 AND NOT {predicate}
                )
                INSERT INTO pg_temp.prices ({FIELDS})
                SELECT {', '.join('p.' + f for f in FIELDS.split(', '))}
                FROM cold.prices p JOIN affected USING (product_key, scope_id)
                WHERE p.day >= $2 AND p.day < $3
                """, today, start, next_month(start))
            await db.execute('DELETE FROM cold.blocks b USING (SELECT DISTINCT product_key, scope_id '
                             'FROM pg_temp.prices) x WHERE (b.product_key, b.scope_id, b.month) '
                             '= (x.product_key, x.scope_id, $1)', start)
            await db.execute(f'DELETE FROM pg_temp.prices p WHERE NOT {predicate}', today)
            await db.execute('SELECT cold.pack($1)', start)
            await db.execute('DROP TABLE pg_temp.prices')
        await db.execute(f'DELETE FROM cold.hot p WHERE NOT {predicate}', today)


async def plain_write(db, points, today):
    async with db.transaction():
        result = await write_page(db, points, retention_day=today)
    return result.conflicts, result.expired


async def read(db, variant, call, *args, **kwargs):
    async with db.transaction(isolation='repeatable_read', readonly=True):
        if variant == 'cold':
            await db.execute('SET LOCAL search_path TO cold, public')
        return await call(db, *args, **kwargs)


async def archive_points(db, today):
    return [p async for p in reader.iter_archive(db, today=today)]


def logical_line(p):
    # Порівнюємо поля логічного v1, включно з Decimal і UTC, а не фізичний SQL-дамп.
    row = dict(zip(FIELDS.split(', '), _daily_record(p.key, p)[:-1], strict=True))
    row['quantity_terms'] = json.loads(row['quantity_terms'])
    return json.dumps(row, default=str, sort_keys=True, ensure_ascii=False).encode() + b'\n'


async def digest(db, variant, today, destination):
    h = hashlib.sha256()
    async with db.transaction(isolation='repeatable_read', readonly=True):
        if variant == 'cold':
            await db.execute('SET LOCAL search_path TO cold, public')
        with gzip.GzipFile(destination, 'wb', mtime=0) as file:
            async for p in reader.iter_archive(db, today=today):
                line = logical_line(p)
                file.write(line)
                h.update(line)
    return h.hexdigest()


async def graph(db, today, key):
    return [p async for p in reader.iter_scope(db, key, today, None, retention_day=today,
                                               include_package=True, include_facts=True)]


def offer(key, today):
    return Offer('silpo', key[1], 'store', key[0].split(':', 1)[1], 'Synthetic', Decimal('45.00'),
                 'https://example.invalid/', 'in_stock', utc_at(today), old_price=Decimal('90.00'))


async def batch(db, pairs, today):
    return await reader.read_batch(db, pairs, today, 181, retention_day=today, public_as_of=utc_at(today),
                                   completed_only=True, price_class='catalog')


def address(work, name):
    return f'postgresql://radar_history@/{name}?host={quote(str(work), safe="")}&port={PORT}'


@asynccontextmanager
async def application_db(work, clock, schema, name='postgres'):
    database = Database(address(work, name), clock, schema=schema)
    task = asyncio.create_task(database.run())
    ready = asyncio.create_task(database.wait_ready())
    try:
        done, _ = await asyncio.wait((task, ready), timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if task in done:
            task.result()
        if ready not in done:
            raise RuntimeError(f'PostgreSQL {schema}: {database.state}')
        yield database
    finally:
        ready.cancel()
        task.cancel()
        with suppress(asyncio.CancelledError):
            await ready
        with suppress(asyncio.CancelledError):
            await task


@asynccontextmanager
async def archive_client(database, clock, share):
    app = web.Application()
    host = create_app(address(share.parent, 'postgres'), clock=clock, data_dir=share.parent / 'addon',
                      transport=ReplayTransport({}), browser_fallback=False, reference_sources=())
    api = ArchiveApi(database, clock, share, scheduler=lambda: host[SCHEDULER])
    await api.open()
    app.cleanup_ctx.append(api.context)
    app.add_routes([web.post('/api/archive/export', api.export), web.post('/api/archive/import', api.import_)])
    async with TestClient(TestServer(app)) as client:
        yield client


async def archive_request(client, operation, **body):
    async with client.post(f'/api/archive/{operation}', json=body) as response:
        result = await response.json()
        assert response.status == 200, (operation, response.status, result)
        return result


async def online_churn(db, daily, clock, work, *, native=None):
    """O.5: короткі незалежні ряди, реальні B.1/B.2 і контрольований відкат."""
    today = clock.today()
    start = date(2025, 1, 1)
    first, seller, variant, flash = [
        (f'prom:{online_product_id(*key)}', '*') for key in
        [('A', '001', '900'), ('B', '001', '900'), ('A', '001', '850'), ('A', 'flash', None)]
    ]
    keys = [first, seller, variant, flash]

    def listing(key, day, threshold, *, hour=12, size='900', bulk='99.90'):
        base = Decimal('109.90')
        return point(start + (day - 1) * DAY, base, scope=key, hour=hour, watch=False,
                     unit_price_unit='pcs', package={'size_value': size, 'size_unit': 'g',
                                                      'promotion': 'no', 'source': 'public'},
                     quantity_terms=tuple(
                         QuantityTier(minimum=Decimal(low), maximum=high, step=Decimal(1),
                                      pack_size=Decimal(1), price=price, unit='piece', mode='all')
                         for low, high, price in [(1, Decimal(threshold - 1), base), (threshold, None, Decimal(bulk))]
                     ))

    rows = [listing(first, day, 12) for day in (2, 3, 5, 6)] + [
        listing(seller, 4, 6), listing(seller, 5, 6), listing(variant, 7, 12, size='850'),
        listing(flash, 3, 4, bulk='94.90'),
    ]
    rows[-1] = replace(rows[-1], archive_source='synthetic')
    await db.executemany("""
        INSERT INTO products(chain, product_id, title, title_norm, norm_version, url, size_value, size_unit, last_seen)
        VALUES ('prom', $1, 'Synthetic listing', 'synthetic listing', 1, 'https://example.invalid/listing',
                $2, 'g', $3)
        """, [(key.split(':', 1)[1], size, clock.now())
              for (key, _), size in zip(keys, (900, 900, 850, 900), strict=True)])

    async def check_facts(expected):
        expected = sorted(expected, key=lambda p: p.key)
        for storage in ('plain', 'cold'):
            assert await read(db, storage, archive_points, today) == expected

    jan_today = date(2025, 1, 31)
    assert await plain_write(db, rows, jan_today) == await cold_write(db, rows, jan_today) == ((), ())
    tx = db.transaction()
    await tx.start()
    try:
        await compact(db, start)
        assert not await db.fetchval('SELECT EXISTS (SELECT FROM cold.hot)')
    finally:
        await tx.rollback()
    assert await db.fetchval('SELECT count(*) FROM cold.hot') == len(rows)
    assert not await db.fetchval('SELECT EXISTS (SELECT FROM cold.blocks)')
    await check_facts(rows)
    async with db.transaction():
        await compact(db, start)

    async def deltas():
        result = await db.fetch('SELECT product_key, offset_day, (state).quantity_terms FROM cold.changes')
        return {(row['product_key'], row['offset_day'] + 1):
                [(tier['minimum'], tier['price']) for tier in row['quantity_terms']] for row in result}

    initial = {
        (first[0], 2): [('1', '109.90'), ('12', '99.90')],
        (seller[0], 4): [('1', '109.90'), ('6', '99.90')],
        (variant[0], 7): [('1', '109.90'), ('12', '99.90')],
        (flash[0], 3): [('1', '109.90'), ('4', '94.90')],
    }
    assert await deltas() == initial
    await check_facts(rows)
    await refresh_weekly(db, today, utc_at(today))
    corrected = listing(first, 3, 10, hour=16)
    conflict = listing(first, 3, 10)
    correction_wal = {}
    for storage, write in (('daily', plain_write), ('blocks', cold_write)):
        assert await write(db, [conflict], today) == ((conflict.key,), ())
        before_lsn = await lsn(db)
        assert await write(db, [corrected], today) == ((), ())
        correction_wal[storage] = (await lsn(db)) - before_lsn
    expected = [corrected if p.key == corrected.key else p for p in rows]
    changed = {**initial, (first[0], 3): [('1', '109.90'), ('10', '99.90')], (first[0], 5): initial[first[0], 2]}
    assert await deltas() == changed
    await check_facts(expected)

    # S4: незалежні ряди й точні 30/90-денні вікна, без заповнення пропущених днів.
    expected_histories = {
        key: [{'day': p.day, 'price': p.facts.price, 'old_price': p.facts.old_price}
              for p in expected if p.key[:2] == key] for key in keys
    }
    offers = {key: Offer('prom', '*', 'chain', key[0].split(':', 1)[1], 'Synthetic listing',
                         Decimal('105.00'), 'https://example.invalid/', 'in_stock', clock.now()) for key in keys}
    requests = list(windows(expected_histories, offers, today))
    expected_windows = exact_windows(expected_histories, requests)
    assert not await db.fetchval('SELECT valid FROM weekly.state')
    daily_histories = await read(db, 'plain', batch, keys, today)
    assert daily_histories == expected_histories
    assert await weekly_windows(db, daily_histories, requests, today) == expected_windows
    await refresh_weekly(db, today, utc_at(today))
    assert await db.fetchval(WEEKLY_STATE, today, utc_at(today))
    block_histories = await read(db, 'cold', batch, keys, today)
    assert block_histories == expected_histories
    for histories in (daily_histories, block_histories):
        assert await weekly_windows(db, histories, requests, today) == expected_windows
        for key in keys:
            result = evaluate(offers[key], histories[key], today=today)
            assert (result.history_days, result.ref_price, result.verdict) == (
                len(expected_histories[key]), Decimal('109.90'), 'normal'
            )

    # Лише дослідна схема: архів із незміненим SQL бачить cold.prices через свій search_path.
    await db.execute("""
        CREATE VIEW cold.schema_migrations AS SELECT * FROM public.schema_migrations;
        CREATE VIEW cold.settings AS SELECT * FROM public.settings;
        CREATE VIEW cold.products AS SELECT * FROM public.products;
        CREATE VIEW cold.history_storage AS SELECT * FROM public.history_storage;
        """)
    migrations = Path(sys.modules[ArchiveApi.__module__].__file__).with_name('migrations')
    job_schema, = migrations.glob('*_archive_jobs.sql')
    async with db.transaction():
        await db.execute('SET LOCAL search_path TO cold')
        await db.execute(job_schema.read_text(encoding='utf-8'))
    share = work / 'archive'

    async def export(client):
        output = await archive_request(client, 'export')
        assert (output['products'], output['prices'], output['reference']) == (len(keys), len(rows), 0)
        path = share / output['file']
        return output['file'], gzip.decompress(path.read_bytes()), path.stat().st_size

    async with (
        application_db(work, clock, 'cold') as blocks,
        archive_client(blocks, clock, share) as cold_client,
        archive_client(daily, clock, share) as daily_client,
    ):
        _, daily_v1, daily_bytes = await export(daily_client)
        name, block_v1, block_bytes = await export(cold_client)
        assert block_v1 == daily_v1
        header = json.loads(block_v1.splitlines()[0])
        assert (header['format'], header['version'], header['schema_version']) == (
            'price-radar-archive', 1, daily.schema_version,
        )

        async with application_db(work, clock, 'restored') as target:
            for restored in (target, native) if native else (target,):
                async with archive_client(restored, clock, share) as client:
                    expected_daily = sorted(expected, key=lambda p: p.key)
                    for cards in (len(keys), 0):
                        loaded = await archive_request(client, 'import', file=name)
                        assert loaded == {'kind': 'archive', 'products': cards, 'prices': len(rows),
                                          'reference': 0, 'skipped': len(keys) - cards, 'errors': []}, loaded
                        async with restored.acquire() as conn:
                            if restored is native and cards:
                                assert await compress_native(conn, today + 14 * DAY) > 0
                            assert await read(conn, 'plain', archive_points, today) == expected_daily
                            assert not await conn.fetchval(
                                'SELECT EXISTS (SELECT FROM offers) OR EXISTS (SELECT FROM online_observations)'
                            )
                        assert (await export(client))[1] == block_v1

        async with db.transaction():
            await unpack(db, start)
        assert not await db.fetchval('SELECT EXISTS (SELECT FROM cold.blocks)')
        assert await db.fetchval('SELECT count(*) FROM cold.hot') == len(rows)
        await check_facts(expected)
        assert (await export(cold_client))[1] == block_v1

    # Прибираємо дані мікросценарію перед окремим заміром матриці.
    await db.execute("""
        DROP SCHEMA restored CASCADE;
        DROP VIEW cold.schema_migrations, cold.settings, cold.products, cold.history_storage;
        TRUNCATE public.prices, cold.hot, cold.changes, cold.blocks, weekly.summary;
        """)
    await db.execute("DELETE FROM public.products WHERE product_key = ANY($1::text[])", [k[0] for k in keys])
    await db.execute('DROP TABLE cold.archive_jobs; DROP SEQUENCE cold.archive_jobs_finished_seq; '
                     'TRUNCATE public.archive_jobs')
    if native is not None:
        async with native.acquire() as conn:
            await conn.execute('TRUNCATE public.prices')
            await conn.execute('DELETE FROM public.products WHERE product_key = ANY($1::text[])',
                               [k[0] for k in keys])
    for archive in share.iterdir():
        archive.unlink()
    share.rmdir()
    print(json.dumps({'online_churn': {'status': 'pass', 'series': len(keys), 'points': len(rows),
                                      'initial_states': len(initial), 'corrected_states': len(changed),
                                      'correction_wal_bytes': correction_wal,
                                      'gzip_bytes': {'daily': daily_bytes, 'blocks': block_bytes}}}), flush=True)


async def edge_cases(db, work, native=None):
    today = date(2025, 1, 5)
    feb = date(2024, 2, 1)
    seller1 = online_product_id('продавець:а', 'short|listing', None)
    seller2 = online_product_id('продавець:б', 'short|listing', None)
    tiers = (QuantityTier(minimum=Decimal(1), maximum=Decimal(11), step=Decimal(1), pack_size=Decimal(1),
                          price=Decimal(45), unit='piece', mode='all'),
             QuantityTier(minimum=Decimal(12), maximum=None, step=Decimal(1), pack_size=Decimal(1),
                          price=Decimal(42), unit='piece', mode='all'))
    special = point(feb + 4 * DAY, 45, old_price=Decimal('59.99'), conditional_offer='2+1',
                    unit_price_unit='kg', package={'gtin': '0000000000000', 'family': 'sample',
                                                   'size_value': '900', 'size_unit': 'g'},
                    public_quantity=DailyQuantityOffer('2+1', (DailyQuantityTerm('two_plus_one', 'piece'),)),
                    quantity_terms=tiers)
    october = date(2024, 10, 27)
    fold_a = datetime(2024, 10, 27, 3, 30, tzinfo=KYIV, fold=0)
    fold_b = fold_a.replace(fold=1)
    first = date(2025, 1, 1)
    # Неперервність акції визначають спостереження, а не пропущені дні.
    promo_days = [today - n * DAY for n in (2, 4, 5, 6, 17, 20, 21, 22, 29, 31, 35, 37, 45, 47, 50, 62, 70, 89, 90, 91)]
    rows = [point(feb), point(feb + DAY), point(feb + 3 * DAY), special,
            point(date(2024, 2, 29), scope=('silpo:edge','leap'), watch=False),
            point(date(2024, 3, 31), hour=2), point(date(2024, 3, 31), hour=5),
            point(october, scope=('silpo:edge','dst'), seen_at=fold_a),
            point(october, scope=('silpo:edge','dst'), seen_at=fold_b),
            # За 5 днів до today є ще й обідня акційна ціна для цієї дати.
            point(first - DAY, hour=9), point(first, scope=('silpo:edge', 'b'), price=150),
            point(date(2024, 12, 22), 12, scope=('silpo:edge', 'b')),
            point(date(2024, 12, 29), 29, scope=('silpo:edge', 'b')),
            point(date(2024, 12, 30), 30, scope=('silpo:edge', 'b')),
            point(today, price=1), point(today + DAY, price=2),
            point(first, 45, scope=(f'silpo:{seller1}', '*'), quantity_terms=tiers),
            point(first, 60, scope=(f'silpo:{seller2}', '*'))]
    rows += [point(d, 50 + i % 5, old_price=Decimal(80) if i < 3 else None) for i,d in enumerate(promo_days)]
    cutoff_keys = {
        'catalog-cut': (False, True, 90),
        'watch-cut': (True, False, 179),
        'both-cut': (True, True, 179),
    }
    rows += [point(today - days * DAY, scope=(SAMPLE[0], scope), watch=watch, catalog=catalog)
             for scope, (watch, catalog, cutoff) in cutoff_keys.items()
             for days in (cutoff, cutoff + 1)]
    correction = point(feb + DAY, 40, hour=13, package={'size_value': '850', 'size_unit': 'g'})
    later_private = point(feb + DAY, 10, hour=16, from_mcp=True, winner_source='watch', catalog=False)
    peer = ('silpo:edge', 'b')
    for connection in (db, native) if native else (db,):
        await add_products(connection, ['edge', seller1, seller2])
        await connection.execute("INSERT INTO settings VALUES ('policy.package_history_enabled', 'true') ON CONFLICT DO NOTHING")

    async def write_both(page, *, expected=((), ())):
        assert await plain_write(db, page, today) == expected
        assert await cold_write(db, page, today) == expected
        if native is not None:
            assert await plain_write(native, page, today) == expected

    await write_both(rows)
    if native is not None:
        assert await compress_native(native, today) > 0
    before = await read(db, 'cold', archive_points, today)
    subset = [p for p in before if p.key[:2] == SAMPLE and p.day < feb + 5 * DAY]
    assert [p.day.day for p in subset] == [1, 2, 4, 5]
    assert median(p.facts.price for p in subset) == 50
    assert await db.fetchval("SELECT count(*) FROM cold.changes WHERE product_key=$1 AND scope_id=$2 AND month=$3",
                             *SAMPLE, feb) == 2
    assert next(p for p in before if p.day == october and p.scope_id == 'dst').facts.seen_at == fold_b.astimezone(UTC)
    assert next(p for p in before if p.day == date(2024, 3, 31)).facts.seen_at == utc_at(date(2024, 3, 31), 5)
    assert not await db.fetchval("SELECT EXISTS (SELECT FROM cold.blocks WHERE month = '2024-04-01')")
    assert await db.fetchval('SELECT EXISTS (SELECT FROM cold.hot WHERE day = $1)', today)
    assert not await db.fetchval('SELECT EXISTS (SELECT FROM cold.blocks WHERE month = $1)', month(today))

    # Пакетний merge логічних рядків; окремий сценарій O.5 перевіряє справжній HTTP v1.
    def decode(line):
        row = json.loads(line)
        for field in ('price', 'old_price'):
            row[field] = Decimal(row[field]) if row[field] is not None else None
        row['seen_at'] = datetime.fromisoformat(row['seen_at'])
        return _daily_point(row)

    imported = [decode(logical_line(p)) for p in (correction, later_private, special)]
    await write_both(imported)
    await write_both(imported)
    conflict = replace(correction, facts=replace(correction.facts, price=Decimal(41)))
    await write_both([conflict], expected=((correction.key,), ()))
    after = await read(db, 'cold', archive_points, today)
    prices = [p.facts.price for p in after if p.key[:2] == SAMPLE and p.day < feb + 5 * DAY]
    assert prices == [50, 40, 50, 45], prices
    assert next(p for p in after if p.key == special.key) == special
    assert after == await read(db, 'plain', archive_points, today)

    # HTTP S1: реальний графічний stream_history і обидві SQL-проєкції, ні HA, ні зовнішнього HTTP.
    from price_radar.app.product_history import stream_history

    async def endpoint(request):
        async with db.transaction(readonly=True, isolation='repeatable_read'):
            if request.match_info['variant'] == 'cold':
                await db.execute('SET LOCAL search_path TO cold, public')
            history = reader.iter_scope(db, SAMPLE, today, None, retention_day=today, include_package=True)
            return await stream_history(request, nullcontext(history), today, None, lambda _: {'scope_id': SAMPLE[1]},
                                        include_package=True)

    app = web.Application()
    app.router.add_get('/{variant}/graph', endpoint)
    async with TestClient(TestServer(app)) as client:
        responses = [await client.get(f'/{variant}/graph') for variant in ('plain', 'cold')]
        assert all(r.status == 200 for r in responses)
        assert await responses[0].json() == await responses[1].json()
    assert await read(db, 'plain', graph, today, SAMPLE) == await read(db, 'cold', graph, today, SAMPLE)

    keys = [SAMPLE, peer, (f'silpo:{seller1}', '*'), (f'silpo:{seller2}', '*')]
    async def parity():
        histories = await read(db, 'plain', batch, keys, today)
        assert histories == await read(db, 'cold', batch, keys, today)
        offers = {k: offer(k, today) for k in keys}
        req = list(windows(histories, offers, today)) + [(SAMPLE, today, today + DAY), (peer, first, first + DAY)]
        async with db.transaction(readonly=True, isolation='repeatable_read'):
            assert exact_windows(histories, req) == await weekly_windows(db, histories, req, today)
            assert exact_windows(histories, req) == await weekly_windows(db, histories, req, today + DAY)
        return histories

    # Використовуємо лише той контекст, для якого агрегат побудовано (< today).
    await refresh_weekly(db, today, utc_at(today))
    histories = await parity()
    # Змішані вікна в одному пакеті: точні краї з обох боків повного тижня,
    # а коротке вікно перетинає понеділок, не захоплюючи цілий тиждень.
    partial = (peer, date(2024, 12, 29), date(2024, 12, 31))
    mixed = (peer, date(2024, 12, 22), date(2025, 1, 4))
    async with db.transaction(readonly=True, isolation='repeatable_read'):
        assert await weekly_windows(db, histories, [partial, mixed], today) == [(29, 30, 2), (12, 150, 4)]
        assert await weekly_windows(db, histories, [partial], today) == [(29, 30, 2)]
    verdict = evaluate(offer(SAMPLE, today), histories[SAMPLE], today=today, show_promotion_evidence=True)
    assert verdict.verdict == 'fake' and verdict.history_days == 19
    assert verdict.ref_price == median(p['price'] for p in histories[SAMPLE] if today - p['day'] <= 90 * DAY)

    hot_fix = point(first, 48, scope=peer, hour=17)
    historical_fix = point(today - 45 * DAY, 39, hour=18)
    await write_both([hot_fix, historical_fix])
    assert not await db.fetchval('SELECT valid FROM weekly.state')
    await parity()
    await refresh_weekly(db, today, utc_at(today))
    await parity()
    async with db.transaction():
        await db.execute('SELECT 1')
        tx = db.transaction()
        await tx.start()
        await compact(db, month(today))
        await tx.rollback()
        assert await db.fetchval('SELECT EXISTS (SELECT FROM cold.hot WHERE day = $1)', today)
    other = await connect(work)
    try:
        async with other.transaction(readonly=True, isolation='repeatable_read'):
            old = await read(other, 'cold', archive_points, today)
            async with db.transaction():
                await compact(db, month(today))
            assert await other.fetchval('SELECT EXISTS (SELECT FROM cold.hot WHERE day = $1)', today)
            assert old == await read(other, 'cold', archive_points, today)
        async with db.transaction():
            await compact(db, month(today))  # повтор після commit
    finally:
        await other.close()
    assert not await db.fetchval('SELECT EXISTS (SELECT FROM cold.hot)')
    assert await read(db, 'plain', archive_points, today) == await read(db, 'cold', archive_points, today)
    async with db.transaction():
        await unpack(db, month(today))
    async with db.transaction():
        await unpack(db, month(today))
    assert not await db.fetchval('SELECT EXISTS (SELECT FROM cold.blocks WHERE month = $1)', month(today))
    assert await read(db, 'plain', archive_points, today) == await read(db, 'cold', archive_points, today)

    if native is not None:
        assert await read(native, 'plain', archive_points, today) == await read(db, 'plain', archive_points, today)
        assert await read(native, 'plain', graph, today, SAMPLE) == await read(db, 'plain', graph, today, SAMPLE)
        await limits(native, 180, 91)
    await limits(db, 180, 91)
    assert not await db.fetchval('SELECT valid FROM weekly.state')
    await parity()
    assert await retention._prune_prices(db, today, 10000) > 0
    await prune_cold(db, today)
    retained = await read(db, 'plain', archive_points, today)
    assert retained == await read(db, 'cold', archive_points, today)
    if native is not None:
        assert await retention._prune_prices(native, today, 10000) > 0
        assert retained == await read(native, 'plain', archive_points, today)
        await native.execute('TRUNCATE public.prices; DELETE FROM settings')
    for scope, (_, _, cutoff) in cutoff_keys.items():
        assert [p.day for p in retained if p.scope_id == scope] == [today - cutoff * DAY]
    assert not await db.fetchval("SELECT EXISTS (SELECT FROM cold.blocks WHERE month = '2024-02-01')")
    assert await digest(db, 'plain', today, work / 'plain.gz') == await digest(db, 'cold', today, work / 'cold.gz')
    for f in ('plain.gz','cold.gz'):
        (work / f).unlink()
    await db.execute('TRUNCATE public.prices, cold.hot, cold.changes, cold.blocks, weekly.summary')
    await db.execute('DELETE FROM settings')
    for connection in (db, native) if native else (db,):
        await connection.execute("DELETE FROM products WHERE chain = 'silpo' AND product_id = ANY($1::text[])",
                                 ['edge', seller1, seller2])
    print('edge_cases=pass logical_points_graph_http_verdict_import_retention_rollover_weekly_fallback', flush=True)


# Незалежне від способу зберігання джерело синтетичних фактів. p відсотків
# переходів обчислюється за сусідніми календарними днями повного ряду; у рідкому
# варіанті пропускаємо точки після побудови ряду, не переносимо ціни на прогалини.
SEED = """
INSERT INTO {table} ({fields})
SELECT 'silpo:' || lpad(i::text, 6, '0'), 's' || s, day, price,
       CASE WHEN (i + s) % 3 = 0 THEN price + 35 END,
       (day + time '12:17') AT TIME ZONE 'Europe/Kyiv', i % 97 = 0,
       CASE WHEN i % 5 = 0 THEN 'watch' ELSE 'catalog' END,
       CASE WHEN i % 21 = 0 THEN '2+1' END, 'kg',
       jsonb_build_object('gtin', lpad(i::text, 13, '0'), 'size_value', '900', 'size_unit', 'g', 'family', 'sample'),
       CASE WHEN i % 21 = 0 THEN '{"text":"2+1","terms":[{"kind":"two_plus_one","unit":"piece","threshold":null,"max_bundles":2}]}'::jsonb END,
       CASE WHEN i % 15 = 0 THEN jsonb_build_array(jsonb_build_object('minimum','1','maximum',NULL,
                     'step','1','unit','piece','pack_size','1','price',price::text,'mode','all')) ELSE '[]'::jsonb END,
       i % 5 = 0, true
FROM generate_series($1::int, $2::int) i CROSS JOIN generate_series(1, $3::int) s
CROSS JOIN (SELECT $4::date + g AS day FROM generate_series(0, $5::date - $4::date - 1) g) date_series
CROSS JOIN LATERAL (SELECT 50.00 + ((day - DATE '2020-01-01')*$6::int + i + s)/100 % 91 AS price) state
WHERE (NOT $7::boolean OR (day - DATE '2020-01-01' + i + s) % 7 IN (0, 2))
  AND (i % 20 <> 0 OR (day - DATE '2020-01-01' + i) % 180 < 18)
"""


async def load(db, variant, sku, stores, horizon, change, sparse):
    start = ANCHOR - horizon * DAY
    while start < ANCHOR:
        stop = min(next_month(start), ANCHOR)
        for first in range(1, sku + 1, 1024):
            last = min(first + 1023, sku)
            async with db.transaction():
                if variant == 'cold' and stop <= month(ANCHOR):
                    await stage(db)
                    table = 'pg_temp.prices'
                else:
                    table = 'cold.hot' if variant == 'cold' else 'public.prices'
                await db.execute(SEED.replace('{table}', table).replace('{fields}', SEED_FIELDS),
                                 first, last, stores, start, stop, change, sparse)
                if table == 'pg_temp.prices':
                    await db.execute('SELECT cold.pack($1)', month(start))
        start = stop


async def p95(call, repetitions, *, digits=3):
    samples = []
    for _ in range(repetitions):
        start = perf_counter()
        await call()
        samples.append(perf_counter() - start)
    ms = 1000 * sorted(samples)[ceil(.95 * len(samples)) - 1]
    return ms if digits is None else round(ms, digits)


async def compress_native(db, today):
    # Запускаємо фізичне стиснення штатним API за синтетичним календарем,
    # а не native job за настінною датою, яка зробила б увесь ряд холодним.
    rows = await db.fetch("""
        SELECT radar_ts_api.compress_chunk(format('%I.%I', chunk_schema, chunk_name)::regclass)
        FROM timescaledb_information.chunks
        WHERE hypertable_schema = 'public' AND hypertable_name = 'prices' AND NOT is_compressed
            AND (range_end AT TIME ZONE 'UTC')::date <= $1::date - 14
        """, today)
    return len(rows)


async def size(db, variant):
    if variant == 'timescale':
        row = await db.fetchrow("""
            SELECT sum(total_bytes)::bigint, sum(index_bytes)::bigint
            FROM radar_ts_api.hypertable_detailed_size('public.prices')
            """)
        return dict(zip(('history_bytes', 'index_bytes'), row, strict=True))
    names = ['public.prices'] if variant == 'plain' else ['cold.hot', 'cold.blocks', 'cold.changes']
    result = await db.fetchrow('''SELECT sum(pg_total_relation_size(n::regclass))::bigint,
                                       sum(pg_indexes_size(n::regclass))::bigint
                                FROM unnest($1::text[]) n''', names)
    return dict(zip(('history_bytes','index_bytes'), result, strict=True))


async def lsn(db):
    return await db.fetchval('SELECT pg_current_wal_insert_lsn()')


async def weekly_page(db, keys, *, hybrid):
    histories = await batch(db, keys, ANCHOR)
    with_public_history = len(histories)
    for key in keys:
        histories.setdefault(key, [])
    offers = {key: offer(key, ANCHOR) for key in histories}
    requests = list(windows(histories, offers, ANCHOR))
    summaries = (await weekly_windows(db, histories, requests, ANCHOR) if hybrid
                 else exact_windows(histories, requests))
    evaluations = {key: evaluate(offers[key], history, today=ANCHOR) for key, history in histories.items()}
    return with_public_history, requests, summaries, evaluations


async def weekly_reads(work, sweep, first_page):
    # Інструментуємо реальне виконання на окремому з'єднанні, не повторюємо
    # SELECT під EXPLAIN і не включаємо інструментування у вимір часу.
    db = await connect(work)
    variants = (('exact', False), ('hybrid', True))
    try:
        # Поза виміром: asyncpg вивчає типи (зокрема date[]) при першому
        # використанні, як і в неінструментованому прогріві.
        for _, hybrid in variants:
            await sweep(db, hybrid, (first_page,))
        try:
            await db.execute("LOAD 'auto_explain'")
        except asyncpg.UndefinedFileError:
            return {name: {'logical_read_blocks': None, 'read_measurement': 'module_unavailable'}
                    for name, _ in variants}
        await db.execute("""
            SET client_min_messages = notice;
            SET auto_explain.log_level = notice;
            SET auto_explain.log_analyze = on;
            SET auto_explain.log_buffers = on;
            SET auto_explain.log_timing = off;
            SET auto_explain.log_format = json;
            SET auto_explain.log_min_duration = 0;
            """)

        async def measure(hybrid):
            plans = []
            statements = 0

            def count(record):
                nonlocal statements
                if record.query.lstrip().startswith(('SELECT ', 'WITH ')):
                    statements += 1

            def notice(_, message):
                _, separator, payload = message.message.partition('plan:\n')
                if separator:
                    plans.append(json.loads(payload)['Plan'])

            db.add_log_listener(notice)
            try:
                with db.query_logger(count):
                    await sweep(db, hybrid)
            finally:
                db.remove_log_listener(notice)
            blocks = logical_read_blocks(plans, statements)
            return {'logical_read_blocks': blocks, 'statements': statements, 'plans': len(plans),
                    'read_measurement': 'auto_explain' if blocks is not None else 'incomplete'}

        return {name: await measure(hybrid) for name, hybrid in variants}
    finally:
        await db.close()


async def week_bench(db, work, pairs, full):
    refresh_lsn = await lsn(db)
    start = perf_counter()
    await refresh_weekly(db, ANCHOR, utc_at(ANCHOR))
    refresh_ms = (perf_counter() - start) * 1000
    refresh_wal = (await lsn(db)) - refresh_lsn
    week_bytes = await db.fetchval("SELECT pg_total_relation_size('weekly.summary') + pg_total_relation_size('weekly.state')")
    base_bytes = (await size(db, 'plain'))['history_bytes']
    # Тут public.prices містить лише посів поточного випадку матриці.
    with_history = await db.fetchval('SELECT count(*) FROM (SELECT DISTINCT product_key, scope_id FROM public.prices) p')
    # Малий випадок вправляє кілька пакетів, включно з неповним останнім.
    page_size = PAGE if full else 7
    pages = [set(pairs[i:i + page_size]) for i in range(0, len(pairs), page_size)]

    async def sweep(connection, hybrid, batches=pages):
        for keys in batches:
            async with connection.transaction(readonly=True, isolation='repeatable_read'):
                await weekly_page(connection, keys, hybrid=hybrid)

    # Спочатку підтверджуємо підсумки й вердикти для кожної пари в одному знімку.
    with_public_history = 0
    for keys in pages:
        async with db.transaction(readonly=True, isolation='repeatable_read'):
            exact = await weekly_page(db, keys, hybrid=False)
            if exact != await weekly_page(db, keys, hybrid=True):
                raise AssertionError('Непаритетний тижневий результат')
            with_public_history += exact[0]
    traces = {}
    for name, hybrid in (('exact', False), ('hybrid', True)):
        async def timed():
            await sweep(db, hybrid)

        traces[name] = {'sweep_p95_ms': await p95(timed, 7 if full else 3, digits=None)}
    reads = await weekly_reads(work, sweep, pages[0])
    for name in traces:
        traces[name].update(reads[name])
    exact, hybrid = traces['exact'], traces['hybrid']
    evidence = d4_evidence(with_history, base_bytes, week_bytes, exact['sweep_p95_ms'], hybrid['sweep_p95_ms'],
                           exact['logical_read_blocks'], hybrid['logical_read_blocks'], parity=True)
    for trace in traces.values():
        trace['sweep_p95_ms'] = round(trace['sweep_p95_ms'], 3)
    print(json.dumps({'weekly': {'pairs': len(pairs), 'pairs_with_history': with_history,
                               'pairs_with_public_history': with_public_history, 'batches': len(pages),
                               'base_bytes': base_bytes, 'bytes': week_bytes, 'refresh_ms': round(refresh_ms, 3),
                               'refresh_wal_bytes': refresh_wal, 'synthetic_d4': evidence, **traces}}), flush=True)
    await db.execute('TRUNCATE weekly.summary')


async def allocated(work):
    task = await asyncio.create_subprocess_exec('/usr/bin/du', '-sB1', str(work), stdout=asyncio.subprocess.PIPE)
    out, _ = await task.communicate()
    if task.returncode:
        raise OSError('Не вдалося виміряти фізично виділені блоки')
    return int(out.split()[0])


async def matrix(plain, work, mode, native=None):
    from itertools import product

    full = mode == 'full'
    sku = 30_000 if full else 12
    cases = ([(91, 5, True, 2)] if mode == 'mini' else
             product((91, 180), (0, 5, 20, 100), (False, True), (2, 4)))
    variants = [('plain', plain), ('cold', plain)]
    if native is not None:
        variants.append(('timescale', native))
    ids = [f'{i:06}' for i in range(1, sku + 1)]
    for connection in (plain, native) if native else (plain,):
        await add_products(connection, ids)
    for horizon, change, sparse, stores in cases:
        all_pairs = [(f'silpo:{i:06}', f's{s}') for i in range(1,sku+1) for s in range(1,stores+1)]
        # Детермінована суміш розмірів запитів, а не N+1; ті самі пакети для обох варіантів.
        stride = max(1, len(all_pairs) // 27)
        read_pages = [set(all_pairs[i:i+n]) for i,n in zip(range(0,len(all_pairs),stride),
                      (1, 24, PAGE)*10)]
        checks = {}
        result = {}
        for v, db in variants:
            await limits(db, horizon + 30, horizon)
            base = await allocated(work)
            peak = base
            async def sample():
                nonlocal peak
                while True:
                    peak = max(peak, await allocated(work))
                    await asyncio.sleep(.25)
            sampler = asyncio.create_task(sample())
            try:
                start = perf_counter()
                await load(db, v, sku, stores, horizon, change, sparse)
                compressed = await compress_native(db, ANCHOR) if v == 'timescale' else None
                if v == 'timescale' and not compressed:
                    raise RuntimeError('У вибірці TimescaleDB немає стиснених чанків')
                await db.execute('ANALYZE cold.hot; ANALYZE cold.blocks; ANALYZE cold.changes'
                                 if v == 'cold' else 'ANALYZE public.prices')
                build_ms = (perf_counter() - start) * 1000
                # Не зараховуємо контрольний weekly-журнал у довгострокове місце D10.
                if v == 'plain' and (horizon,change,sparse,stores) == ((180,5,False,2) if full else (91,5,True,2)):
                    sampler.cancel()
                    await asyncio.gather(sampler, return_exceptions=True)
                    await week_bench(db, work, all_pairs, full)
                    sampler = asyncio.create_task(sample())
                sizes = await size(db, v)
                dest = work / f'{v}.gz'
                archive_start = perf_counter()
                before_digest = await digest(db, v, ANCHOR, dest)
                archive_ms = 1000*(perf_counter() - archive_start)
                gzip_size = dest.stat().st_size
                dest.unlink()
                groups = iter(read_pages * 2)
                async def query():
                    return await read(db, v, batch, next(groups), ANCHOR)
                await query()  # прогрів
                r95 = await p95(query, len(read_pages))
                graph_keys = (min(page) for page in read_pages)
                async def graph_query():
                    return await read(db, v, graph, ANCHOR, next(graph_keys))
                graph_p95 = await p95(graph_query, len(read_pages))
                await db.execute('CHECKPOINT')
                before_lsn = await lsn(db)
                write = cold_write if v == 'cold' else plain_write
                # Одна доба нового збору у пакетах зі справжнім merge. Календарні
                # прогалини та зміни визначаються тим самим генератором, що й історія.
                write_start = perf_counter()
                for i in range(0, len(all_pairs), PAGE):
                    pages = all_pairs[i:i+PAGE]
                    start_id = int(pages[0][0].split(':')[1])
                    end_id = int(pages[-1][0].split(':')[1])
                    # Одна транзакція бере лише синтетичний буфер; мережі немає.
                    async with db.transaction():
                        await stage(db)
                        await db.execute(SEED.replace('{table}', 'pg_temp.prices').replace('{fields}', SEED_FIELDS),
                                         start_id, end_id, stores, ANCHOR, ANCHOR + DAY, change, sparse)
                        points = [_daily_point(row) for row in await db.fetch(f'SELECT {FIELDS} FROM pg_temp.prices')
                                  if (row['product_key'],row['scope_id']) in pages]
                    await write(db, points, ANCHOR)
                acquire_ms = (perf_counter() - write_start) * 1000
                clean_start = perf_counter()
                if v != 'cold':
                    while await retention._prune_prices(db, ANCHOR, 10_000) == 10_000:
                        pass
                else:
                    await prune_cold(db, ANCHOR)
                clean_ms = (perf_counter() - clean_start)*1000
                wal_bytes = (await lsn(db)) - before_lsn
                after_digest = await digest(db, v, ANCHOR, dest)
                rollover_metrics = {}
                if v == 'cold':
                    await db.execute('CHECKPOINT')
                    roll_lsn = await lsn(db)
                    roll_start = perf_counter()
                    async with db.transaction():
                        await compact(db, month(ANCHOR))
                    rollover_metrics = dict(rollover_ms=round(1000*(perf_counter() - roll_start), 3),
                                            rollover_wal_bytes=(await lsn(db)) - roll_lsn)
                    if await digest(db, v, ANCHOR, dest) != after_digest:
                        raise AssertionError('Ротація змінила логічний потік')
                peak = max(peak, await allocated(work))
                dest.unlink()
                checks[v] = before_digest, after_digest
                horizons = {}
                if horizon == 180:
                    for years in (1, 3, 5):
                        projected_days = (ANCHOR - ANCHOR.replace(year=ANCHOR.year-years)).days
                        horizons[str(years)] = round(sizes['history_bytes'] * projected_days / horizon)
                result[v] = dict(**sizes, **rollover_metrics, build_ms=round(build_ms,3), history_p95_ms=r95,
                    graph_p95_ms=graph_p95, archive_ms=round(archive_ms,3), gzip_bytes=gzip_size,
                    synthetic_collection_ms=round(acquire_ms,3), cleanup_ms=round(clean_ms,3), wal_bytes=wal_bytes,
                    cluster_peak_allocated_bytes=peak, cluster_delta_peak_bytes=peak-base, compressed_chunks=compressed,
                    linear_history_projection_bytes=horizons)
            finally:
                sampler.cancel()
                await asyncio.gather(sampler, return_exceptions=True)
            if v != 'cold':
                await db.execute('TRUNCATE public.prices')
            else:
                await db.execute('TRUNCATE cold.hot, cold.changes, cold.blocks')
            await db.execute('CHECKPOINT')
        if any(check != checks['plain'] for check in checks.values()):
            raise AssertionError('Логічний історичний потік відрізняється')
        block = result['cold']
        comparisons = {}
        for name in ('plain', 'timescale') if native else ('plain',):
            daily = result[name]
            saving = 100*(1-block['history_bytes']/daily['history_bytes'])
            read_cost = 100*(block['history_p95_ms']/daily['history_p95_ms']-1)
            graph_cost = 100*(block['graph_p95_ms']/daily['graph_p95_ms']-1)
            wal_cost = 100*(block['wal_bytes']/daily['wal_bytes']-1)
            roll_wal_cost = 100*((block['wal_bytes'] + block['rollover_wal_bytes'])/daily['wal_bytes']-1)
            comparisons[name] = dict(savings_pct=saving, p95_regression_pct=read_cost,
                graph_p95_regression_pct=graph_cost, wal_regression_pct=wal_cost,
                rollover_wal_regression_pct=roll_wal_cost)
        print(json.dumps(dict(horizon=horizon, change=change, sparse=sparse, stores=stores, pairs=len(all_pairs),
            logical_digest=checks['plain'], **result, compared_to=comparisons, gate_6_6='not_evaluated')), flush=True)


async def connect(work, name='postgres'):
    # Один клієнт почергово читає таблицю і view з однаковим іменем та різним search_path.
    db = await asyncpg.connect(host=str(work), port=PORT, user='radar_history', database=name,
                               command_timeout=900, statement_cache_size=0, server_settings={'timezone': 'UTC'})
    await db.set_type_codec('jsonb', schema='pg_catalog', encoder=json.dumps, decoder=json.loads)
    return db


async def main(work, mode, backend):
    # Не приймаємо DSN/ім'я БД/порт від викликача, не довіряємо PGHOST і ~/.pgpass.
    st = work.stat()
    if (work.parent != Path('/tmp') or not work.name.startswith('radar-history.') or work.is_symlink()
            or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700
            or not stat.S_ISSOCK((work / f'.s.PGSQL.{PORT}').stat().st_mode)):
        raise RuntimeError('Потрібен приватний сокет у тимчасовому каталозі засобу запуску')
    if mode == 'full' and (fs := os.statvfs(work)).f_bavail * fs.f_frsize < 12 * 1024**3:
        raise RuntimeError('Для повної синтетичної матриці потрібно щонайменше 12 ГіБ у /tmp')
    db = await connect(work)
    try:
        if (await db.fetchval('SHOW data_directory') != str(work / 'pg')
                or await db.fetchval('SELECT inet_server_addr()') is not None
                or await db.fetchval('SHOW fsync') != 'on'
                or await db.fetchval('SHOW full_page_writes') != 'on'
                or await db.fetchval('SHOW synchronous_commit') != 'on'):
            raise RuntimeError('Не ізольований штатний PostgreSQL з WAL')
        clock = ManualClock(utc_at(date(2025, 2, 5)))
        async with AsyncExitStack() as stack:
            daily = await stack.enter_async_context(application_db(work, clock, 'public'))
            assert daily.history_storage == 'postgresql', daily.history_storage
            sql = Path(__file__).with_suffix('.sql').read_text(encoding='utf-8')
            await db.execute(sql)
            native = native_app = None
            if backend == 'timescale':
                native_app = await stack.enter_async_context(application_db(work, clock, 'public', 'radar_timescale'))
                if native_app.history_storage != 'timescaledb':
                    raise RuntimeError(f'TimescaleDB недоступна: {native_app.history_storage_reason}')
                native = await connect(work, 'radar_timescale')
                stack.push_async_callback(native.close)
                version = await native.fetchval("SELECT extversion FROM pg_extension WHERE extname = 'timescaledb'")
                print(json.dumps({'timescale': 'active', 'version': version}), flush=True)
            await online_churn(db, daily, clock, work, native=native_app)
            await edge_cases(db, work, native=native)
            if mode != 's1':
                await matrix(db, work, mode, native=native)
    finally:
        await db.close()


if __name__ == '__main__':
    if len(sys.argv) != 4 or sys.argv[2] not in ('s1', 'mini', 'matrix', 'full') or sys.argv[3] not in ('plain', 'timescale'):
        raise SystemExit('Використовуйте tools/measure-catalog-history.sh s1|mini|matrix|full')
    asyncio.run(main(Path(sys.argv[1]), sys.argv[2], sys.argv[3]))
