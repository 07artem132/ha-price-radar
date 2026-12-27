import asyncio
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial
import json
from shutil import disk_usage
from threading import Event
from time import perf_counter
from uuid import uuid4

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
import pytest


from price_radar.app.bootstrap import Admission, canonical_json, decode_json, parse_record, reference_entry
from price_radar.app.bootstrap_build import build_release
from price_radar.app.bootstrap_import import BootstrapService, archive_plan
from price_radar.app.bootstrap_records import daily_point
from price_radar.app.bootstrap_store import LocalBootstrapStore
from price_radar.app.catalog.runs import Runs
from price_radar.app.catalog.scope import taxonomy_version
from price_radar.app.catalog.taxonomy import CATEGORIES
from price_radar.app.clock import ManualClock
from price_radar.app.history.storage import write_page
from price_radar.app.providers.base import Offer
from price_radar.app.reference.public import read_history
from price_radar.app.reference.storage import write_page as write_reference
from price_radar.app.server import DATABASE, DISCOVERY, REFERENCE_SESSION
from price_radar.app.http import HttpResponse, ReplayTransport
from test_avrora import LOCAL as AVRORA_LOCAL
from test_catalog_access import ADMIN, ROLE, SETTINGS, _panel
from test_catalog_worker import choose, page, route, rows, setup
from test_store_discovery import body
from test_silpo import LOCAL


_DAY = date(2025, 1, 18)
_SEEN = '2025-01-17T22:31:45.123456+00:00'  # 18 січня у Києві
_GTIN = '4820000195461'
_ADMISSIONS = {
    'test-catalog': Admission('B', 'https://catalog.example.invalid/', 'Синтетичні ціни', 'test-only', 'test-v1',
                              (('silpo', LOCAL, 'kyiv'), ('avrora', '*', 'kyiv'), ('avrora', AVRORA_LOCAL, 'kyiv'))),
    'minfin': Admission('C', 'https://index.minfin.com.ua/', 'Синтетичний довідковий факт', 'test-only', 'test-v1',
                        (('silpo', 'city:kyiv', 'kyiv'),)),
    'test-analog': Admission('D', 'https://analog.example.invalid/', 'Синтетичне порівняння', 'test-only', 'test-v1',
                             (('silpo', 'city:kyiv', 'kyiv'),)),
    'test-stat': Admission('E', 'https://stat.example.invalid/', 'Синтетична статистика', 'test-only', 'test-v1',
                           (('stat', 'UA', 'ua'),)),
}


def _entry(record, *, row_id, category=None, revision=None, evidence='exact_public'):
    return {**({'currency': 'UAH'} if record['type'] in {'price', 'reference'} else {}),
            'level': 'B' if revision is None else 'C', 'source': record.get('source', 'test-catalog'),
            'geography': 'all' if record['type'] == 'product' else 'kyiv', 'input_sha256': 'a' * 64,
            'row_id': row_id, 'rules_version': 'test-v1', 'evidence': evidence, 'source_revision': revision,
            'category': category, 'record': record}


def _price(product, category, **overrides):
    return _entry(dict(type='price', product_key=f'silpo:{product}', scope_id=LOCAL, day=_DAY.isoformat(),
                       seen_at=_SEEN, watch_seen=False, catalog_seen=True, from_mcp=False, price='100',
                       winner_source='catalog') | overrides, category=category, row_id=f'price-{product}')


def _card(product, category):
    return _entry(dict(type='product', product_key=f'silpo:{product}', chain='silpo', product_id=product,
                       title=product, category=category, ean=_GTIN, last_seen=_SEEN), row_id=f'card-{product}')


def _reference(*, withdrawn=False):
    key = dict(source='minfin', gtin=_GTIN, chain='silpo', source_scope='city:kyiv',
               price_kind='retail', day=_DAY.isoformat())
    if withdrawn:
        return _entry(dict(key, type='tombstone'), row_id='withdrawn', revision=2, evidence='explicit_withdrawal')
    return _entry(dict(key, type='reference', price='31.20', fetched_at='2025-01-18T10:00:00+00:00',
                       source_updated_at=_SEEN, source_url='https://index.minfin.com.ua/synthetic/test',
                       category='honey'), row_id='source-line', revision=1, evidence='dated_source_file')


def _sign(root, key):
    for manifest in root.glob('*/manifest.json'):
        manifest.with_suffix('.json.sig').write_bytes(key.sign(manifest.read_bytes()))


def _release(root, key, records, *, revision=1, sources=None, base=None, schema=27, taxonomy=None):
    release = build_release(canonical_json(dict(
        format='price-radar-public-selection', version=1, revision=revision, schema_version=schema,
        released_on=(_DAY + timedelta(days=revision - 1)).isoformat(), source_revisions=sources or {},
        taxonomy_version=taxonomy or taxonomy_version({category.key: category.parent for category in CATEGORIES}),
        categories={'honey': 'Мед', 'buckwheat': 'Гречка', 'butter': 'Вершкове масло',
                    'dog_food': 'Корм для собак'}, records=records,
    )), root, admissions=_ADMISSIONS, base_directory=base, signing_key=key)
    assert not release.rejected
    return release


