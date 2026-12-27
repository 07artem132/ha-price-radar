import asyncio
from datetime import date, timedelta
from decimal import Decimal

from price_radar.app.http import ChallengeNotPassed, HttpResponse, ReplayTransport
from price_radar.app.reference.pereplata import pereplata_query
from price_radar.app.server import DATABASE

from test_catalog_access import ADMIN, ROLE, SETTINGS, _panel
from test_minfin import DAIRY, ROOT, PROSTONASHE, YAGOTYN, YAGOTYN_SVG, recorded
from test_price_collection import Catalogue, METRO, fixture, wait_for_scan
from test_providers import replay_json
from test_reference_pereplata import KYIV_TEXT
from test_store_discovery import CF_CHALLENGE, FakeBrowser, body, drive, health, open_ready

METRO_EAN = '4823005203865'
OTHER_EAN = '4823005209379'  # Tested Minfin card has it only as Auchan/Megamarket.


def watch_offer(catalog, gtin, title=None):
    catalog.ean = '0' + gtin
    catalog.product = {**fixture('product'), 'ean': catalog.ean, 'title': title or fixture('product')['title']}
    catalog.responses[catalog.search_route(METRO)] = replay_json(200, {'results': [catalog.product]})
    catalog.offer(METRO)


def graph(year, month):
    reply = recorded('yagotyn.svg')
    return HttpResponse(200, reply.body.replace(b'05.11.2026', f'05.{month:02d}.{year}'.encode())
                        .replace(b'13.12.2026', f'13.{month:02d}.{year}'.encode()), {})


def minfin_routes(catalog):
    routes = {
        ROOT: recorded('root.html'), DAIRY: recorded('group.html'), YAGOTYN: recorded('yagotyn.html'),
        PROSTONASHE: recorded('prostonashe.html'), YAGOTYN_SVG: graph(2025, 1),
    }
    path, params = YAGOTYN_SVG.split('?', 1)
    for month in range(7, 13):
        routes[f'{path}?month=2024-{month:02d}&{params}'] = graph(2024, month)
    catalog.responses.update({('GET', url): response for url, response in routes.items()})


def hits(catalog, host):
    return [url for _, url in catalog.transport.requests if url.startswith(f'https://{host}/')]


async def reference_rows(api):
    async with api.app[DATABASE].acquire() as conn:
        return [tuple(row) for row in await conn.fetch('''
            SELECT source, chain, gtin, day, price, region, promo FROM reference_prices ORDER BY source, chain, day
        ''')]


async def quota(api, clock, tmp_path):
    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        path = '/products/catalog/storage'
        before = await body(panel, 'GET', path, headers=ADMIN)
        assert before['reason'] == 'storage_unknown'
        assert (await body(panel, 'POST', path, headers=ADMIN, json={
            'revision': before['revision'], 'quota_bytes': 1 << 40, 'reserve_bytes': 1 << 25,
        }))['reason'] is None


async def morning(api, clock, source, *, hours=24):
    previous = await health(api)
    clock.advance(timedelta(hours=hours))
    await wait_for_scan(api, since=previous['last_scan'], clock=clock, timeout=10)
    # Джерела послідовні: оновлення індексу й завершення кожного джерела — окремі ознаки поступу.
    reference = previous['reference']
    while reference[source]['last_run'] == previous['reference'][source]['last_run']:
        baseline = reference
        async with asyncio.timeout(10):
            while reference == baseline:
                clock.advance(timedelta(seconds=1))
                await asyncio.sleep(0.05)
                reference = (await health(api))['reference']
    return reference[source]


async def configure(open_client, dsn, clock, tmp_path, catalog, *, sources, browser=None):
    api = await open_ready(open_client, dsn, catalog.transport, data_dir=tmp_path, scan_times=('09:00',),
                           reference_sources=sources, browser=browser)
    await drive(clock, catalog.settings(api))
    await wait_for_scan(api, clock=clock, timeout=10)
    return api


