import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from functools import partial
from pathlib import Path

import pytest

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.server import DATABASE, SCHEDULER
from test_avrora import LOCAL as AVRORA_LOCAL, catalog as avrora_catalog
from test_catalog_access import ADMIN, ROLE, SETTINGS, _panel
from test_eva import STORE as EVA_STORE, locations as eva_locations
from test_price_collection import wait_for_scan
from test_providers import replay_json
from test_silpo import BRANCHES, LOCAL, OTHER, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_silpo_catalog import HONEY, selected_route
from test_store_discovery import CENTER, body, drive, health, open_ready


def route(branch=LOCAL, offset=0):
    return 'GET', f'{BRANCHES}/{branch}/products?mustHavePromotion=false&limit=100&offset={offset}'


def product(sku, category='med-4922', **values):
    return {**fixture('catalog-last')['items'][0], 'externalProductId': sku, 'sectionSlug': category, **values}


def page(*rows, offset=0, total=None):
    return replay_json(200, {'items': rows, 'limit': 100, 'offset': offset,
                             'total': len(rows) if total is None else total})


async def setup(open_client, postgres_dsn, clock, tmp_path, responses, *, panel_port=None):
    replies = {**catalog(), control(LOCAL): catalog_ready(LOCAL), control(OTHER): catalog_ready(OTHER), **responses}
    transport = ReplayTransport(replies)
    api = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                           panel_port=panel_port, reference_sources=())
    result = await drive(clock, body(api, 'POST', '/api/settings', json={**CENTER, 'chains': ['silpo']}))
    assert result['stores'][0]['store_id'] == LOCAL
    await wait_for_scan(api, clock=clock, timeout=15)
    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        storage = '/products/catalog/storage'
        before = await body(panel, 'GET', storage, headers=ADMIN)
        assert before['reason'] == 'storage_unknown'
        confirmed = await body(panel, 'POST', storage, headers=ADMIN, json={
            'revision': before['revision'], 'quota_bytes': 1 << 40, 'reserve_bytes': 1 << 25,
        })
        assert confirmed['reason'] is None
    return api, transport, replies


async def settings(api, **values):
    policy = (await body(api, 'GET', '/api/settings'))['policy']
    return await body(api, 'POST', '/api/settings', json={'policy': {
        'schema_version': policy['schema_version'], 'revision': policy['revision'], 'values': values,
    }})


async def choose(api, clock, directory, included, excluded=()):
    async with _panel(api, clock, directory, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        current = await body(panel, 'GET', SETTINGS, headers=ADMIN)
        await body(panel, 'POST', SETTINGS, headers=ADMIN, json={
            **current, 'collection_mode': 'selected', 'included_categories': included,
            'excluded_categories': list(excluded),
        })


async def enable(api, **values):
    await settings(api, catalog_window=['07:00', '11:00'], catalog_enabled=True, **values)


async def until(api, clock, pred):
    async with asyncio.timeout(20):
        while True:
            entry = (await health(api))['catalog']['chains']['silpo']
            if pred(entry):
                return entry
            await asyncio.sleep(0.02)
            clock.advance(timedelta(milliseconds=250))


async def rows(api, sql):
    async with api.app[DATABASE].acquire() as conn:
        return [tuple(row) for row in await conn.fetch(sql)]


async def test_avrora_and_eva_discovery_does_not_enable_catalog_collection(open_client, postgres_dsn, clock, tmp_path):
    transport = ReplayTransport({**avrora_catalog(), **eva_locations()})
    api = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                           reference_sources=())
    selected = await drive(clock, body(api, 'POST', '/api/settings', json={**CENTER, 'chains': ['avrora', 'eva']}))
    assert {store['chain']: store['store_id'] for store in selected['stores']} == {
        'avrora': AVRORA_LOCAL, 'eva': EVA_STORE.store_id,
    }
    await wait_for_scan(api, clock=clock, timeout=15)
    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        storage = '/products/catalog/storage'
        before = await body(panel, 'GET', storage, headers=ADMIN)
        verified = await body(panel, 'POST', storage, headers=ADMIN, json={
            'revision': before['revision'], 'quota_bytes': 1 << 40, 'reserve_bytes': 1 << 25,
        })
        assert verified['reason'] is None
    network = list(transport.requests)
    await enable(api)
    async with asyncio.timeout(5):
        while not await rows(api, '''
            SELECT revision FROM catalog_schedule_history
            WHERE schedule @> '{"targets":[{"id":"avrora:2771","supported":false},{"id":"eva:eva-329","supported":false}]}'
        '''):
            await asyncio.sleep(0.02)
    chains = (await health(api))['catalog']['chains']
    assert {key: (status['state'], status['reason'], status['last_complete']) for key, status in chains.items()} == {
        'avrora': ('unsupported', 'branch_availability_requires_product_requests', None),
        'eva': ('unsupported', 'search_is_bounded_and_branch_inventory_unavailable', None),
    }
    assert await rows(api, 'SELECT chain FROM catalog_runs') == []
    assert transport.requests == network