def _consumer(api, clock, directory=None, key=None, staging=None, *, session=None, admissions=_ADMISSIONS):
    discovery, db = api.app[DISCOVERY], api.app[DATABASE]
    chain_scopes = frozenset(chain.id for chain in discovery.registry.values() if chain.price_scope == 'chain')
    plan = archive_plan(Runs(db, discovery.policy, clock), chain_scopes=chain_scopes)
    repo = None if directory is None else LocalBootstrapStore(directory, key=key.public_key(), admissions=admissions,
                                                               staging=staging)
    return BootstrapService(db, clock, session_id=session or api.app[REFERENCE_SESSION], plan=plan, store=repo)


async def _setup(open_client, postgres_dsn, clock, tmp_path):
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): page()})
    await choose(api, clock, tmp_path, ['pantry'], ['buckwheat'])
    return api, transport


async def test_missing_archive_reports_unknown_without_network(open_client, postgres_dsn, clock, tmp_path):
    api, transport = await _setup(open_client, postgres_dsn, clock, tmp_path)
    service = _consumer(api, clock)
    request_count = len(transport.requests)
    await service.start(priority_days=45, since=_DAY)
    await service.refresh()
    status = await service.status()
    assert (status['state'], status['reason'], status['since'], status['priority_days']) == ('waiting', 'no_archive', str(_DAY), 45)
    assert (status['released_on'], status['download_bytes'], status['available_periods'], status['coverage']) == (None,) * 4
    assert await rows(api, 'SELECT * FROM bootstrap_parts') == []
    preview = await service.preview(chains=['silpo'])
    assert (preview['reason'], preview['revision']) == ('no_archive', None)
    assert len(transport.requests) == request_count


