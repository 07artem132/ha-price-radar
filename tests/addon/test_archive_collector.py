import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import asdict, replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from price_radar.app.archive_collector import ARCHIVE_REPLAY_SCHEMA, ArchiveReplayError, collect_replay, read_recording
from price_radar.app.db import Database
from price_radar.app.history.reader import iter_archive
from tools.collect_archive import main

import test_atb_catalog as atb
import test_silpo_catalog as sections
import test_varus_catalog as varus
import test_zakaz_catalog as zakaz

FIXTURES = Path(__file__).parents[1] / 'fixtures'
EXAMPLE = FIXTURES / 'archive-collector/silpo.json'
SAMPLE = json.loads(EXAMPLE.read_bytes())
SILPO, = SAMPLE['stores']
BRANCH = SILPO['store_id']
SILPO_URL = SAMPLE['responses'][0]['url']


@pytest_asyncio.fixture
async def archive_dsn(postgres_dsn, socket_enabled):
    async with archive_database(postgres_dsn) as dsn:
        yield dsn


@asynccontextmanager
async def archive_database(postgres_dsn):
    name = f'price_radar_archive_test_{uuid4().hex}'
    connection = await asyncpg.connect(postgres_dsn)
    try:
        await connection.execute(f'CREATE DATABASE "{name}"')
        yield urlunsplit(urlsplit(postgres_dsn)._replace(path=f'/{name}'))
    finally:
        try:
            await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        finally:
            await connection.close()


def reply(url, body, *, method='GET', status=200):
    return {'method': method, 'url': url, 'status': status,
            'body': body if isinstance(body, str) else json.dumps(body)}


def item(sku, **changes):
    original, = json.loads(SAMPLE['responses'][0]['body'])['items']
    return {**original, 'externalProductId': sku, **changes}


def silpo(*items, offset=0, total=None, status=200):
    return reply(f'{SILPO_URL.rsplit("=", 1)[0]}={offset}',
                 {'limit': 100, 'offset': offset, 'total': len(items) if total is None else total, 'items': items},
                 status=status)


def raw(*responses, stores=(SILPO,), **policy):
    return json.dumps({**SAMPLE, 'stores': stores, 'responses': responses,
                       'policy': {**SAMPLE['policy'], **policy}}).encode()


def one_target(report):
    target, = report['targets'].values()
    return {**report, **target}


async def collect_to(dsn, clock, data, condition, *, interrupt=False, project=one_target):
    status = None
    seen = asyncio.Event()

    def emit(report):
        nonlocal status
        report = project(report)
        if condition(report) and not seen.is_set():
            status = report
            seen.set()

    task = asyncio.create_task(collect_replay(dsn, read_recording(data), clock=clock, seconds=120, emit=emit))
    try:
        async with asyncio.timeout(12):
            while not seen.is_set():
                if task.done():
                    pytest.fail(f'Команда завершилася без очікуваного стану: {task.result()}')
                await asyncio.sleep(0.01)
                clock.advance(timedelta(milliseconds=100))
            if interrupt:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                await task
        return status
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def facts(dsn, clock):
    db = Database(dsn, clock, schema=ARCHIVE_REPLAY_SCHEMA)
    task = asyncio.create_task(db.run())
    try:
        async with asyncio.timeout(8):
            await db.wait_ready()
        async with db.acquire() as conn, conn.transaction():
            return [point async for point in iter_archive(conn, today=clock.today())]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def complete(report):
    return report['state'] == 'complete'


def assert_public_b(point, chain, sku, branch, clock, price):
    assert point.key == (f'{chain}:{sku}', branch, clock.today())
    assert point.catalog_seen and not point.watch_seen
    assert (point.facts.winner_source, point.facts.from_mcp, point.facts.price) == ('catalog', False, Decimal(price))
    assert point.facts.seen_at <= clock.now()