async def test_mixed_page_respects_manual_scope_before_any_product_write(open_client, postgres_dsn, clock, tmp_path):
    mixed = page(product(41), product(42, 'maslo-4980'), product(43, 'grechka-4872'),
                 product(44, None), product(45, price=None))
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): mixed})
    await choose(api, clock, tmp_path, ['pantry'], ['buckwheat'])
    assert (await health(api))['catalog']['chains']['silpo']['state'] == 'disabled'
    await enable(api)
    status = await until(api, clock, lambda state: state['state'] == 'incomplete')
    assert {k: status[k] for k in ('received', 'accepted', 'excluded', 'unselected', 'unclassified', 'missing')} == {
        'received': 5, 'accepted': 1, 'excluded': 1, 'unselected': 1, 'unclassified': 1, 'missing': 1,
    }
    assert status['last_complete'] is None and status['coverage'] == 'selected'
    assert await rows(api, 'SELECT product_key FROM products') == [('silpo:41',)]
    assert await rows(api, 'SELECT product_key FROM catalog_cards') == [('silpo:41',)]
    assert await rows(api, 'SELECT product_key, scope_id, price, watch_seen, catalog_seen, winner_source FROM prices') == [
        ('silpo:41', LOCAL, 199, False, True, 'catalog'),
    ]
    assert await rows(api, 'SELECT product_key, stock FROM catalog_snapshot') == [('silpo:41', 'out_of_stock')]
    assert await rows(api, 'SELECT product_key FROM offers') == []
    assert await body(api, 'GET', '/api/watchlist') == []
    assert sum('mustHavePromotion' in str(call) for call in transport.requests) == 1


async def test_two_ha_keep_independent_scope_on_the_same_mixed_nightly_pages(open_client, postgres_dsn, clock, tmp_path):
    first_home = tmp_path / 'first'
    second_home = tmp_path / 'second'
    first_home.mkdir()
    second_home.mkdir()
    first = [product(i, 'grechka-4872') for i in range(1000, 1100)]
    # «Корм для собак» має доведений slug у fixtures/taxonomy/silpo-categories.json.
    second = [product(1100, 'med-4922'), product(1101, 'maslo-4980'),
              product(1102, 'korm-dlia-sobak-4715', title='Корм для собак'),
              product(1103, 'unmapped', title='Корм для собак')]
    routes = {route(): page(*first, total=104), route(offset=100): page(*second, offset=100, total=104)}
    no_pets, no_pets_http, _ = await setup(open_client, postgres_dsn, clock, first_home, routes)
    pets, pets_http, _ = await setup(partial(open_client, instance='second'), postgres_dsn, clock,
                                    second_home, routes)
    await choose(no_pets, clock, first_home, ['pantry', 'dog_food'], ['buckwheat', 'pets'])
    await choose(pets, clock, second_home, ['pet_food'])
    baselines = len(no_pets_http.requests), len(pets_http.requests)

    await enable(no_pets)
    await enable(pets)
    for api, expected in ((no_pets, (1, 101, 1, 1)), (pets, (1, 0, 102, 1))):
        state = await until(api, clock, lambda row: row['state'] == 'incomplete')
        assert tuple(state[key] for key in ('accepted', 'excluded', 'unselected', 'unclassified')) == expected
    for transport, before in zip((no_pets_http, pets_http), baselines, strict=True):
        assert transport.requests[before:] == [route(), route(offset=100)]
    for api, sku in ((no_pets, 1100), (pets, 1102)):
        for table in ('products', 'catalog_cards', 'prices', 'catalog_snapshot'):
            assert await rows(api, f'SELECT product_key FROM {table}') == [(f'silpo:{sku}',)]


@pytest.mark.parametrize('switch_back', [False, True])
async def test_scheduled_need_matching_drops_an_inflight_response_after_catalog_retarget(
        open_client, postgres_dsn, clock, tmp_path, switch_back):
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {})
    await settings(api, scan_times=['08:05'])
    await choose(api, clock, tmp_path, ['pantry'], ['buckwheat', 'pets'])
    await body(api, 'POST', '/api/watchlist', json={'kind': 'need', 'query': 'мед'})
    search = search_route(LOCAL, 'мед', 20)
    allowed = product(1201, 'med-4922', title='Мед бджолиний')
    excluded = product(1202, 'grechka-4872', title='Мед гречаний')
    unproved = product(1203, 'unmapped', title='Мед без категорії')
    result = replay_json(200, {'items': [allowed, excluded, unproved]})
    pending = asyncio.get_running_loop().create_future()
    replies[search] = pending
    replies[detail_route(LOCAL, 1201)] = replay_json(200, allowed)
    replies[detail_route(LOCAL, 1202)] = replay_json(200, excluded)
    replies[detail_route(LOCAL, 1203)] = replay_json(200, unproved)

    before = len(transport.requests)
    clock.advance(timedelta(minutes=5))
    try:
        await until(api, clock, lambda _: search in transport.requests[before:])
        await choose(api, clock, tmp_path, ['pets'], ['pets'])
        if switch_back:
            await choose(api, clock, tmp_path, ['pantry'], ['buckwheat', 'pets'])
    finally:
        if not pending.done():
            pending.set_result(result)
    await until(api, clock, lambda _: not api.app[SCHEDULER].running)
    assert transport.requests[before:] == [search]
    for table in ('products', 'prices', 'offers', 'watch_products'):
        assert await rows(api, f'SELECT product_key FROM {table}') == []

    if not switch_back:
        await choose(api, clock, tmp_path, ['pantry'], ['buckwheat', 'pets'])
    replies[search] = result
    prior = (await body(api, 'GET', '/api/scan'))['last_scan']
    assert await body(api, 'POST', '/api/scan') == {'started': True}
    await wait_for_scan(api, since=prior, clock=clock, timeout=10)
    resumed = transport.requests[before + 1:]
    assert resumed[0] == search and detail_route(LOCAL, 1201) in resumed
    assert set(resumed) == {search, detail_route(LOCAL, 1201)}
    assert await rows(api, 'SELECT product_key FROM products') == [('silpo:1201',)]
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:1201',)]
    assert await rows(api, 'SELECT product_key FROM watch_products') == [('silpo:1201',)]

    await choose(api, clock, tmp_path, ['honey'], ['pantry'])
    before = len(transport.requests)
    prior = (await body(api, 'GET', '/api/scan'))['last_scan']
    clock.advance(timedelta(days=1))
    await wait_for_scan(api, since=prior, clock=clock, timeout=10)
    assert transport.requests[before:] == []
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:1201',)]


