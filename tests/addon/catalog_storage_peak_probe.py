"""Explicit local probe; run tools/catalog-storage-peak.sh (not collected by CI)."""

import asyncio
import json
import os
from collections import Counter
from dataclasses import asdict
from datetime import timedelta
from pathlib import Path
from time import perf_counter

import asyncpg

from price_radar.app.catalog.capacity import (
    HostLimit, Root, Target, configure_storage, plan_window, storage_gate, storage_reserve,
)
from price_radar.app.catalog.publication import publication_rows_sql, read_publication
from price_radar.app.history.reader import iter_archive
from price_radar.app.history.storage import write_page
from price_radar.app.server import DATABASE
from test_catalog_publication import current, point, target, visible
from test_catalog_worker import enable, page, product, route, setup, until
from test_silpo import LOCAL

PAGE_SIZE = 100  # The existing Silpo replay response and adapter's limit.


async def command(*args):
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    stdout, stderr = await proc.communicate()
    assert proc.returncode == 0, f'{args[0]}: {stderr.decode()}'
    return stdout


class Footprint:
    def __init__(self, directory):
        self.directory = directory
        self.dump = directory / 'snapshot.dump'
        self.stages = {}
        self.peak = self.peak_without_dump = self.samples = 0

    async def sample(self):
        disk = int((await command('du', '-s', '-B1', str(self.directory))).split()[0])
        # du rounds to allocated blocks, so subtract allocated rather than apparent size.
        dump = self.dump.stat().st_blocks * 512 if self.dump.exists() else 0
        self.samples += 1
        self.peak = max(self.peak, disk)
        self.peak_without_dump = max(self.peak_without_dump, disk - dump)
        return disk

    async def monitor(self, stop):
        while not stop.is_set():
            await self.sample()
            await asyncio.sleep(0.02)

    async def mark(self, label, conn, schema, start_lsn):
        disk = await self.sample()
        db, wal_files, wal_written = await conn.fetchrow('''
            SELECT pg_database_size(current_database()), (SELECT sum(size)::bigint FROM pg_ls_waldir()),
                   pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1::text::pg_lsn)::bigint
        ''', start_lsn)
        relations = await conn.fetch('''
            SELECT relname, pg_relation_size(c.oid) AS heap_main, pg_indexes_size(c.oid) AS indexes,
                   CASE WHEN reltoastrelid = 0 THEN 0 ELSE pg_total_relation_size(reltoastrelid) END AS toast,
                   pg_total_relation_size(c.oid) AS total
            FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = $1 AND c.relkind IN ('r', 'm') ORDER BY relname
        ''', schema)
        sizes = {name: dict(row) for row in relations if (name := row['relname'])}
        for row in sizes.values():
            del row['relname']
        self.stages[label] = dict(disk=disk, database=db, wal_files=wal_files, wal_written=wal_written, relations=sizes)


def replies_for(size, generation):
    def sku(index):
        if generation == 2 and index == 1:
            return product(index, title='Контрольний товар 250 г', displayRatio='250г', price=109, oldPrice=199, stock=5)
        return product(index, title=f'Контрольний товар {index} 300 г', displayRatio='300г', price=120, stock=5)

    return {route(offset=offset): page(*(sku(index) for index in range(offset + 1, min(size, offset + PAGE_SIZE) + 1)),
                                      offset=offset, total=size)
            for offset in range(0, size, PAGE_SIZE)}


def ident(name):
    return '"' + name.replace('"', '""') + '"'