async def test_interruption_and_restart_preserve_scope_budget_and_public_facts(archive_dsn, clock):
    options = {'catalog_collection_mode': 'selected', 'catalog_included_categories': ['pantry'],
               'catalog_excluded_categories': ['buckwheat'], 'catalog_request_interval_seconds': 10,
               'catalog_host_budget': 2}
    first = silpo(item(1), item(2, sectionSlug='grechka-4872'),
                  *(item(sku, sectionSlug='maslo-4980') for sku in range(3, 101)), total=101)
    before = await collect_to(archive_dsn, clock, raw(first, **options),
                              lambda report: report.get('pages') == 1, interrupt=True)
    assert (before['remaining'], before['accepted'], before['excluded'], before['unselected']) == (1, 1, 1, 98)
    assert (before['source'], before['price_class'], before['coverage']) == ('catalog', 'B', 'selected')
    assert before['scope'] == {'kind': 'store', 'chain': 'silpo', 'id': BRANCH, 'mode': 'selected',
                               'include': ['pantry'], 'exclude': ['buckwheat']}
    original, = await facts(archive_dsn, clock)
    assert_public_b(original, 'silpo', 1, BRANCH, clock, '199')
    # offset=0 навмисно не записано для продовження: повтор першої сторінки мав би впасти.
    last = silpo(item(101), offset=100, total=101)
    clock.advance(timedelta(seconds=10))
    after = await collect_to(archive_dsn, clock, raw(last, **options), complete)
    assert (after['pages'], after['remaining'], after['accepted'], after['duplicate_count']) == (2, 0, 2, 0)
    inserted = await facts(archive_dsn, clock)
    assert len(inserted) == 2 and inserted[0] == original
    assert_public_b(inserted[1], 'silpo', 101, BRANCH, clock, '199')
    changed_last = silpo(item(101, price=1), offset=100, total=101)
    repeated = await collect_to(archive_dsn, clock, raw(first, changed_last, **options), complete)
    assert repeated == after
    assert await facts(archive_dsn, clock) == inserted


async def test_silpo_collector_never_relabels_neighbours_as_milk(archive_dsn, clock):
    source = sections.fixture('catalog-selected')
    responses = []
    for code, page in ((sections.HONEY, 'honeyLast'), (sections.MILK, 'milkFirst')):
        rows = source[page]['items']
        method, url = sections.selected_route(code, 0, 100)
        responses.append(reply(url, sections.compact(0, 100, len(rows), *rows), method=method))
    data = raw(*responses, catalog_host_budget=2, catalog_collection_mode='selected',
               catalog_included_categories=['milk', 'honey', 'pets'], catalog_excluded_categories=['pets'])
    report = await collect_to(archive_dsn, clock, data, lambda status: status['state'] == 'incomplete')
    assert (report['reason'], report['coverage'], report['remaining']) == ('unclassified', 'selected', 0)
    assert (report['pages'], report['received'], report['accepted'], report['unclassified']) == (2, 4, 2, 2)
    points = {point.key[0]: point for point in await facts(archive_dsn, clock)}
    assert set(points) == {'silpo:1019589', 'silpo:837449'}
    assert_public_b(points['silpo:1019589'], 'silpo', 1019589, BRANCH, clock, '199')
    assert_public_b(points['silpo:837449'], 'silpo', 837449, BRANCH, clock, '56.90')