async def test_empty_scope_keeps_manual_product_scan_without_automatic_matches(
        open_client, postgres_dsn, clock, tmp_path):
    search = search_route(LOCAL, 'гречка', 20)
    detail = detail_route(LOCAL, 1301)
    buckwheat = product(1301, 'grechka-4872', title='Гречка')
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        search: replay_json(200, {'items': [buckwheat]}), detail: replay_json(200, buckwheat),
    })
    await choose(api, clock, tmp_path, ['buckwheat'], ['pantry'])
    before = len(transport.requests)
    found = await drive(clock, body(api, 'GET', '/api/search?q=гречка&chain=silpo&limit=20'))
    [offer] = found['offers']
    key = offer['product_key']
    assert key == 'silpo:1301'
    assert transport.requests[before:] == [search]
    assert await rows(api, 'SELECT product_key FROM prices') == []
    await body(api, 'POST', '/api/watchlist', json={'kind': 'product', 'product_key': key})
    await body(api, 'POST', '/api/watchlist', json={'kind': 'need', 'query': 'гречка'})
    prior = (await body(api, 'GET', '/api/scan'))['last_scan']
    clock.advance(timedelta(seconds=1))
    assert await body(api, 'POST', '/api/scan') == {'started': True}
    await wait_for_scan(api, since=prior, clock=clock, timeout=10)
    assert set(transport.requests[before + 1:]) == {detail}
    assert await rows(api, 'SELECT product_key FROM prices') == [(key,)]
    assert await rows(api, """
        SELECT w.kind, wp.product_key FROM watch_products wp JOIN watches w ON w.id = wp.watch_id
    """) == [('product', key)]


async def test_empty_selection_stops_network_and_resume_keeps_previous_prices(open_client, postgres_dsn, clock, tmp_path):
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): page(product(71))})
    await choose(api, clock, tmp_path, ['honey'], ['pantry'])
    await enable(api)
    await until(api, clock, lambda item: item.get('reason') == 'empty_scope')
    expected = Path(__file__).resolve().parents[1] / 'fixtures/api/catalog-empty-scope.json'
    assert (await health(api))['catalog'] == json.loads(expected.read_text(encoding='utf-8'))
    assert not any('mustHavePromotion' in str(call) for call in transport.requests)
    assert not await rows(api, 'SELECT id FROM catalog_runs')
    await choose(api, clock, tmp_path, ['pantry'])
    status = await until(api, clock, lambda item: item['state'] == 'complete')
    assert status['last_complete'] and status['accepted'] == 1
    await choose(api, clock, tmp_path, [])
    await until(api, clock, lambda item: item.get('reason') == 'empty_scope')
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:71',)]
    assert sum('mustHavePromotion' in str(call) for call in transport.requests) == 1


@pytest.mark.parametrize('bad', ['store', 'cycle', 'total'])
async def test_partial_route_never_replaces_snapshot_or_writes_bad_page(open_client, postgres_dsn, clock, tmp_path, bad):
    start = page(*(product(i) for i in range(1, 101)), total=101)
    last = page(product(2 if bad == 'cycle' else 101, branchId=OTHER if bad == 'store' else LOCAL),
                offset=100, total=102 if bad == 'total' else 101)
    api, _, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): start, route(offset=100): last})
    await enable(api)
    status = await until(api, clock, lambda item: item['state'] == 'incomplete')
    assert (status['pages'], status['accepted'], status['last_complete']) == (1, 100, None)
    assert await rows(api, 'SELECT count(*) FROM prices') == [(100,)]
    assert await rows(api, 'SELECT count(*) FROM catalog_pages') == [(1,)]


async def test_last_paid_page_commits_and_does_not_repeat_after_restart(open_client, postgres_dsn, clock, tmp_path):
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): page(product(101))})
    await enable(api, catalog_host_budget=1)
    status = await until(api, clock, lambda item: item['state'] == 'complete')
    assert status['remaining'] == 0 and status['accepted'] == 1
    await api.close()
    restarted = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                                 reference_sources=())
    current = await until(restarted, clock, lambda item: item['state'] == 'complete')
    assert current['last_complete'] == status['last_complete'] and current['remaining'] == 0
    assert sum('mustHavePromotion' in str(call) for call in transport.requests) == 1
    assert await rows(restarted, 'SELECT count(*) FROM catalog_runs') == [(1,)]


async def test_restart_after_page_commit_resumes_at_first_uncommitted_offset(open_client, postgres_dsn, clock, tmp_path):
    blocked = asyncio.get_running_loop().create_future()
    start = page(*(product(i) for i in range(1, 101)), total=101)
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path,
                                          {route(): start, route(offset=100): blocked})
    await enable(api, catalog_host_budget=3)
    await until(api, clock, lambda state: route(offset=100) in transport.requests and state['pages'] == 1)
    assert await rows(api, 'SELECT count(*) FROM catalog_publications') == [(0,)]
    await api.close()
    assert blocked.cancelled()
    replies[route(offset=100)] = page(product(101), offset=100, total=101)
    restarted = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                                 reference_sources=())
    status = await until(restarted, clock, lambda entry: entry['state'] == 'complete')
    assert (status['pages'], status['accepted'], status['remaining']) == (2, 101, 0)
    assert transport.requests.count(route()) == 1 and transport.requests.count(route(offset=100)) == 2
    assert await rows(restarted, 'SELECT count(*) FROM prices') == [(101,)]
    assert await rows(restarted, 'SELECT count(*) FROM catalog_publications') == [(1,)]