async def snapshot(conn, schema):
    tables = await conn.fetch('''SELECT tablename FROM pg_tables WHERE schemaname=$1 ORDER BY tablename''', schema)
    values = {}
    for (table,) in tables:
        relation = f'{ident(schema)}.{ident(table)}'
        values[table] = [r[0] for r in await conn.fetch(f'''
            SELECT to_jsonb(t)::text FROM {relation} t ORDER BY to_jsonb(t)::text COLLATE "C"
        ''')]
    sequences = {}
    for (name,) in await conn.fetch('SELECT sequencename FROM pg_sequences WHERE schemaname=$1', schema):
        sequences[name] = tuple(await conn.fetchrow(f'SELECT last_value, is_called FROM {ident(schema)}.{ident(name)}'))
    indexes = await conn.fetch('''
        SELECT indexrelid::regclass::text AS name, pg_get_indexdef(indexrelid), indisready, indisvalid
        FROM pg_index JOIN pg_class c ON c.oid=indrelid JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE n.nspname=$1 ORDER BY name
    ''', schema)
    return values, sequences, [tuple(r) for r in indexes]


async def projections(conn, clock):
    publication = await read_publication(conn, 'silpo', LOCAL)
    rows = await conn.fetch(publication_rows_sql(), clock.now(), [target(publication)])
    async with conn.transaction():
        history = [p async for p in iter_archive(conn, today=clock.today())]
    return dict(publication), sorted(map(dict, rows), key=lambda r: r['product_key']), history


async def measured_roots(conn, run_id, pages):
    # Silpo uses one flat offset stream, so the verified provider total is on
    # the complete run rather than on individual catalog_pages receipts.
    row = await conn.fetchrow('''
        SELECT r.total AS count, sum(p.received) AS received, count(*) AS pages,
               max(p.received) AS page_size
        FROM catalog_runs r JOIN catalog_pages p ON p.run_id=r.id
        WHERE r.id=$1 AND p.root='' GROUP BY r.id
    ''', run_id)
    assert row and row['count'] == row['received'] and row['pages'] == pages and row['page_size'] == PAGE_SIZE
    return [dict(row)]


async def forecast(conn, clock, roots, reserve, reference_quota):
    # Intentionally constrained control policies, not latency or budget of a real host.
    now = clock.now() + timedelta(days=1)
    end = now + timedelta(seconds=3)
    known = Target('fixture', 'fixture-host', now, end, 1, [Root(r['count'], r['page_size']) for r in roots])
    unknown = Target('unmeasured', 'fixture-host', now, end, 1, None)
    plan = await plan_window(conn, window_start=now, window_end=end, now=now, schedule_revision=1,
                             targets=[known, unknown], remaining_attempts=2, host_limits={'fixture-host': HostLimit(1)})
    assert plan.targets['unmeasured'].reason == 'count_unknown'
    assert plan.targets['unmeasured'].expected_attempts is None
    assert await storage_gate(conn) is None  # generous quota used to collect the sample
    # Use the current live size: plan_window may have physically extended its tables.
    used = await conn.fetchval('SELECT pg_database_size(current_database())')
    needed = used + reserve
    quota = needed if reference_quota is None else reference_quota
    await configure_storage(conn, quota_bytes=quota, reserve_bytes=reserve)
    # Include any extension caused by writing the new quota as well.
    used = await conn.fetchval('SELECT pg_database_size(current_database())')
    deficit = max(0, used + reserve - quota)
    reason = await storage_gate(conn)
    assert reason == ('storage_insufficient' if deficit else None)
    assert plan.targets['fixture'].expected_pages == sum(r['pages'] for r in roots)
    return dict(fixture=asdict(plan.targets['fixture']), unmeasured=asdict(plan.targets['unmeasured']),
                disk=dict(quota=quota, database=used, reserve=reserve, deficit=deficit, reason=reason))