async def test_silpo_replay_resumes_from_one_pet_food_section_into_another(archive_dsn, clock):
    recorded = sections.fixture('catalog-staples')
    options = {'catalog_collection_mode': 'selected', 'catalog_included_categories': ['cat_food', 'dog_food'],
               'catalog_request_interval_seconds': 10, 'catalog_host_budget': 2}

    def response(code):
        _, url = sections.selected_route(code, 0, 100)
        return reply(url, sections.compact(0, 100, 1, *recorded[code]))

    cats = raw(response('korm-dlia-kotiv-4711'), **options)
    before = await collect_to(archive_dsn, clock, cats, lambda row: row.get('pages') == 1, interrupt=True)
    assert (before['remaining'], before['accepted']) == (1, 1)
    clock.advance(timedelta(seconds=10))
    dogs = raw(response('korm-dlia-sobak-4715'), **options)
    resumed = await collect_to(archive_dsn, clock, dogs, complete)
    assert (resumed['pages'], resumed['remaining'], resumed['accepted']) == (2, 0, 2)
    observed = {point.key[0]: point for point in await facts(archive_dsn, clock)}
    assert set(observed) == {'silpo:680524', 'silpo:1013575'}
    assert_public_b(observed['silpo:680524'], 'silpo', 680524, BRANCH, clock, '512')
    assert_public_b(observed['silpo:1013575'], 'silpo', 1013575, BRANCH, clock, '70')


async def test_host_pause_persists_and_does_not_spend_budget_again(archive_dsn, clock):
    def paused(report):
        return report['state'] == 'paused' and bool(report['host_pauses'])

    first = await collect_to(archive_dsn, clock, raw(silpo(status=429), catalog_host_budget=2), paused, interrupt=True)
    assert (first['pages'], first['remaining']) == (0, 1)
    restart = await collect_to(archive_dsn, clock, raw(silpo(item(1)), catalog_host_budget=2), paused, interrupt=True)
    assert restart['host_pauses'] == first['host_pauses']
    assert (restart['pages'], restart['remaining']) == (0, 1)
    assert await facts(archive_dsn, clock) == []


async def test_cli_example_checks_the_window_and_keeps_the_same_result(archive_dsn, clock, monkeypatch, capsys):
    monkeypatch.setenv('PRICE_RADAR_ARCHIVE_DSN', archive_dsn)

    async def run(at):
        code = await asyncio.to_thread(main, ['replay', str(EXAMPLE), '--at', at, '--seconds', '4'])
        streams = capsys.readouterr()
        assert not streams.err
        assert all(value not in streams.out for value in (archive_dsn, SILPO['address'], 'sous-lavka-'))
        return code, one_target(json.loads(streams.out.splitlines()[-1]))

    code, report = await run('2025-01-20T12:00:00+02:00')
    assert (code, report['reason'], report['stop'], report['pages']) == (1, 'outside_window', 'deadline', 0)
    assert await facts(archive_dsn, clock) == []
    code, report = await run('2025-01-20T08:00:00+02:00')
    assert (code, report['state'], report['remaining'], report['pages']) == (0, 'complete', 0, 1)
    point, = await facts(archive_dsn, clock)
    clock.advance(timedelta(minutes=1))
    assert_public_b(point, 'silpo', 1019589, '1edb6b38-214b-66d6-a8e0-7f2fdd178564', clock, '199')
    assert await run('2025-01-20T08:01:00+02:00') == (code, report)
    assert await facts(archive_dsn, clock) == [point]


async def test_cli_rejects_wrong_store_response_without_echoing_it(archive_dsn, clock, monkeypatch, tmp_path, capsys):
    monkeypatch.setenv('PRICE_RADAR_ARCHIVE_DSN', archive_dsn)
    path = tmp_path / 'wrong-store.json'
    path.write_bytes(raw(silpo(item(1, branchId='other-branch', private_payload='private-value'))))
    assert await asyncio.to_thread(main, ['replay', str(path), '--at', '2025-01-20T08:00:00+02:00']) == 1
    output = capsys.readouterr()
    report = one_target(json.loads(output.out.splitlines()[-1]))
    assert (report['state'], report['reason'], report['pages'], report['accepted'], report['remaining']) == (
        'incomplete', 'format_changed', 0, 0, 0,
    )
    assert report['scope']['id'] == BRANCH
    assert all(value not in output.out + output.err for value in ('other-branch', 'private-value', archive_dsn))
    assert await facts(archive_dsn, clock) == []