@pytest.mark.parametrize('trigger', ['manual', 'scheduled', 'disabled', 'selection'])
async def test_inflight_page_yields_and_cannot_write_to_a_changed_scope(
    open_client, postgres_dsn, clock, tmp_path, trigger,
):
    blocked = asyncio.get_running_loop().create_future()
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): blocked})
    last_scan = (await health(api))['last_scan']
    await enable(api, scan_times=['08:05'], catalog_host_budget=2)
    await until(api, clock, lambda entry: route() in transport.requests)
    replies[route()] = page(product(302), product(303, 'maslo-4980'))
    direct = selected_route(HONEY, 0, 100)
    replies[direct] = page(product(302))
    if trigger == 'manual':
        assert (await body(api, 'POST', '/api/scan'))['started']
    elif trigger == 'scheduled':
        clock.advance(timedelta(minutes=5))
    elif trigger == 'disabled':
        await settings(api, catalog_enabled=False)
        await until(api, clock, lambda entry: entry['state'] == 'disabled')
        assert await rows(api, 'SELECT count(*) FROM prices') == [(0,)]
        await enable(api, catalog_host_budget=2)
    else:
        await choose(api, clock, tmp_path, ['honey'])
    status = await until(api, clock, lambda entry: entry['state'] == 'complete')
    requests = [request for request in transport.requests if request in (route(), direct)]
    assert blocked.cancelled() and requests == [route(), direct if trigger == 'selection' else route()]
    assert status['remaining'] == 0 and status['pages'] == 1
    if trigger in {'manual', 'scheduled'}:
        assert (await health(api))['last_scan'] != last_scan
    expected = [('silpo:302',)] if trigger == 'selection' else [('silpo:302',), ('silpo:303',)]
    assert await rows(api, 'SELECT product_key FROM prices ORDER BY product_key') == expected


@pytest.mark.parametrize('change', ['lease', 'window', 'budget'])
async def test_obsolete_paid_response_is_not_published_after_handoff(
    open_client, postgres_dsn, clock, tmp_path, change,
):
    blocked = asyncio.get_running_loop().create_future()
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): blocked})
    await enable(api, catalog_host_budget=2)
    await until(api, clock, lambda entry: route() in transport.requests)
    replies[route()] = page(product(552))
    if change == 'lease':
        worker = api.app[SCHEDULER].catalog
        store, = await worker.discovery.selected_stores(refresh=False)
        async with api.app[DATABASE].acquire() as conn:
            selection = await worker.runs.selection(conn)
        replacement = await worker.runs.acquire(store, clock.today(), selection)
        assert replacement.row['pages'] == 0
        blocked.set_result(page(product(551)))
    else:
        if change == 'budget':
            await settings(api, catalog_host_budget=1)
            expected = 'host_budget_exhausted'
        else:
            await settings(api, catalog_window=['09:00', '11:00'])
            expected = 'outside_window'
        await until(api, clock, lambda entry: entry['reason'] == expected)
        assert not await rows(api, 'SELECT product_key FROM prices')
        assert transport.requests.count(route()) == 1
        if change == 'budget':
            await settings(api, catalog_host_budget=2)
        else:
            clock.advance(timedelta(hours=1))
    status = await until(api, clock, lambda entry: entry['state'] == 'complete')
    assert status['remaining'] == 0 and status['pages'] == 1
    assert transport.requests.count(route()) == 2
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:552',)]
    assert await rows(api, 'SELECT count(*) FROM catalog_publications') == [(1,)]
    if change == 'window':
        async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
            coverage = await body(panel, 'GET', '/products/catalog/coverage?days=7', headers=ADMIN)
        night, = coverage['windows']
        target, = night['targets']
        assert target['target_id'] == f'silpo:{LOCAL}'
        assert night['window_start'] == (await rows(api, 'SELECT starts_at FROM catalog_windows'))[0][0].isoformat()


async def test_interrupted_catalog_shows_shared_host_pause_until_it_can_resume(
    open_client, postgres_dsn, clock, tmp_path,
):
    blocked = asyncio.get_running_loop().create_future()
    search = search_route(LOCAL, 'гречка', 20)
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): blocked, search: HttpResponse(429, b'', {}),
    })
    await enable(api, catalog_host_budget=2)
    await until(api, clock, lambda entry: route() in transport.requests)
    await settings(api, catalog_enabled=False)
    await until(api, clock, lambda entry: entry['state'] == 'disabled' and blocked.cancelled())
    # Пауза записана для хоста, але перерваний обхід не отримував цієї відповіді.
    await drive(clock, body(api, 'GET', '/api/search?q=гречка&chain=silpo&limit=20'))
    assert 'sf-ecom-api.silpo.ua' in (await health(api))['host_pauses']
    await api.close()

    replies[route()] = page(product(71))
    restarted = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                                 reference_sources=())
    clock.advance(timedelta(minutes=1))
    await enable(restarted, catalog_host_budget=2)
    current = (await health(restarted))['catalog']['chains']['silpo']
    assert (current['state'], current['reason'], current['remaining']) == ('paused', 'paused', 1)
    assert transport.requests.count(route()) == 1
    clock.advance(timedelta(hours=1))
    resumed = await until(restarted, clock, lambda entry: entry['state'] == 'complete')
    assert (resumed['remaining'], resumed['pages'], resumed['accepted']) == (0, 1, 1)
    assert transport.requests.count(route()) == 2