async def test_catalog_storage_peak(open_client, postgres_dsn, clock, schema):
    trial = os.environ['CATALOG_PEAK_TRIAL']
    directory = Path(os.environ['CATALOG_PEAK_RUN'])
    assert os.environ['PGHOST'] == '127.0.0.1' and os.environ['PGPORT'] == '55450'
    assert Path(os.environ['PGDATA']).parent == directory and directory.parent.parent == Path('/tmp')
    size = {'control': 101, 'doubled': 202, 'no-package': 101}[trial]
    package = trial != 'no-package'
    footprint = Footprint(directory)
    app, transport, replies = await setup(open_client, postgres_dsn, clock, directory / 'addon', replies_for(size, 1))
    stop = asyncio.Event()
    monitor = asyncio.create_task(footprint.monitor(stop))
    conn = await asyncpg.connect(postgres_dsn, server_settings={'search_path': schema, 'timezone': 'UTC'})
    await conn.set_type_codec('jsonb', schema='pg_catalog', encoder=json.dumps, decoder=json.loads)
    try:
        version, wal, fsync, fpi, sync = await conn.fetchrow('''
            SELECT version(), current_setting('wal_level'), current_setting('fsync'),
                current_setting('full_page_writes'), current_setting('synchronous_commit')
        ''')
        assert (wal, fsync, fpi, sync) == ('replica', 'on', 'on', 'on')
        await conn.execute('CHECKPOINT')
        start_lsn = await conn.fetchval('SELECT pg_current_wal_insert_lsn()::text')
        await footprint.mark('baseline', conn, schema, start_lsn)
        await enable(app, catalog_analysis_enabled=True, package_history_enabled=package)
        first = await until(app, clock, lambda entry: entry['state'] == 'complete')
        old_pub = await current(app)
        first_id = old_pub['run_id']
        assert len(await visible(app, clock.now(), target(old_pub))) == size
        roots = await measured_roots(conn, first_id, first['pages'])
        await footprint.mark('first', conn, schema, start_lsn)

        # Exactly 14 preceding days for one SKU (including the first publication).
        async with app.app[DATABASE].acquire() as writer, writer.transaction():
            await write_page(writer, [point(1, LOCAL, clock.now() - timedelta(days=i), 120) for i in range(1, 14)],
                             retention_day=clock.today())
        second_replies = replies_for(size, 2)
        last_route = next(reversed(second_replies))
        blocked = asyncio.get_running_loop().create_future()
        replies.update(second_replies)
        replies[last_route] = blocked
        clock.advance(timedelta(days=1))
        await until(app, clock, lambda entry: transport.requests.count(last_route) == 2
                    and entry['pages'] == first['pages'] - 1)
        assert (await current(app))['run_id'] == first_id
        assert await conn.fetchval('SELECT count(DISTINCT run_id) FROM catalog_snapshot') == 2
        await footprint.mark('two_in_progress', conn, schema, start_lsn)
        blocked.set_result(second_replies[last_route])
        second = await until(app, clock, lambda entry: entry['state'] == 'complete' and entry['last_complete'] == clock.today().isoformat())
        new_pub = await current(app)
        assert new_pub['run_id'] != first_id
        assert await measured_roots(conn, new_pub['run_id'], second['pages']) == roots
        recent = await visible(app, clock.now(), target(new_pub))
        assert len(recent) == size and recent['silpo:1']['evaluation']['history_days'] == 14
        assert recent['silpo:1']['verdict'] == 'fake' and recent['silpo:1']['card']['size_value'] == 250
        for table in ('catalog_snapshot', 'catalog_members'):
            rows = await conn.fetch(f'SELECT run_id, count(*) FROM {table} GROUP BY run_id ORDER BY run_id')
            assert [tuple(row) for row in rows] == [(first_id, size), (new_pub['run_id'], size)]
        await app.close()
        await footprint.mark('second', conn, schema, start_lsn)

        started = perf_counter()
        await command('pg_dump', '--format=custom', '--schema', schema, '--file', str(footprint.dump), '--dbname', 'catalog_peak_source')
        dump_seconds = perf_counter() - started
        await footprint.mark('dump', conn, schema, start_lsn)
        await command('createdb', 'catalog_peak_restored')
        started = perf_counter()
        await command('pg_restore', '--exit-on-error', '--single-transaction', '--dbname', 'catalog_peak_restored', str(footprint.dump))
        restore_seconds = perf_counter() - started
        restore = await asyncpg.connect(host=os.environ['PGHOST'], port=55450, database='catalog_peak_restored',
                                        user='postgres',
                                        server_settings={'search_path': schema, 'timezone': 'UTC'})
        await restore.set_type_codec('jsonb', schema='pg_catalog', encoder=json.dumps, decoder=json.loads)
        try:
            await footprint.mark('restored', restore, schema, start_lsn)
            expected = await snapshot(conn, schema)
            actual = await snapshot(restore, schema)
            for table, data in expected[0].items():
                assert actual[0][table] == data, table
            assert actual[0].keys() == expected[0].keys()
            assert actual[1:] == expected[1:] and all(index[-2:] == (True, True) for index in actual[2])
            pub, offers, history = await projections(conn, clock)
            assert await projections(restore, clock) == (pub, offers, history)
            assert len(history) == 2 * size + 13 and all(p.catalog_seen and not p.watch_seen for p in history)
            packages = Counter(str(p.facts.package['size_value']) for p in history if p.facts.package is not None)
            assert bool(packages) == package and (not package or len(packages) == 2)
        finally:
            await restore.close()
        await footprint.sample()
    finally:
        stop.set()
        try:
            await monitor
        finally:
            await conn.close()

    baseline = footprint.stages['baseline']['disk']
    dump_bytes = footprint.dump.stat().st_size
    dump_allocated = footprint.dump.stat().st_blocks * 512
    reserve = storage_reserve(footprint.peak_without_dump - baseline, dump_allocated)
    reference_quota = None
    if trial != 'control':
        control = json.loads((directory.parent / 'control' / 'report.json').read_text())
        reference_quota = control['forecast']['disk']['quota']
    # Forecast data and quota probes must not contaminate the measured snapshot/WAL.
    async with asyncpg.create_pool(postgres_dsn, min_size=1, max_size=1,
                                   server_settings={'search_path': schema, 'timezone': 'UTC'}) as pool:
        async with pool.acquire() as planner:
            await planner.set_type_codec('jsonb', schema='pg_catalog', encoder=json.dumps, decoder=json.loads)
            capacity = await forecast(planner, clock, roots, reserve, reference_quota)
    if trial == 'doubled':
        assert capacity['fixture']['deficit_attempts'] == 1 and capacity['fixture']['deficit_seconds'] == 0.6
        assert capacity['disk']['deficit'] > 0
    if trial == 'control':
        assert capacity['fixture']['deficit_attempts'] == capacity['fixture']['deficit_seconds'] == capacity['disk']['deficit'] == 0
    detailed = {'prices', 'products', 'catalog_cards', 'catalog_runs', 'catalog_pages', 'catalog_page_fingerprints',
                'catalog_members', 'catalog_snapshot', 'catalog_evaluations', 'catalog_publications'}
    for stage in footprint.stages.values():
        tables = stage['relations']
        stage['all_user_relations'] = {key: sum(row[key] for row in tables.values())
                                       for key in ('heap_main', 'indexes', 'toast', 'total')}
        stage['relations'] = {name: row for name, row in tables.items() if name in detailed}
    report = dict(trial=trial, version=version, sku=size, roots=roots, history=len(history), packages=packages,
                  equivalent=dict(tables=len(actual[0]), sequences=len(actual[1]), indexes=len(actual[2]),
                                  publication_rows=len(offers), daily_points=len(history)),
                  stages=footprint.stages, samples=footprint.samples, observed_disk_peak=footprint.peak,
                  observed_disk_peak_without_dump=footprint.peak_without_dump, reserve_above_baseline=reserve,
                  conservative_disk_budget=baseline + reserve, dump_bytes=dump_bytes, dump_allocated=dump_allocated,
                  dump_seconds=round(dump_seconds, 3), restore_seconds=round(restore_seconds, 3), forecast=capacity)
    (directory / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