async def test_archive_refuses_old_postgresql_before_setup(old_postgres_dsn, clock, socket_enabled):
    async with archive_database(old_postgres_dsn) as dsn:
        with pytest.raises(ArchiveReplayError, match='^version_unsupported$'):
            await collect_to(dsn, clock, EXAMPLE.read_bytes(), complete)
        connection = await asyncpg.connect(dsn)
        try:
            assert await connection.fetchval('SELECT to_regnamespace($1)', ARCHIVE_REPLAY_SCHEMA) is None
        finally:
            await connection.close()


async def test_refuses_non_archive_database_before_writing(archive_dsn, clock):
    connection = await asyncpg.connect(archive_dsn)
    try:
        await connection.execute('CREATE TABLE public.application_data (id integer)')
        with pytest.raises(ArchiveReplayError, match='^archive_database_not_dedicated$'):
            await collect_replay(archive_dsn, read_recording(EXAMPLE.read_bytes()),
                                 clock=clock, seconds=1, emit=lambda _: None)
        assert await connection.fetchval('SELECT to_regnamespace($1)', ARCHIVE_REPLAY_SCHEMA) is None
    finally:
        await connection.close()


async def test_unrecorded_attempt_is_paid_but_not_fetched_or_echoed(archive_dsn, clock):
    data = raw(reply(f'{SILPO_URL}&unused=secret', {}), catalog_host_budget=2)
    with pytest.raises(ArchiveReplayError, match='^response_not_recorded$'):
        async with asyncio.timeout(12):
            await collect_replay(archive_dsn, read_recording(data), clock=clock, seconds=20, emit=lambda _: None)
    assert await facts(archive_dsn, clock) == []
    clock.advance(timedelta(seconds=1))
    end = await collect_to(archive_dsn, clock, raw(silpo(item(1)), catalog_host_budget=2), complete)
    assert (end['pages'], end['remaining']) == (1, 0)


async def test_varus_uses_only_the_selected_branch_fields(archive_dsn, clock):
    hit, = varus.document('catalog-last')['hits']['hits']
    method, url = varus.page_route(500)
    body = {'hits': {'total': {'value': 1, 'relation': 'eq'}, 'hits': [hit]}}
    store = asdict(varus.STORE)
    data = raw(reply(url, body, method=method), stores=[store])
    report = await collect_to(archive_dsn, clock, data, complete)
    assert (report['remaining'], report['accepted']) == (0, 1)
    point, = await facts(archive_dsn, clock)
    assert_public_b(point, store['chain'], 107766, store['store_id'], clock, '465')


async def test_varus_canned_fish_records_only_real_prices_from_one_branch_list(archive_dsn, clock):
    clock.advance(timedelta(days=(date(2026, 12, 28) - clock.today()).days))
    method, url = varus.page_route(500, group='59442')
    hits = varus.document('catalog-canned-fish')
    body = {'hits': {'total': {'value': 4, 'relation': 'eq'}, 'hits': hits}}
    store = asdict(varus.STORE)
    data = raw(reply(url, body, method=method), stores=[store], catalog_collection_mode='selected',
               catalog_included_categories=['canned_fish'])
    report = await collect_to(archive_dsn, clock, data, complete)
    assert (report['coverage'], report['pages'], report['received'], report['accepted']) == ('selected', 1, 4, 3)
    points = {point.key[0]: point for point in await facts(archive_dsn, clock)}
    assert set(points) == {'varus:11116', 'varus:16189', 'varus:93952'}
    assert_public_b(points['varus:11116'], 'varus', 11116, store['store_id'], clock, '79.90')
    assert points['varus:11116'].facts.old_price == Decimal('106.90')
    assert_public_b(points['varus:16189'], 'varus', 16189, store['store_id'], clock, '179.90')
    # Недоступна банка має публічну ціну, але нульова базова не є перекресленою.
    assert_public_b(points['varus:93952'], 'varus', 93952, store['store_id'], clock, '90.00')
    assert points['varus:93952'].facts.old_price is None