async def test_host_pause_preserves_last_complete_and_budget_across_restart(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): page(product(61))})
    await enable(api, catalog_host_budget=2)
    published = await until(api, clock, lambda entry: entry['state'] == 'complete')
    replies[route()] = HttpResponse(403, b'', {})
    clock.advance(timedelta(days=1))
    paused = await until(api, clock, lambda entry: entry['reason'] == 'paused')
    assert paused['last_complete'] == published['last_complete'] and paused['pages'] == 0
    assert paused['remaining'] == 1 and transport.requests.count(route()) == 2
    await api.close()
    restarted = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                                 reference_sources=())
    clock.advance(timedelta(seconds=30))
    resumed = await until(restarted, clock, lambda entry: entry['state'] == 'paused')
    assert (resumed['last_complete'], resumed['remaining']) == (published['last_complete'], 1)
    assert transport.requests.count(route()) == 2
    assert await rows(restarted, 'SELECT product_key FROM prices') == [('silpo:61',)]


async def test_selected_silpo_families_skip_pets_and_do_not_request_children_twice(
        open_client, postgres_dsn, clock, tmp_path):
    recorded = fixture('catalog-staples')
    requests = {selected_route(root, 0, 100, children=True): page(*recorded[root])
                for root in ('kovbasy-4735', 'yaitsia-528')}
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, requests)
    await choose(api, clock, tmp_path, ['cat_food', 'sausage', 'eggs', 'dog_food'], ['pets'])
    start = len(transport.requests)
    await enable(api, catalog_host_budget=2)
    result = await until(api, clock, lambda state: state['state'] == 'complete')
    assert (result['pages'], result['accepted'], result['remaining'], result['coverage']) == (2, 9, 0, 'selected')
    assert transport.requests[start:] == list(requests)
    assert await rows(api, """
        SELECT product_key, price FROM prices WHERE product_key IN ('silpo:1017680', 'silpo:931825')
        ORDER BY product_key
    """) == [
        ('silpo:1017680', Decimal('128.40')), ('silpo:931825', Decimal('42.99')),
    ]


async def test_fish_exclusion_skips_cans_and_never_relabels_preserves(open_client, postgres_dsn, clock, tmp_path):
    request = selected_route('slabosolena-ryba-4441', 0, 100)
    salted, neighbour = fixture('catalog-fish')['salted']
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {request: page(salted, neighbour)})
    await choose(api, clock, tmp_path, ['fish'], ['canned_fish'])
    start = len(transport.requests)
    await enable(api, catalog_host_budget=1)
    state = await until(api, clock, lambda result: result['state'] == 'incomplete')
    assert (state['accepted'], state['unclassified']) == (1, 1)
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:549775',)]
    assert transport.requests[start:] == [request]


async def test_silpo_cheese_selection_does_not_treat_sauces_as_cheese(open_client, postgres_dsn, clock, tmp_path):
    mixed = page(*fixture('catalog-staples')['syry-1468'])
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): mixed})
    await choose(api, clock, tmp_path, ['cheese'])
    start = len(transport.requests)
    await enable(api)
    result = await until(api, clock, lambda state: state['state'] == 'incomplete')
    assert (result['accepted'], result['unclassified']) == (4, 1)
    assert transport.requests[start:] == [route()]
    assert {key for key, in await rows(api, 'SELECT product_key FROM prices')} == {
        'silpo:571255', 'silpo:571805', 'silpo:1024458', 'silpo:1011259',
    }


async def test_duplicate_filtered_sku_cannot_prove_completeness(open_client, postgres_dsn, clock, tmp_path):
    first = page(product(1, 'maslo-4980'), *(product(i) for i in range(2, 101)), total=102)
    last = page(product(1, 'maslo-4980'), product(102), offset=100, total=102)
    api, _, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): first, route(offset=100): last})
    # Кава не має прямої вибірки; SKU поза вибором теж входять до звірки спільного списку.
    await choose(api, clock, tmp_path, ['honey', 'coffee'])
    await enable(api)
    report = await until(api, clock, lambda state: state['state'] == 'incomplete')
    assert report['reason'] == 'duplicate_sku' and report['last_complete'] is None
    assert report['pages'] == 1 and report['accepted'] == 99 and report['unselected'] == 1
    assert await rows(api, 'SELECT count(*) FROM catalog_page_fingerprints') == [(0,)]
    assert await rows(api, "SELECT product_key FROM products WHERE product_id IN ('1', '102')") == []


async def test_selected_online_target_uses_night_budget_and_does_not_replace_store(open_client, postgres_dsn,
                                                                                  clock, tmp_path):
    from test_online_service import MAU, MAU_URL, _response, _target

    request = ('GET', MAU_URL)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(71)), request: _response('maudau/product.html'),
    })
    service = api.app[SCHEDULER].catalog.online
    await service.save_selection({'revision': 0, 'targets': [_target('maudau', MAU)]})
    assert request not in transport.requests
    await enable(api, catalog_host_budget=1)
    report = await until(api, clock, lambda state: state['state'] == 'complete')
    assert report['accepted'] == 1 and report['remaining'] == 0
    assert await rows(api, 'SELECT host, attempts FROM catalog_host_attempts ORDER BY host') == [
        ('maudau.com.ua', 1), ('sf-ecom-api.silpo.ua', 1),
    ]
    assert transport.requests.count(request) == 1
    item, = (await service.read(source='maudau'))['offers']
    assert item['source'] == 'maudau' and item['price_kop'] > 0
    assert await rows(api, 'SELECT chain FROM catalog_publications') == [('silpo',)]
    assert await rows(api, 'SELECT status, requests FROM online_runs') == [('observed', 1)]