async def test_minfin_uses_same_chain_and_backfills_new_watch_only_once(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    minfin_routes(catalog)
    watch_offer(catalog, OTHER_EAN)
    api = await configure(open_client, postgres_dsn, clock, tmp_path, catalog, sources=('minfin',))
    await quota(api, clock, tmp_path)
    await drive(clock, catalog.watch(api, clock))

    first = await morning(api, clock, 'minfin', hours=1)
    assert first['state'] == 'ok' and first['indexed_at']
    assert not await reference_rows(api)
    assert hits(catalog, 'index.minfin.com.ua') == [ROOT, DAIRY, PROSTONASHE, YAGOTYN]
    assert (await health(api))['reference']['pereplata']['state'] == 'disabled'
    assert not hits(catalog, 'pereplata.com.ua')

    watch_offer(catalog, METRO_EAN)
    await drive(clock, catalog.watch(api, clock))
    second = await morning(api, clock, 'minfin')
    assert second['state'] == 'ok' and second['indexed_at'] == first['indexed_at']
    calls = hits(catalog, 'index.minfin.com.ua')
    assert [call.split('?', 1)[1][:13] for call in calls if '?month=' in call] == [
        f'month=2024-{month:02d}' for month in range(12, 6, -1)
    ]
    assert calls.count(YAGOTYN_SVG) == 1
    rows = await reference_rows(api)
    assert {(source, chain, gtin, region, promo) for source, chain, gtin, _, _, region, promo in rows} == {
        ('minfin', 'metro', METRO_EAN, None, 'unknown'),
    }
    assert {(day, price) for _, _, _, day, price, _, _ in rows} == {
        (date(year, month, day), price) for year, month in [(2024, m) for m in range(7, 13)] + [(2025, 1)]
        for day, price in [(5, Decimal('67.60')), (13, Decimal('71.24'))]
    }
    await morning(api, clock, 'minfin')
    assert hits(catalog, 'index.minfin.com.ua') == [*calls, YAGOTYN_SVG]
    assert await reference_rows(api) == rows

    refreshed = await morning(api, clock, 'minfin', hours=24 * 6)
    assert refreshed['indexed_at'] > first['indexed_at']
    assert hits(catalog, 'index.minfin.com.ua') == [
        *calls, YAGOTYN_SVG, ROOT, DAIRY, PROSTONASHE, YAGOTYN, YAGOTYN_SVG,
    ]

    catalog.responses['GET', DAIRY] = recorded('category.html')
    changed = await morning(api, clock, 'minfin', hours=24 * 7)
    assert (changed['state'], changed['reason'], changed['indexed_at']) == (
        'error', 'format_changed', refreshed['indexed_at'],
    )
    rejected = hits(catalog, 'index.minfin.com.ua')
    assert rejected[-2:] == [ROOT, DAIRY]
    assert (await morning(api, clock, 'minfin'))['reason'] == 'format_changed'
    assert hits(catalog, 'index.minfin.com.ua') == rejected
    assert await reference_rows(api) == rows


async def test_reference_gate_checks_storage_then_effective_scope(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    minfin_routes(catalog)
    watch_offer(catalog, METRO_EAN)
    api = await configure(open_client, postgres_dsn, clock, tmp_path, catalog, sources=('minfin', 'pereplata'))
    await drive(clock, catalog.watch(api, clock))
    assert (await morning(api, clock, 'pereplata', hours=1))['reason'] == 'storage_unknown'
    await quota(api, clock, tmp_path)
    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        selection = await body(panel, 'GET', SETTINGS, headers=ADMIN)
        await body(panel, 'POST', SETTINGS, headers=ADMIN, json={
            **selection, 'collection_mode': 'selected', 'included_categories': [], 'excluded_categories': [],
        })
    assert (await morning(api, clock, 'pereplata'))['reason'] == 'empty_scope'
    assert (await health(api))['reference']['minfin']['reason'] == 'empty_scope'
    assert not hits(catalog, 'index.minfin.com.ua') and not hits(catalog, 'pereplata.com.ua')

    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        selection = await body(panel, 'GET', SETTINGS, headers=ADMIN)
        await body(panel, 'POST', SETTINGS, headers=ADMIN, json={
            **selection, 'included_categories': ['pantry'],
        })
    assert (await morning(api, clock, 'pereplata'))['state'] == 'ok'
    assert hits(catalog, 'index.minfin.com.ua') == [ROOT]
    assert not hits(catalog, 'pereplata.com.ua') and not await reference_rows(api)


async def test_pereplata_budget_rollover_date_and_restart(open_client, postgres_dsn, clock, tmp_path):
    day = date(2026, 12, 16)
    clock.advance(day - clock.today())
    catalog = Catalogue()
    watch_offer(catalog, METRO_EAN)
    first = pereplata_query(METRO_EAN, 'Київ').url
    second = pereplata_query(OTHER_EAN, 'Київ').url
    text = '\n'.join(line for line in KYIV_TEXT.splitlines() if not line.startswith('- VARUS:'))
    text = text.replace('26 грудня о 08:59', '16 грудня о 04:57')
    catalog.responses['GET', first] = HttpResponse(200, text.replace(OTHER_EAN, METRO_EAN).encode(), {})
    undated = text.replace('Ціни оновлено 16 грудня о 04:57 за Києвом. ', '')
    catalog.responses['GET', second] = HttpResponse(200, undated.encode(), {})
    api = await configure(open_client, postgres_dsn, clock, tmp_path, catalog, sources=('pereplata',))
    await quota(api, clock, tmp_path)
    await drive(clock, catalog.watch(api, clock))
    watch_offer(catalog, OTHER_EAN, title='Інший точний варіант')
    await drive(clock, catalog.watch(api, clock))
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("INSERT INTO reference_collection (source, budget_day, requests) VALUES ('pereplata', $1, 299)",
                           clock.today())

    assert (await morning(api, clock, 'pereplata', hours=1))['state'] == 'ok'
    assert hits(catalog, 'pereplata.com.ua') == [first]
    rows = await reference_rows(api)
    assert rows and {row[3] for row in rows} == {day}
    await api.close()
    api = await open_ready(open_client, postgres_dsn, catalog.transport, data_dir=tmp_path, scan_times=('09:00',),
                           reference_sources=('pereplata',))
    report = await morning(api, clock, 'pereplata')
    assert hits(catalog, 'pereplata.com.ua') == [first, second, first]
    assert report['diagnostics'] == {'missing_update': 1}
    assert await reference_rows(api) == rows
    await api.close()

    disabled = await open_ready(open_client, postgres_dsn, catalog.transport, data_dir=tmp_path, reference_sources=())
    assert (await health(disabled))['reference']['pereplata']['state'] == 'disabled'
    assert await reference_rows(disabled) == rows


async def test_pereplata_human_challenge_pauses_only_its_source(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    minfin_routes(catalog)
    watch_offer(catalog, METRO_EAN)
    route = 'GET', pereplata_query(METRO_EAN, 'Київ').url
    browser = FakeBrowser({route: ChallengeNotPassed()})
    catalog.responses[route] = CF_CHALLENGE
    api = await configure(open_client, postgres_dsn, clock, tmp_path, catalog,
                          sources=('minfin', 'pereplata'), browser=browser)
    await quota(api, clock, tmp_path)
    await drive(clock, catalog.watch(api, clock))
    report = await morning(api, clock, 'pereplata', hours=1)
    assert (report['state'], report['reason']) == ('paused', 'challenge_not_passed')
    assert browser.requests == [route]
    assert (await health(api))['reference']['minfin']['state'] == 'ok'
    assert {row[0] for row in await reference_rows(api)} == {'minfin'}


async def test_pereplata_discards_retargeted_gtin_response_without_refunding_its_request(
        open_client, postgres_dsn, clock, tmp_path):
    clock.advance(date(2026, 12, 16) - clock.today())
    catalog = Catalogue()
    watch_offer(catalog, METRO_EAN)
    url = pereplata_query(METRO_EAN, 'Київ').url
    route = 'GET', url
    ready = asyncio.get_running_loop().create_future()
    catalog.responses[route] = ready
    api = await configure(open_client, postgres_dsn, clock, tmp_path, catalog, sources=('pereplata',))
    await quota(api, clock, tmp_path)
    await drive(clock, catalog.watch(api, clock))
    text = '\n'.join(line for line in KYIV_TEXT.splitlines() if not line.startswith('- VARUS:'))
    reply = HttpResponse(200, text.replace(OTHER_EAN, METRO_EAN)
                         .replace('26 грудня о 08:59', '16 грудня о 04:57').encode(), {})
    run = asyncio.create_task(morning(api, clock, 'pereplata', hours=1))
    try:
        async with asyncio.timeout(10):
            while route not in catalog.transport.requests:
                if run.done():
                    raise AssertionError(await run)
                await asyncio.sleep(0.01)
        async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
            saved = await body(panel, 'GET', SETTINGS, headers=ADMIN)
            await body(panel, 'POST', SETTINGS, headers=ADMIN, json={
                **saved, 'collection_mode': 'selected', 'included_categories': [], 'excluded_categories': [],
            })
    finally:
        if not ready.done():
            ready.set_result(reply)
        report = await run
    assert (report['state'], report['reason']) == ('paused', 'scope_changed')
    assert hits(catalog, 'pereplata.com.ua') == [url]
    assert not await reference_rows(api)
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT requests FROM reference_collection WHERE source = 'pereplata'") == 1

    async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
        current = await body(panel, 'GET', SETTINGS, headers=ADMIN)
        await body(panel, 'POST', SETTINGS, headers=ADMIN, json={**current, 'collection_mode': 'all'})
    catalog.responses[route] = reply
    assert (await morning(api, clock, 'pereplata'))['state'] == 'ok'
    assert hits(catalog, 'pereplata.com.ua') == [url, url]
    assert {row[2] for row in await reference_rows(api)} == {METRO_EAN}


async def test_scope_change_discards_the_inflight_graph_and_stops_backfill(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    minfin_routes(catalog)
    watch_offer(catalog, METRO_EAN)
    api = await configure(open_client, postgres_dsn, clock, tmp_path, catalog, sources=('minfin',))
    await quota(api, clock, tmp_path)
    await drive(clock, catalog.watch(api, clock))
    route = 'GET', YAGOTYN_SVG
    gate = asyncio.get_running_loop().create_future()
    catalog.responses[route] = gate
    run = asyncio.create_task(morning(api, clock, 'minfin', hours=1))
    try:
        async with asyncio.timeout(10):
            while route not in catalog.transport.requests:
                if run.done():
                    raise AssertionError(await run)
                await asyncio.sleep(0.01)
        async with _panel(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b'', {})})) as panel:
            selection = await body(panel, 'GET', SETTINGS, headers=ADMIN)
            await body(panel, 'POST', SETTINGS, headers=ADMIN, json={
                **selection, 'collection_mode': 'selected', 'included_categories': [], 'excluded_categories': [],
            })
    finally:
        if not gate.done():
            gate.set_result(graph(2025, 1))
        report = await run
    assert (report['state'], report['reason']) == ('paused', 'scope_changed')
    assert not await reference_rows(api)
    assert hits(catalog, 'index.minfin.com.ua')[-1] == YAGOTYN_SVG