async def test_preview_uses_proposed_chains_without_unlocking_import(open_client, postgres_dsn, clock, tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    db, key = api.app[DATABASE], Ed25519PrivateKey.generate()
    repo, stage = tmp_path / 'package', tmp_path / 'staging'
    _release(repo, key, [_card('honey', 'honey'), _price('honey', 'honey')])
    async with db.acquire() as conn:
        await conn.execute("DELETE FROM store_selection WHERE chain = 'silpo'")
    service = _consumer(api, clock, repo, key, stage)
    preview = await service.preview(chains=['silpo'], since=_DAY)
    assert preview['state'] == 'ready'
    assert (preview['revision'], preview['released_on']) == (1, str(_DAY))
    assert preview['download_bytes'] > 0
    assert [(source['id'], source['level']) for source in preview['sources']] == [('test-catalog', 'B')]
    assert (await service.stop())['reason'] == 'choice_pending'
    assert (await service.resume())['reason'] == 'choice_pending'
    class ImportClock(ManualClock):
        sleeping = asyncio.Event()

        async def sleep(self, seconds: float) -> None:
            self.sleeping.set()
            await super().sleep(seconds)

    timer = ImportClock(clock.now())
    service = _consumer(api, timer, repo, key, stage)
    worker = asyncio.create_task(service.run())
    try:
        async with asyncio.timeout(5):
            await timer.sleeping.wait()
    finally:
        await service.close()
        await worker
    assert (await service.status())['reason'] == 'choice_pending'
    assert await rows(api, 'SELECT * FROM bootstrap_parts') == []
    assert not stage.exists()

    started = _consumer(api, clock, repo, key, stage)
    await started.start()
    await started.refresh()
    assert (await started.status())['reason'] == 'no_selected_chains'


@pytest.mark.parametrize('download', [False, True])
async def test_first_choice_retry_never_overwrites_later_commands(open_client, postgres_dsn, clock, tmp_path, download):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    service = _consumer(api, clock)
    decision = await service.choose(download=download, since=_DAY if download else None)
    assert (decision['enabled'], decision['reason'], decision['since']) == (
        download, 'no_archive' if download else 'user_skipped', str(_DAY) if download else None,
    )
    assert await service.choose(download=not download) == decision

    commands = (service.stop, service.resume, lambda: service.start(priority_days=42, since=_DAY - timedelta(days=2)))
    for command in commands:
        current = await command()
        assert await service.choose(download=not current['enabled'], since=_DAY) == current


@pytest.mark.parametrize(('failure', 'reason'), [('signature', 'invalid_signature'), ('version', 'unsupported_schema'),
                                                 ('admission', 'source_not_admitted'),
                                                 ('dependencies', 'invalid_dependencies'), ('size', 'part_limit')])
async def test_rejects_signed_envelope_before_checkpoint(open_client, postgres_dsn, clock, tmp_path, failure, reason):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    key, repo = Ed25519PrivateKey.generate(), tmp_path / 'package'
    _release(repo, key, [_card('honey', 'honey')], schema=32767 if failure == 'version' else 27)
    if failure == 'signature':
        _sign(repo, Ed25519PrivateKey.generate())
    elif failure in {'dependencies', 'size'}:
        manifest = repo / 'snapshot' / 'manifest.json'
        data = decode_json(manifest.read_bytes())
        product = next(part for part in data['parts'] if part['kind'] == 'product')
        if failure == 'dependencies':
            product['depends_on'] = []
        else:
            product['compressed_bytes'] = 1 << 38
        manifest.write_bytes(canonical_json(data))
        _sign(repo, key)
    service = _consumer(api, clock, repo, key, tmp_path / 'staging', admissions={} if failure == 'admission' else _ADMISSIONS)
    await service.start()
    await service.refresh()
    assert (await service.status())['reason'] == reason
    assert await rows(api, 'SELECT head_revision, applied_revision FROM bootstrap_state') == [(None, None)]
    assert await rows(api, 'SELECT * FROM bootstrap_parts') == []
    assert not (tmp_path / 'staging' / 'bootstrap-head.json').exists()


@pytest.mark.parametrize('cold', [True, False])
async def test_signed_history_and_same_sku_scan_commit_without_deadlock(open_client, postgres_dsn, clock, tmp_path, cold):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    db = api.app[DATABASE]
    key, directory = Ed25519PrivateKey.generate(), tmp_path / 'release'
    older = dict(day='2024-12-30', seen_at='2024-12-30T08:00:00+00:00') if cold else {}
    _release(directory, key, [_card('honey', 'honey'), _price('honey', 'honey', **older)])
    consumer = _consumer(api, clock, directory, key, tmp_path / 'stage')
    await consumer.start()
    seen = datetime.fromisoformat(_SEEN) + timedelta(hours=2)
    offer = Offer(chain='silpo', product_id='honey', title='Мед', price=Decimal('135'), store_id=LOCAL,
                  price_scope='store', stock='in_stock', seen_at=seen, url='https://example.org/honey')
    await db.record_observation(offer, seen)
    later = seen + timedelta(hours=1)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        async with db.acquire() as blocker, blocker.transaction():
            # Імпорт уже заблокував SKU, але ще не створив тиждень. Скан цього ж SKU
            # записує ціну в готовий тиждень. Чекаємо саме обох учасників, не таймера.
            await blocker.execute('LOCK TABLE ONLY prices IN SHARE MODE')
            tasks.create_task(consumer.refresh())
            while not (importer := await blocker.fetchval('''
                SELECT pid FROM pg_locks WHERE relation='prices'::regclass AND NOT granted
                    AND pg_backend_pid() = ANY(pg_blocking_pids(pid))
            ''')):
                await asyncio.sleep(0.01)
            if not cold:
                await db.remember_products([replace(offer, product_id='another')])
            tasks.create_task(db.record_observation(replace(offer, price=Decimal('142'), seen_at=later), later))
            while not await blocker.fetchval('''
                SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted AND $1 = ANY(pg_blocking_pids(pid)))
            ''', importer):
                await asyncio.sleep(0.01)
    assert (await consumer.status())['state'] == 'complete'
    expected = [(date(2024, 12, 30), Decimal('100'), False, True)] if cold else []
    expected.append((_DAY, Decimal('142'), True, not cold))
    assert await rows(api, '''
        SELECT day, price, watch_seen, catalog_seen FROM prices WHERE product_key='silpo:honey' ORDER BY day
    ''') == expected


async def test_stop_rolls_back_part_and_resume_keeps_checkpoint_and_local_winner(open_client, postgres_dsn, clock,
                                                                               tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    key, repo, stage = Ed25519PrivateKey.generate(), tmp_path / 'package', tmp_path / 'staging'
    allowed, forbidden = _price('honey', 'honey'), _price('grain', 'buckwheat')
    result = _release(repo, key, [_card('honey', 'honey'), _card('grain', 'buckwheat'), allowed, forbidden])
    mixed = next(part for part in result.snapshot.parts if part.kind == 'price')
    assert len(mixed.categories) == 2
    service = _consumer(api, clock, repo, key, stage)
    await service.start()
    # Читання та словник не блокуються. SHARE конфліктує тільки зі справжнім
    # записом цін; pg_blocking_pids підтверджує, що імпорт дійшов до транзакції.
    async with api.app[DATABASE].acquire() as blocker, blocker.transaction():
        await blocker.execute('LOCK TABLE prices IN SHARE MODE')
        task = asyncio.create_task(service.run())
        try:
            async with asyncio.timeout(15):
                while not await blocker.fetchval('''
                    SELECT EXISTS (SELECT FROM pg_stat_activity
                                   WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))
                '''):
                    await asyncio.sleep(0.01)
            assert (await service.stop())['reason'] == 'user_paused'
        finally:
            await service.close()
            await task
    assert await rows(api, 'SELECT product_key FROM bootstrap_cards') == [('silpo:honey',)]
    assert await rows(api, 'SELECT product_key FROM prices') == []
    assert await rows(api, 'SELECT kind FROM bootstrap_parts ORDER BY kind') == [('dictionary',), ('product',)]

    db = api.app[DATABASE]
    async with db.acquire() as conn, conn.transaction():
        local = daily_point(allowed['record'] | dict(price='175', seen_at='2025-01-18T14:00:00+00:00',
                                                     winner_source='watch', watch_seen=True, catalog_seen=False))
        await write_page(conn, [local], retention_day=clock.today())
        await conn.execute('UPDATE catalog_storage_policy SET quota_bytes = reserve_bytes + 1')
    resumed = _consumer(api, clock, repo, key, stage)
    await resumed.refresh()
    assert (await resumed.status())['reason'] == 'user_paused'
    assert not await rows(api, "SELECT * FROM bootstrap_parts WHERE kind='price'")
    await resumed.resume()
    await resumed.refresh()
    assert (await resumed.status())['reason'] == 'storage_insufficient'
    async with db.acquire() as conn:
        await conn.execute('UPDATE catalog_storage_policy SET quota_bytes = 1099511627776')

    file = repo / 'snapshot' / mixed.name
    good = file.read_bytes()
    damaged = bytearray(good)
    damaged[8] ^= 1  # XFL: gzip розпаковується, але підписаний хеш частини не збігається.
    file.write_bytes(damaged)
    await resumed.refresh()
    assert (await resumed.status())['reason'] == 'part_hash_or_size_mismatch'
    assert await rows(api, "SELECT kind FROM bootstrap_parts WHERE kind='price'") == []
    file.write_bytes(good)
    # Контрольні точки минулого запуску достатні: вже перевірені частини не читаються знову.
    for part in result.snapshot.parts:
        if part.kind != 'price':
            (repo / 'snapshot' / part.name).unlink()
    await resumed.refresh()
    status = await resumed.status()
    assert (status['state'], status['excluded'], status['received_periods']) == ('complete', 2, ['2025-01'])
    assert await rows(api, 'SELECT product_key, day, price, watch_seen, catalog_seen, winner_source FROM prices') == [
        ('silpo:honey', _DAY, Decimal('175'), True, True, 'watch'),
    ]
    assert await rows(api, 'SELECT product_key FROM products') == [('silpo:honey',)]
    assert await rows(api, 'SELECT * FROM offers') == []
    assert await rows(api, 'SELECT * FROM watches') == []


async def test_selected_categories_can_expand_same_release_and_missed_base_uses_snapshot(open_client, postgres_dsn, clock,
                                                                                         tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    key, stage = Ed25519PrivateKey.generate(), tmp_path / 'staging'
    r1, r2, r3 = (tmp_path / name for name in ('r1', 'r2', 'r3'))
    first = _release(r1, key, [_card('honey', 'honey'), _card('grain', 'buckwheat'), _price('honey', 'honey'),
                               _price('grain', 'buckwheat', day='2024-12-30', seen_at='2024-12-30T08:00:00+00:00')])
    grain = next(part for part in first.snapshot.parts if part.kind == 'price' and part.categories == ('buckwheat',))
    file = r1 / 'snapshot' / grain.name
    payload = file.read_bytes()
    file.unlink()  # Чисту заборонену частину навіть не відкриваємо.
    service = _consumer(api, clock, r1, key, stage)
    await service.start()
    await service.refresh()
    assert (await service.status())['state'] == 'complete'
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:honey',)]
    assert await rows(api, 'SELECT product_key FROM products') == [('silpo:honey',)]

    file.write_bytes(payload)
    await choose(api, clock, tmp_path, ['pantry'])
    await service.refresh()
    await service.refresh()
    assert await rows(api, 'SELECT product_key FROM prices ORDER BY product_key') == [('silpo:grain',), ('silpo:honey',)]

    _release(r2, key, [_reference()], revision=2, sources={'minfin': 1}, base=r1 / 'snapshot')
    _release(r3, key, [], revision=3, base=r2 / 'snapshot')
    latest = _consumer(api, clock, r3, key, stage)
    await latest.refresh()  # R3 delta базується на R2; раніше застосовано лише R1.
    assert (await latest.status())['applied_revision'] == 3
    assert await rows(api, 'SELECT source, day, price FROM reference_prices') == [('minfin', _DAY, Decimal('31.20'))]
    (r3 / 'snapshot' / 'manifest.json').unlink()
    await latest.refresh()
    assert (await latest.status())['reason'] == 'repository_unavailable'
    assert await rows(api, 'SELECT price FROM prices ORDER BY product_key') == [(Decimal('100'),), (Decimal('100'),)]


@pytest.mark.parametrize(('mode', 'exceptions', 'expected'), [
    ('selected', ['buckwheat'], ['silpo:honey']),
    ('all', ['buckwheat'], ['silpo:butter', 'silpo:honey']),
    ('all', [], ['silpo:butter', 'silpo:grain', 'silpo:honey', 'silpo:unknown']),
])
async def test_scope_per_installation(open_client, postgres_dsn, clock, tmp_path, mode, exceptions, expected):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    repo, stage, key = tmp_path / 'package', tmp_path / 'stage', Ed25519PrivateKey.generate()
    facts = [('honey', 'honey'), ('grain', 'buckwheat'), ('butter', 'butter'), ('unknown', None)]
    records = [entry for product, category in facts for entry in (_card(product, category), _price(product, category))]
    _release(repo, key, records)
    service = _consumer(api, clock, repo, key, stage)

    await choose(api, clock, tmp_path, ['honey'], ['pantry'])
    await service.start()
    await service.refresh()
    assert (await service.status())['reason'] == 'empty_scope'
    assert not stage.exists()
    assert not await rows(api, 'SELECT * FROM bootstrap_parts')
    await choose(api, clock, tmp_path, ['pantry'], exceptions)
    if mode == 'all':
        async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
            current = await body(panel, 'GET', SETTINGS, headers=ADMIN)
            await body(panel, 'POST', SETTINGS, headers=ADMIN, json={**current, 'collection_mode': 'all'})
    await service.refresh()

    assert (await service.status())['state'] == 'complete'
    assert [key for key, in await rows(api, 'SELECT product_key FROM prices ORDER BY product_key')] == expected
    assert [key for key, in await rows(api, 'SELECT product_key FROM bootstrap_cards ORDER BY product_key')] == expected


async def test_two_homes_filter_mixed_snapshot_and_delta_then_expand_at_same_revision(
        open_client, postgres_dsn, clock, tmp_path):
    food, pets = tmp_path / 'food', tmp_path / 'pets'
    food.mkdir()
    pets.mkdir()
    first, first_http = await _setup(open_client, postgres_dsn, clock, food)
    second, second_http = await _setup(partial(open_client, instance='pets'), postgres_dsn, clock, pets)
    async with _panel(first, clock, food, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        current = await body(panel, 'GET', SETTINGS, headers=ADMIN)
        await body(panel, 'POST', SETTINGS, headers=ADMIN, json={
            **current, 'collection_mode': 'all', 'excluded_categories': ['pets'],
        })
    await choose(second, clock, pets, ['pet_food'])
    before = first_http.requests.copy(), second_http.requests.copy()
    key = Ed25519PrivateKey.generate()
    base, update = tmp_path / 'one', tmp_path / 'two'
    items = [('honey', 'honey'), ('kibble', 'dog_food')]
    complete = [entry for sku, category in items for entry in (_card(sku, category), _price(sku, category))]
    _release(base, key, complete)
    next_day = _DAY + timedelta(days=1)
    changes = [_price(sku, category, day=str(next_day), price='85', seen_at='2025-01-19T08:00:00+00:00')
               for sku, category in items]
    published = _release(update, key, changes, revision=2, base=base / 'snapshot')
    mixed = next(part for part in published.snapshot.parts if part.kind == 'price')
    assert set(mixed.categories) == {'honey', 'dog_food'}
    # Обидві інсталяції потребують саме дельти: повна частина тимчасово недоступна.
    month = update / 'snapshot' / mixed.name
    saved_month = month.read_bytes()
    month.unlink()
    query = 'SELECT product_key, day, price FROM prices ORDER BY product_key, day'

    def history(product):
        return [(product, _DAY, Decimal('100')), (product, next_day, Decimal('85'))]

    for api, directory, product in [(first, food, 'silpo:honey'), (second, pets, 'silpo:kibble')]:
        start = _consumer(api, clock, base, key, directory / 'stage')
        await start.start()
        await start.refresh()
        assert await rows(api, query) == history(product)[:1]
        load = _consumer(api, clock, update, key, directory / 'stage')
        await load.refresh()
        assert (await load.status())['applied_revision'] == 2
        assert await rows(api, query) == history(product)
        assert await rows(api, 'SELECT product_key FROM bootstrap_cards') == [(product,)]
        assert await rows(api, 'SELECT product_key FROM products') == [(product,)]

    month.write_bytes(saved_month)
    await choose(first, clock, food, ['honey', 'pet_food'])
    expanded = _consumer(first, clock, update, key, food / 'stage')
    await expanded.refresh()
    await expanded.refresh()
    assert (await expanded.status())['applied_revision'] == 2
    assert await rows(first, query) == history('silpo:honey') + history('silpo:kibble')
    assert await rows(second, query) == history('silpo:kibble')
    assert (first_http.requests, second_http.requests) == before


async def test_empty_chain_list_keeps_confirmed_chain_wide_scope_not_branch(open_client, postgres_dsn, clock, tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    db = api.app[DATABASE]
    async with db.acquire() as conn, conn.transaction():
        await conn.execute("""
            INSERT INTO stores (chain, store_id, name, address, lat, lon, pickup_mode, refreshed_at)
            VALUES ('avrora', $1, 'Синтетична філія', 'Приклад', 50, 30, 'shelf', $2)
            """, AVRORA_LOCAL, clock.now())
        await conn.execute("""
            INSERT INTO store_selection (chain, store_id, manual, selected_at)
            VALUES ('avrora', $1, true, $2)
            """, AVRORA_LOCAL, clock.now())
        await conn.execute("UPDATE settings SET value=jsonb_set(value, '{chains}', '[]') WHERE key='discovery'")
    repo, stage, key = tmp_path / 'package', tmp_path / 'stage', Ed25519PrivateKey.generate()
    aurora = _card('123', 'honey')
    aurora['record'] |= dict(product_key='avrora:123', chain='avrora')
    _release(repo, key, [aurora, _price('123', 'honey', product_key='avrora:123', scope_id='*'),
                        _price('123', 'honey', product_key='avrora:123', scope_id=AVRORA_LOCAL),
                        _card('honey', 'honey'), _price('honey', 'honey')])
    service = _consumer(api, clock, repo, key, stage)
    await service.start()
    await choose(api, clock, tmp_path, [])
    await service.refresh()
    offline = _consumer(api, clock)
    await offline.refresh()
    assert (await offline.status())['reason'] == 'no_archive'
    assert (await service.status())['reason'] == 'empty_scope'
    assert not stage.exists()

    await choose(api, clock, tmp_path, ['pantry'])
    preview = await service.preview(chains=[])
    assert preview['state'] == 'ready' and {'avrora', 'silpo'} <= set(preview['policy']['chains'])
    await service.refresh()
    await offline.refresh()
    assert (await service.status())['state'] == 'complete'
    assert await rows(api, 'SELECT product_key, scope_id FROM prices ORDER BY product_key') == [
        ('avrora:123', '*'), ('silpo:honey', LOCAL),
    ]


async def test_restricted_scope_waits_for_compatible_taxonomy(open_client, postgres_dsn, clock, tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    repo, key = tmp_path / 'package', Ed25519PrivateKey.generate()
    release = _release(repo, key, [_card('honey', 'honey'), _price('honey', 'honey')], taxonomy='other-taxonomy')
    for part in release.snapshot.parts:
        if part.kind != 'dictionary':
            (repo / 'snapshot' / part.name).unlink()
    service = _consumer(api, clock, repo, key, tmp_path / 'stage')
    assert (await service.preview(chains=['silpo']))['reason'] == 'taxonomy_incompatible'
    await service.start()
    await service.refresh()
    current = await service.status()
    assert (current['state'], current['reason'], current['applied_revision']) == ('waiting', 'taxonomy_incompatible', None)
    assert await rows(api, 'SELECT taxonomy_version FROM bootstrap_dictionary') == [('other-taxonomy',)]
    assert not await rows(api, 'SELECT * FROM prices')


async def test_scope_change_during_verification_rechecks_before_write(open_client, postgres_dsn, clock, tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    repo, stage, key = tmp_path / 'package', tmp_path / 'stage', Ed25519PrivateKey.generate()
    _release(repo, key, [_card('honey', 'honey'), _price('honey', 'honey')])
    fetched, proceed = Event(), Event()

    class DelayedLocalStore(LocalBootstrapStore):
        def part(self, manifest, part):
            path = super().part(manifest, part)
            if part.kind == 'price':
                fetched.set()
                assert proceed.wait(10)
            return path

    service = _consumer(api, clock, repo, key, stage)
    service.store = DelayedLocalStore(repo, key=key.public_key(), admissions=_ADMISSIONS, staging=stage)
    await service.start()
    task = asyncio.create_task(service.refresh())
    try:
        assert await asyncio.to_thread(fetched.wait, 8)
        await choose(api, clock, tmp_path, ['pantry'], ['honey'])
    finally:
        proceed.set()
        await task
    assert (await service.status())['reason'] == 'selection_changed'
    assert not await rows(api, "SELECT * FROM bootstrap_parts WHERE kind='price'")
    assert not await rows(api, 'SELECT * FROM prices')
    await service.refresh()
    assert (await service.status())['state'] == 'complete'
    assert not await rows(api, 'SELECT * FROM prices')


@pytest.mark.parametrize('route_to_head', ['snapshot', 'delta'])
async def test_signed_restore_equivalence_and_capacity(open_client, postgres_dsn, clock, tmp_path, route_to_head):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    db, key = api.app[DATABASE], Ed25519PrivateKey.generate()
    old, current, stage = tmp_path / 'r1', tmp_path / 'r2', tmp_path / 'stage'
    archived_day = date(2024, 6, 1)

    def old_price(**kwargs):
        return _price('honey', 'honey', **(dict(day=str(archived_day), seen_at='2024-06-01T08:00:00+00:00') | kwargs))

    comparison = _entry(dict(type='comparison', source='test-analog', chain='silpo', gtin=_GTIN,
                             source_scope='city:kyiv', price_kind='retail', day=str(_DAY), price='41',
                             source_url='https://analog.example.invalid/example', category='honey'),
                        row_id='synthetic-analog', revision=1, evidence='comparison_only')
    comparison |= dict(level='D', currency='UAH')
    statistic = _entry(dict(type='statistic', source='test-stat', measure='avg_price', series_code='honey',
                            territory_code='UA', unit='UAH_per_kg', granularity='month', period='2025-01',
                            value='38', source_url='https://stat.example.invalid/example', category='honey'),
                       row_id='synthetic-stat', revision=1, evidence='official_series')
    statistic |= dict(level='E', geography='ua')
    first = _release(old, key, [_card('honey', 'honey'), _price('honey', 'honey'), old_price(),
                                _reference(), comparison, statistic], sources={'minfin': 1, 'test-analog': 1, 'test-stat': 1})
    second = _release(current, key, [old_price(price='115', seen_at='2024-06-01T10:00:00+00:00'),
                                     _reference(withdrawn=True)],
                      revision=2, sources={'minfin': 2}, base=old / 'snapshot')
    if route_to_head == 'delta':
        old_part = next(part for part in first.snapshot.parts if part.month == '2024-06')
        old_file = old / 'snapshot' / old_part.name
        payload = old_file.read_bytes()
        old_file.unlink()
        consumer = _consumer(api, clock, old, key, stage)
        await consumer.start()
        await consumer.refresh()
        assert (await consumer.status())['state'] == 'error'
        assert await rows(api, 'SELECT day FROM prices') == [(_DAY,)]
        old_file.write_bytes(payload)
        await consumer.refresh()
        assert (await consumer.status())['applied_revision'] == 1
        # Доказ, що ця інсталяція відкрила саме дельту, а не повний знімок.
        changed = next(part for part in second.snapshot.parts if part.kind == 'price' and part.month == '2024-06')
        (current / 'snapshot' / changed.name).unlink()
    else:
        (current / 'delta' / 'manifest.json').unlink()

    class CountingLocalStore(LocalBootstrapStore):
        def part(self, manifest, part):
            sampled.append((part.compressed_bytes, part.expanded_bytes, disk_usage(stage).free))
            return super().part(manifest, part)

    sampled = []
    service = _consumer(api, clock, current, key, stage)
    if route_to_head == 'snapshot':
        await service.start()
    service.store = CountingLocalStore(current, key=key.public_key(), admissions=_ADMISSIONS, staging=stage)
    async with db.acquire() as conn:
        before = await conn.fetchrow('SELECT pg_database_size(current_database()) AS bytes, pg_current_wal_insert_lsn()::text AS wal')
    started = perf_counter()
    await service.refresh()
    elapsed = perf_counter() - started
    status = await service.status()
    assert (status['state'], status['applied_revision']) == ('complete', 2)
    assert await rows(api, 'SELECT day, price, watch_seen, catalog_seen FROM prices ORDER BY day') == [
        (archived_day, Decimal('115'), False, True), (_DAY, Decimal('100'), False, True),
    ]
    assert await rows(api, 'SELECT * FROM reference_prices') == []
    assert await rows(api, 'SELECT revision FROM reference_revisions') == [(2,)]
    assert await rows(api, "SELECT source, entry->'record'->>'type' FROM bootstrap_auxiliary ORDER BY source") == [
        ('test-analog', 'comparison'), ('test-stat', 'statistic'),
    ]
    assert not await rows(api, 'SELECT * FROM offers')
    assert not await rows(api, 'SELECT * FROM watches')

    async with db.acquire() as conn:
        after = await conn.fetchrow('''
            SELECT pg_database_size(current_database()) AS bytes,
                   pg_wal_lsn_diff(pg_current_wal_insert_lsn(), $1::text::pg_lsn)::bigint AS wal_bytes
            ''', before['wal'])
    print(json.dumps({
        'route': route_to_head, 'elapsed_seconds': elapsed,
        'payload_compressed_bytes': sum(compressed for compressed, _, _ in sampled),
        'staging_peak_payload_bytes': max(expanded for _, expanded, _ in sampled),
        'stage_free_bytes_at_part_start': min(free for _, _, free in sampled),
        'db_before_bytes': before['bytes'], 'db_after_bytes': after['bytes'], 'wal_written_bytes': after['wal_bytes'],
    }))
    before_retry = len(sampled)
    await service.refresh()
    assert len(sampled) == before_retry


async def test_bad_new_price_leaves_active_reference_visible(open_client, postgres_dsn, clock, tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    db, key = api.app[DATABASE], Ed25519PrivateKey.generate()
    old, current, stage = tmp_path / 'r1', tmp_path / 'r2', tmp_path / 'stage'
    _release(old, key, [_card('honey', 'honey'), _price('honey', 'honey'), _reference()], sources={'minfin': 1})
    service = _consumer(api, clock, old, key, stage)
    await service.start()
    await service.refresh()
    changed = _price('honey', 'honey', seen_at='2025-01-18T12:00:00+00:00', price='115')
    release = _release(current, key, [changed], revision=2, base=old / 'snapshot')
    (current / 'delta' / next(part.name for part in release.delta.parts if part.kind == 'price')).unlink()
    await _consumer(api, clock, current, key, stage).refresh()
    assert await rows(api, 'SELECT head_revision, applied_revision FROM bootstrap_state') == [(2, 1)]
    async with db.acquire() as conn:
        visible = await read_history(conn, 'silpo:honey', 'silpo', LOCAL, _DAY, clock.today(),
                                     session_id=service.session_id)
        assert visible and visible[0]['points'][0]['price'] == 31.2
        assert not await read_history(conn, 'silpo:honey', 'silpo', LOCAL, _DAY, clock.today(), session_id=uuid4())
    assert await rows(api, 'SELECT price FROM prices') == [(Decimal('100'),)]


async def test_withdrawal_survives_delta_and_restored_old_database(open_client, postgres_dsn, clock, tmp_path):
    api, _ = await _setup(open_client, postgres_dsn, clock, tmp_path)
    db, key = api.app[DATABASE], Ed25519PrivateKey.generate()
    old, current, stage = tmp_path / 'r1', tmp_path / 'r2', tmp_path / 'staging'
    first = _release(old, key, [_card('honey', 'honey'), _price('honey', 'honey'), _reference()], sources={'minfin': 1})
    old_service = _consumer(api, clock, old, key, stage)
    await old_service.start()
    await old_service.refresh()
    assert (await old_service.status())['applied_revision'] == 1
    fact = reference_entry(parse_record(_reference(), _ADMISSIONS), release_id=first.snapshot.sha256)
    async with db.acquire() as conn, conn.transaction():
        altered = replace(fact, point=replace(fact.point, source_updated_at=datetime.fromisoformat('2025-01-18T08:00:00+00:00')))
        assert await old_service.verify_references(conn, [fact, altered, replace(fact, release_id='not-the-release')]) == {0}
        await conn.execute('''
            CREATE TABLE saved_bootstrap AS TABLE bootstrap_state;
            CREATE TABLE saved_reference_prices AS TABLE reference_prices;
            CREATE TABLE saved_reference_revisions AS TABLE reference_revisions;
            CREATE TABLE saved_reference_checkpoints AS TABLE reference_checkpoints;
            ''')

    second = _release(current, key, [_reference(withdrawn=True)], revision=2, sources={'minfin': 2}, base=old / 'snapshot')
    # Немає файлу знімка для відкликання: чинна база має активувати саме delta.
    tomb = next(part for part in second.snapshot.parts if part.kind == 'tombstone')
    (current / 'snapshot' / tomb.name).unlink()
    service = _consumer(api, clock, current, key, stage)
    await service.refresh()
    assert (await service.status())['applied_revision'] == 2
    assert await rows(api, 'SELECT source, revision, fact_digest FROM reference_revisions') == [('minfin', 2, None)]
    assert await rows(api, 'SELECT * FROM reference_prices') == []
    tombstone = reference_entry(parse_record(_reference(withdrawn=True), _ADMISSIONS), release_id=second.snapshot.sha256)
    async with db.acquire() as conn, conn.transaction():
        late = await write_reference(conn, [replace(fact.point, fetched_at=clock.now())])
        assert (late.written, late.stale) == (0, 1)
        assert await service.verify_references(conn, [fact, tombstone]) == {1}
        await conn.execute('''
            DELETE FROM bootstrap_state; INSERT INTO bootstrap_state SELECT * FROM saved_bootstrap;
            DELETE FROM reference_prices; INSERT INTO reference_prices SELECT * FROM saved_reference_prices;
            DELETE FROM reference_revisions; INSERT INTO reference_revisions SELECT * FROM saved_reference_revisions;
            DELETE FROM reference_checkpoints; INSERT INTO reference_checkpoints SELECT * FROM saved_reference_checkpoints;
            DELETE FROM bootstrap_parts WHERE kind = 'tombstone';
            ''')
    session = uuid4()
    replay = _consumer(api, clock, old, key, stage, session=session)
    await replay.refresh()
    assert (await replay.status())['reason'] == 'release_replay'
    async with db.acquire() as conn:
        assert await read_history(conn, 'silpo:honey', 'silpo', LOCAL, _DAY, clock.today(), session_id=session) == []
    recovery = _consumer(api, clock, current, key, stage, session=session)
    await recovery.refresh()
    assert (await recovery.status())['applied_revision'] == 2
    assert await rows(api, 'SELECT * FROM reference_prices') == []