async def test_night_budget_charges_one_page_for_multiple_online_targets(open_client, postgres_dsn, clock, tmp_path):
    from test_online_service import MAU, MAU_LIST, MAU_SECTION, _response, _target

    request = ('GET', MAU_LIST)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(71)), request: _response('maudau/category.html'),
    })
    service = api.app[SCHEDULER].catalog.online
    await service.save_selection({'revision': 0, 'targets': [
        _target('maudau', MAU_SECTION, kind='category'), _target('maudau', MAU, category=MAU_SECTION),
        _target('maudau', 'missing', category=MAU_SECTION),
    ]})
    await enable(api, catalog_host_budget=1)
    await until(api, clock, lambda state: state['state'] == 'complete')
    assert await rows(api, "SELECT attempts FROM catalog_host_attempts WHERE host = 'maudau.com.ua'") == [(1,)]
    assert await rows(api, 'SELECT status, requests, accepted FROM online_runs ORDER BY status') == [
        ('not_seen', 0, 0), ('observed', 0, 1), ('partial', 1, 2),
    ]
    assert transport.requests.count(request) == 1


async def test_prom_batch_yields_to_a_manual_scan_during_the_second_card(open_client, postgres_dsn, clock, tmp_path):
    from test_online_service import PROM, PROM_IDS, PROM_STOREFRONT, _prom_listing, _prom_url, _response

    storefront = ('GET', PROM_STOREFRONT)
    first, second = ('GET', PROM), ('GET', _prom_url(PROM_IDS[1]))
    blocked = asyncio.get_running_loop().create_future()
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(71)), storefront: _response('prom/category.html'),
        first: _response('prom/retail-and-wholesale.html'), second: blocked,
    })
    service = api.app[SCHEDULER].catalog.online
    await service.save_selection({'revision': 0, 'targets': list(map(_prom_listing, PROM_IDS[:2]))})
    prior = (await health(api))['last_scan']
    await enable(api, catalog_host_budget=4)
    await until(api, clock, lambda _: second in transport.requests)
    assert await rows(api, "SELECT product_key FROM online_observations WHERE source = 'prom'") == []

    replies[second] = _response(f'prom/{PROM_IDS[1]}.html')
    assert (await body(api, 'POST', '/api/scan'))['started']
    await wait_for_scan(api, since=prior, clock=clock, timeout=10)
    await until(api, clock, lambda state: state['state'] == 'complete')
    assert blocked.cancelled()
    assert [request for request in transport.requests if request in (storefront, first, second)] == [
        storefront, first, second, storefront, first, second,
    ]
    assert await rows(api, "SELECT status, requests FROM online_runs WHERE source = 'prom' ORDER BY requests") == [
        ('observed', 1), ('observed', 2),
    ]
    assert await rows(api, "SELECT host, attempts FROM catalog_host_attempts WHERE host LIKE '%prom.ua' ORDER BY host") == [
        ('prom.ua', 4), ('welvart.prom.ua', 2),
    ]


@pytest.mark.parametrize('collect_food', [False, True])
async def test_atb_does_not_request_unproven_roots_and_never_reports_full_store(
    open_client, postgres_dsn, clock, tmp_path, collect_food,
):
    from test_atb import ROOT, replay
    from test_atb_catalog import FEED, LITTER, MILK, PETS, SUSHI, fixture as atb_page, menu, route as atb_route

    _, _, replies, _ = replay(clock)
    homepage = replies['GET', ROOT + '/']
    nav = menu([(PETS, [FEED, LITTER]), MILK, SUSHI]).encode()
    pickup = b'<form class="header-search" data-search="1262"></form><input id="self-delivery" checked>'
    replies['GET', ROOT + '/'] = HttpResponse(200, homepage.body + pickup + nav, {})
    replies[atb_route(SUSHI)] = HttpResponse(200, nav + atb_page('single').encode(), {})
    replies[atb_route(FEED)] = HttpResponse(200, nav + atb_page('feed-first').encode(), {})
    replies[atb_route(FEED, 2)] = HttpResponse(200, nav + atb_page('feed-last').encode(), {})
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, replies)
    selected = await drive(clock, body(api, 'POST', '/api/settings', json={
        **CENTER, 'chains': ['atb'], 'store_overrides': {'atb': '1262'},
    }))
    assert selected['stores'][0]['store_id'] == '1262'
    await wait_for_scan(api, clock=clock, timeout=15)
    baseline = len(transport.requests)
    await enable(api)
    assert (await health(api))['catalog']['chains']['atb'] == {
        'state': 'unsupported', 'reason': 'full_store_inventory_unverified', 'last_complete': None,
    }
    async with asyncio.timeout(5):
        while not await rows(api, '''
            SELECT revision FROM catalog_schedule_history
            WHERE schedule @> '{"targets":[{"id":"atb:1262","mode":"full","supported":false}]}'
        '''):
            await asyncio.sleep(0.02)
    await choose(api, clock, tmp_path, ['butter', 'dog_food'])
    assert (await health(api))['catalog']['chains']['atb'] == {
        'state': 'unsupported', 'reason': 'selected_roots_unverified', 'last_complete': None,
    }
    assert len(transport.requests) == baseline
    await choose(api, clock, tmp_path, ['japanese_food', 'pets'], ['japanese_food', 'pets'])
    assert (await health(api))['catalog']['chains']['atb']['state'] == 'unsupported'
    assert len(transport.requests) == baseline
    assert await rows(api, 'SELECT product_key FROM prices') == []
    if collect_food:
        await choose(api, clock, tmp_path, ['pet_food'])
    else:
        await choose(api, clock, tmp_path, ['japanese_food', 'pets'], ['pets'])
    async with asyncio.timeout(15):
        while True:
            report = (await health(api))['catalog']['chains']['atb']
            if report['state'] in ('incomplete', 'complete'):
                break
            await asyncio.sleep(0.02)
            clock.advance(timedelta(seconds=1))
    assert report['coverage'] == 'selected_showcase'
    requests = [call for call in transport.requests[baseline:] if '/catalog/' in call[1]]
    if collect_food:
        assert requests == [atb_route(FEED), atb_route(FEED, 2)]
        assert (report['received'], report['accepted'], report['unselected']) == (47, 47, 0)
        keys = {key for key, in await rows(api, 'SELECT product_key FROM prices')}
        assert {'atb:130797', 'atb:170964'} <= keys
        assert keys.isdisjoint({'atb:150595', 'atb:191094', 'atb:170315'})
    else:
        assert requests == [atb_route(SUSHI)] and report['accepted'] == 3
    assert await rows(api, 'SELECT DISTINCT scope_id FROM prices') == [('1262',)]
    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        coverage = await body(panel, 'GET', '/products/catalog/coverage?days=7', headers=ADMIN)
    night, = coverage['windows']
    target, = night['targets']
    assert (target['target_id'], target['mode'], target['supported']) == ('atb:1262', 'sample', True)
    assert coverage['modes']['full']['complete'] == 0