async def test_varus_selected_archive_does_not_request_other_departments(archive_dsn, clock):
    hits = varus.document('catalog-category-samples')
    method, url = varus.page_route(500, group='(52902 OR 53047)')
    body = {'hits': {'total': {'value': 2, 'relation': 'eq'}, 'hits': [hits[0], hits[4]]}}
    store = asdict(varus.STORE)
    data = raw(reply(url, body, method=method), stores=[store], catalog_collection_mode='selected',
               catalog_included_categories=['milk', 'rice', 'pets'], catalog_excluded_categories=['pets'])
    report = await collect_to(archive_dsn, clock, data, complete)
    assert (report['coverage'], report['remaining'], report['pages'], report['accepted']) == ('selected', 0, 1, 2)
    points = {point.key[0]: point for point in await facts(archive_dsn, clock)}
    assert set(points) == {'varus:6', 'varus:102342'}
    assert_public_b(points['varus:6'], 'varus', 6, store['store_id'], clock, '53.40')
    assert_public_b(points['varus:102342'], 'varus', 102342, store['store_id'], clock, '99.90')


@pytest.mark.parametrize('with_milk', [False, True])
async def test_atb_uses_selected_showcase_and_charges_guest_session_actions(archive_dsn, clock, with_milk):
    store = {**asdict(atb.STORE), 'address': 'публічна філія 1262'}
    nav = atb.menu([atb.SUSHI, (atb.MILK, [atb.MILK_ONLY, atb.EGGS])])
    home = atb.HOME.decode() + '<form class="header-search" data-search="1262"></form><input id="self-delivery" checked>'
    _, sushi_url = atb.route(atb.SUSHI)
    requested = ['japanese_food']
    pages = [reply(sushi_url, nav + atb.fixture('single'))]
    if with_milk:
        requested.append('milk')
        pages.append(reply(atb.route(atb.MILK_ONLY)[1], nav + atb.fixture('milk-only-first')))
    data = raw(reply(atb.ROOT + '/', home + nav), reply(atb.ROOT + '/site/setdelivery', {'res': 'ok'}, method='POST'),
               *pages, stores=[store], catalog_host_budget=3 + len(pages),
               catalog_collection_mode='selected', catalog_included_categories=requested)
    report = await collect_to(archive_dsn, clock, data, complete)
    assert (report['coverage'], report['remaining'], report['pages'], report['accepted']) == (
        'selected_showcase', 0, len(pages), 27 if with_milk else 3,
    )
    products = {point.product_key: point for point in await facts(archive_dsn, clock)}
    assert_public_b(products['atb:128128'], 'atb', 128128, store['store_id'], clock, '70.90')
    if with_milk:
        assert_public_b(products['atb:190450'], 'atb', 190450, store['store_id'], clock, '43.50')


async def test_zakaz_selected_archive_reads_only_exact_group_and_charges_tree_once(archive_dsn, clock):
    store = replace(zakaz.METRO, chain='auchan', name='Ашан', store_id='48246415',
                    address='Публічна філія Ашан', city='Київ')
    sample = json.loads((zakaz.FIXTURES / 'selected-pages.json').read_bytes())['milk']
    first, last = sample['results']
    dairy, leaf = first['parent_category_id'], first['category_id']
    milk = 'milk-auchan'
    tree = [zakaz.category('for-animals-auchan'), zakaz.category(dairy, children=[
        zakaz.category(milk, dairy, [zakaz.category(leaf, milk), zakaz.category('vegetable-milk-auchan', milk)]),
    ])]
    # Бюджету вистачає лише на дерево і вибрану підгрупу. Немає відповіді спільного кореня чи карток.
    data = raw(reply(zakaz.tree_url(store), tree),
               reply(zakaz.products_url(store, leaf, size=100), zakaz.envelope(leaf, 2, first, last, available=1)),
               stores=[asdict(store)], catalog_host_budget=2, catalog_zakaz_host_budget=2,
               catalog_collection_mode='selected', catalog_included_categories=['milk', 'pets'],
               catalog_excluded_categories=['pets'])
    report = await collect_to(archive_dsn, clock, data, complete)
    assert (report['coverage'], report['remaining'], report['pages'], report['accepted']) == ('selected', 0, 1, 2)
    points = {fact.product_key: fact for fact in await facts(archive_dsn, clock)}
    assert set(points) == {'auchan:04823005209379', 'auchan:04820184660618'}
    assert_public_b(points['auchan:04823005209379'], 'auchan', first['ean'], store.store_id, clock, '59.90')
    assert_public_b(points['auchan:04820184660618'], 'auchan', last['ean'], store.store_id, clock, '65.50')