async def test_masterzoo_respects_local_exclusions_before_the_first_catalog_request(
    open_client, postgres_dsn, clock, tmp_path,
):
    from dataclasses import replace

    from test_price_collection import Catalogue
    from test_zakaz_catalog import METRO, category, envelope, products_url, tree_url

    branch = replace(METRO, chain='masterzoo', store_id='482917587')
    root = 'cats-masterzoo'
    # Одна картка з широким кодом кореня, не доказ виду корму.
    item = {'ean': '08595602581528', 'title': 'Carnilove 400g', 'price': 47900,
            'category_id': root, 'parent_category_id': root, 'weight': 400, 'unit': 'pcs',
            'web_url': 'https://masterzoo.zakaz.ua/en/products/korm-karnilav-400g-chekhiia--08595602581528/',
            'in_stock': True, 'available_for_cart': True, 'verbose_stock': 'in_stock'}
    tree = 'GET', tree_url(branch)
    listing = 'GET', products_url(branch, root, size=100)
    replies = Catalogue().responses
    replies[tree] = replay_json(200, [category(root)])
    replies[listing] = replay_json(200, envelope(root, 1, item, available=1))
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, replies)
    last = (await health(api))['last_scan']
    clock.advance(timedelta(seconds=1))
    selected = await drive(clock, body(api, 'POST', '/api/settings?scan=true', json={
        **CENTER, 'chains': [branch.chain], 'store_overrides': {branch.chain: branch.store_id},
    }))
    assert [s['store_id'] for s in selected['stores']] == [branch.store_id]
    await wait_for_scan(api, last, clock=clock, timeout=15)
    baseline = len(transport.requests)
    await choose(api, clock, tmp_path, ['milk', 'cat_food'], ['pets'])
    await enable(api)
    async with asyncio.timeout(8):
        while not await rows(api, '''
            SELECT revision FROM catalog_schedule_history
            WHERE schedule @> '{"targets":[{"id":"masterzoo:482917587","mode":"sample"}]}'
        '''):
            await asyncio.sleep(0.02)
    report = (await health(api))['catalog']['chains'][branch.chain]
    assert (report['state'], report['reason']) == ('unsupported', 'selected_roots_unverified')
    assert not await rows(api, 'SELECT id FROM catalog_runs')
    assert len(transport.requests) == baseline

    await choose(api, clock, tmp_path, ['pets'])
    async with asyncio.timeout(15):
        while True:
            report = (await health(api))['catalog']['chains'][branch.chain]
            if report['state'] in ('incomplete', 'complete'):
                break
            await asyncio.sleep(0.02)
            clock.advance(timedelta(seconds=1))
    assert (report['state'], report['accepted']) == ('complete', 1)
    assert transport.requests[baseline:] == [tree, listing]
    assert await rows(api, 'SELECT product_key, scope_id FROM prices') == [('masterzoo:08595602581528', branch.store_id)]


async def test_zakaz_shared_allowance_finishes_one_store_and_prioritizes_the_other_next_night(
    open_client, postgres_dsn, clock, tmp_path,
):
    from dataclasses import replace

    from test_price_collection import MEGAMARKET, METRO, Catalogue, fixture as zakaz_data
    from test_zakaz_catalog import METRO as BRANCH, category, envelope, products_url, tree_url

    branches = {'metro': METRO, 'megamarket': MEGAMARKET}
    store = {name: replace(BRANCH, chain=name, store_id=code) for name, code in branches.items()}
    replies = Catalogue().responses
    cards = zakaz_data('catalog-pages')['metro']
    for name, location in store.items():
        roots = [f'special-offers-{name}']
        if name == 'metro':
            roots.append('new-year-metro')
        replies['GET', tree_url(location)] = replay_json(200, [category(root) for root in roots])
        for root, sample in zip(roots, ('first', 'last')):
            row = cards[sample]['results'][0]
            item = dict(row, category_id=root, parent_category_id=root,
                        web_url=row['web_url'].replace('metro.zakaz.ua', f'{name}.zakaz.ua'))
            replies['GET', products_url(location, root, size=100)] = replay_json(200, envelope(root, 1, item))
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, replies)
    last = (await health(api))['last_scan']
    clock.advance(timedelta(seconds=1))
    selected = await drive(clock, body(api, 'POST', '/api/settings?scan=true', json={
        **CENTER, 'chains': list(branches), 'store_overrides': branches,
    }))
    assert {s['chain']: s['store_id'] for s in selected['stores']} == branches
    await wait_for_scan(api, last, clock=clock, timeout=15)
    await enable(api, catalog_host_budget=6, catalog_zakaz_host_budget=4)

    async def exhausted():
        async with asyncio.timeout(20):
            while True:
                chains = (await health(api))['catalog']['chains']
                if (all(ent.get('remaining') == 0 for ent in chains.values())
                        and any(ent['state'] == 'complete' for ent in chains.values())
                        and sum(ent['pages'] for ent in chains.values()) == 2):
                    return chains
                clock.advance(timedelta(seconds=1))
                await asyncio.sleep(0.02)

    tonight = await exhausted()
    assert tonight['megamarket']['state'] == 'complete'
    assert tonight['metro']['last_complete'] is None
    assert await rows(api, 'SELECT chain, cursor IS NULL FROM catalog_runs ORDER BY chain') == [
        ('megamarket', True), ('metro', False),
    ]
    assert await rows(api, 'SELECT chain FROM catalog_publications') == [('megamarket',)]
    # У першому вікні незавершений корінь не представляє весь магазин.
    from price_radar.app.catalog.calendar import coverage, measured_volumes

    async def receipts():
        db = api.app[DATABASE]
        latest = (await coverage(db, clock.now(), 7))['windows'][-1]
        async with db.acquire() as conn:
            return await measured_volumes(conn, latest, clock.now())

    one_root = {'count': 1, 'page_size': 100}
    assert await receipts() == {f'megamarket:{MEGAMARKET}': {'roots': [one_root], 'extra_attempts': 1}}
    boundary = len(transport.requests)
    clock.advance(timedelta(days=1))
    async with asyncio.timeout(20):
        while not any('/categories/' in url for _, url in transport.requests[boundary:]):
            clock.advance(timedelta(seconds=1))
            await asyncio.sleep(0.02)
    first = next(url for _, url in transport.requests[boundary:] if '/categories/' in url)
    assert first == tree_url(store['metro'])
    async with asyncio.timeout(20):
        while True:
            later = (await health(api))['catalog']['chains']
            if later['metro']['state'] == 'complete':
                break
            await asyncio.sleep(0.02)
            clock.advance(timedelta(seconds=1))
    assert later['metro']['pages'] == 2 and later['metro']['last_complete']
    assert later['megamarket']['last_complete'] == tonight['megamarket']['last_complete']
    assert await rows(api, 'SELECT attempts FROM catalog_host_attempts ORDER BY window_day') == [(4,), (3,)]
    # За інший день потрібні обидва корені, а не вчорашній обсяг сусідньої філії.
    assert await receipts() == {f'metro:{METRO}': {'roots': [one_root, one_root], 'extra_attempts': 1}}


async def test_missed_nights_use_their_own_selection_even_after_restart(open_client, postgres_dsn, clock, tmp_path):
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): page(product(79))})
    await enable(api)
    await until(api, clock, lambda entry: entry['state'] == 'complete')
    await api.close()
    # Одна ціла ніч без процесу. За цей день немає ні спроб, ні catalog_runs.
    clock.advance(timedelta(days=2))
    restarted = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                                 reference_sources=())
    await until(restarted, clock, lambda entry: entry['state'] == 'complete')
    async with restarted.app[DATABASE].acquire() as conn:
        # Зупиняємо саме кінцевий запис вибіркової цілі, не збір і не аналіз.
        await conn.execute('''
            CREATE FUNCTION hold_sample_completion() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                PERFORM pg_advisory_xact_lock(hashtext(current_schema()), 1);
                RETURN NEW;
            END;
            $$;
            CREATE TRIGGER hold_sample_completion BEFORE UPDATE ON catalog_capacity_targets
            FOR EACH ROW WHEN (NEW.mode = 'sample' AND NEW.status = 'complete')
            EXECUTE FUNCTION hold_sample_completion();
        ''')
        async with conn.transaction():
            pid = await conn.fetchval('''
                SELECT pg_backend_pid() FROM pg_advisory_xact_lock(hashtext(current_schema()), 1)
            ''')
            await choose(restarted, clock, tmp_path, ['pantry'])
            async with asyncio.timeout(20):
                while not await conn.fetchval('''
                    SELECT EXISTS (SELECT FROM pg_locks
                        WHERE locktype = 'advisory' AND NOT granted AND $1 = ANY(pg_blocking_pids(pid)))
                ''', pid):
                    await asyncio.sleep(0.02)
                    clock.advance(timedelta(milliseconds=250))
            entry = (await health(restarted))['catalog']['chains']['silpo']
            assert (entry['state'], entry['coverage']) == ('running', 'selected')
    await until(restarted, clock, lambda entry: entry['state'] == 'complete' and entry['coverage'] == 'selected')
    access = {ROLE: HttpResponse(204, b'', {})}
    roles = ReplayTransport(access)
    async with _panel(restarted, clock, tmp_path, roles) as panel:
        url = '/products/catalog/coverage'
        for days in (7, 30):
            result = await body(panel, 'GET', url, params={'days': str(days)}, headers=ADMIN)
            assert result['scheduler_missed_windows'] == 1
            assert result['modes']['full']['complete'] == result['modes']['full']['missed'] == 1
            assert result['modes']['sample']['complete'] == 1
            first, middle, latest = result['windows']
            previous, = first['targets']
            missed, = middle['targets']
            selected, = latest['targets']
            assert previous['target_id'] == missed['target_id'] == selected['target_id'] == f'silpo:{LOCAL}'
            assert previous['target_revision'] == missed['target_revision'] != selected['target_revision']
            assert (missed['attempts'], missed['reason']) == (0, 'scheduler_missed')
            assert len(result['unknown_schedule_days']) == days - 3
        for query in ('', '?days=1', '?days=30&days=7', '?scope=all'):
            assert (await panel.get(url + query, headers=ADMIN)).status == 400
        access[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.get(url + '?days=7', headers=ADMIN)).status == 403