async def test_zakaz_shares_budget_between_two_branches_and_preserves_it_on_restart(archive_dsn, clock):
    from test_price_collection import MEGAMARKET

    recorded = json.loads((zakaz.FIXTURES / 'catalog-pages.json').read_bytes())
    row = recorded['metro']['first']['results'][0]
    stores = [replace(zakaz.METRO, address='Публічна філія МЕТРО', city='Київ'),
              replace(zakaz.METRO, chain='megamarket', store_id=MEGAMARKET, name='МегаМаркет',
                      address='Публічна філія МегаМаркет', city='Київ')]
    responses = []
    for store in stores:
        root = f'special-offers-{store.chain}'
        item = dict(row, category_id=root, parent_category_id=root,
                    web_url=row['web_url'].replace('metro.zakaz.ua', f'{store.chain}.zakaz.ua'))
        responses.extend((
            reply(zakaz.tree_url(store), [zakaz.category(root)]),
            reply(zakaz.products_url(store, root, size=100), zakaz.envelope(root, 1, item, available=1)),
        ))
    data = raw(*responses, stores=[asdict(store) for store in stores],
               catalog_host_budget=1, catalog_zakaz_host_budget=2)

    def exhausted(report):
        return (any(complete(target) for target in report['targets'].values())
                and all(target['remaining'] == 0 for target in report['targets'].values()))

    end = await collect_to(archive_dsn, clock, data, exhausted, interrupt=True, project=dict)
    completed, = [target for target in end['targets'].values() if complete(target)]
    assert (completed['pages'], completed['accepted']) == (1, 1)
    point, = await facts(archive_dsn, clock)
    assert_public_b(point, completed['scope']['chain'], row['ean'], completed['scope']['id'], clock, '199')
    again = await collect_to(archive_dsn, clock, data, exhausted, interrupt=True, project=dict)
    assert again['targets'].keys() == end['targets'].keys()
    assert sum(target['pages'] for target in again['targets'].values()) == 1
    assert await facts(archive_dsn, clock) == [point]


@pytest.mark.parametrize('private', [{"headers": {"Authorization": "secret"}}, {"headers": {"Set-Cookie": "secret"}},
                                     {"url": "https://user:secret@example.test/public"}])
def test_rejects_recorded_credentials_without_echoing_them(private):
    with pytest.raises(ArchiveReplayError, match='^invalid_recorded_response$'):
        read_recording(raw({**SAMPLE['responses'][0], **private}))


def test_rejects_private_geography_in_recording():
    with pytest.raises(ArchiveReplayError, match='^invalid_public_store$'):
        read_recording(raw(*SAMPLE['responses'], stores=[{**SILPO, 'home': [50.12, 30.12]}]))
    with pytest.raises(ArchiveReplayError, match='^invalid_archive_policy$'):
        read_recording(raw(*SAMPLE['responses'], city_override='private-city'))


def test_no_live_command_and_no_default_database(monkeypatch, capsys):
    monkeypatch.delenv('PRICE_RADAR_ARCHIVE_DSN', raising=False)
    monkeypatch.setenv('DATABASE_URL', 'postgresql://user:secret@invalid/price_radar')
    assert main([]) == main(['live']) == main(['replay', str(EXAMPLE)]) == 2
    errors = capsys.readouterr().err
    assert 'archive_database_required' in errors
    assert 'secret' not in errors
