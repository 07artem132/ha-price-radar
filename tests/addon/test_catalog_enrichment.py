import asyncio
import json
from datetime import datetime, time, timedelta
from io import BytesIO

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image
from yarl import URL

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.clock import KYIV
from price_radar.app.http import HttpResponse
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, REFERENCE_SESSION, SCHEDULER

from test_catalog_access import MEMBER
from test_catalog_worker import choose, enable, page, product, route, rows, settings, setup, until
from test_silpo import LOCAL
from test_store_discovery import body, open_ready

_EAN = '4820000000000'
_SECOND = '4820000000017'
_THIRD = '4820000000024'
_TITLE = 'Мед Липовий Тестовий'
_BRAND = 'Тестова пасіка'
_SHOP_PHOTO = ('GET', 'https://images.silpo.ua/products/300x300/honey.jpg')
_OFF_PHOTO = ('GET', 'https://images.openfoodfacts.org/images/products/482/000/000/0000/front_uk.5.200.jpg')
_PATH = '/products/enrichment'
_FIELDS = 'code,product_name_uk,brands,quantity,ingredients_text_uk,allergens_tags,image_front_small_url,last_modified_t'


def _lookup(ean):
    url = URL(f'https://world.openfoodfacts.org/api/v2/product/{ean}').with_query({'fields': _FIELDS})
    return 'GET', str(url)


def _card(sku, ean=_EAN, **patch):
    return product(sku, **{'title': f'{_TITLE} 250 г', 'barcodes': [ean], 'brandTitle': _BRAND,
                          'displayRatio': '250 г', 'weighted': False, 'ratio': 'шт', 'media': [], 'stock': 9,
                          'icon': None, 'guestProductRating': 4.5, 'guestProductRatingCount': 16, **patch})


def _facts(ean=_EAN, **patch):
    payload = {'status': 1, 'code': ean, 'product': {
        'code': ean, 'quantity': '250 g', 'product_name_uk': _TITLE, 'brands': _BRAND,
        'ingredients_text_uk': 'Липовий мед', 'allergens_tags': ['en:milk'], 'last_modified_t': 1737000000,
        'price': 1, 'stock': 123, 'guestProductRating': 1, **patch,
    }}
    return HttpResponse(200, json.dumps(payload).encode(), {'Content-Type': 'application/json'})


def _jpeg():
    with BytesIO() as target:
        Image.new('RGB', (32, 32), 'orange').save(target, format='JPEG')
        return HttpResponse(200, target.getvalue(), {'Content-Type': 'image/jpeg'})


def _panel(api, clock, path):
    app = api.app
    accounts = app[ACCOUNTS]
    manager = LoginManager(BrowserEngine(path, api.session), accounts, clock, path)
    return TestClient(TestServer(create_panel(manager, accounts, app[DATABASE], allowed_peer='127.0.0.1',
        discovery=app[DISCOVERY], clock=clock, enrichment=app[SCHEDULER].catalog.enrichment,
        reference_session=app[REFERENCE_SESSION])))


async def _expect(api, clock, sql, expected):
    async with asyncio.timeout(12):
        while (observed := await rows(api, sql)) != expected:
            await asyncio.sleep(0.02)
            clock.advance(timedelta(milliseconds=250))
    assert observed == expected


async def _query(api, sku):
    [(version,)] = await rows(api, f"SELECT content_hash FROM catalog_cards WHERE product_key='silpo:{sku}'")
    return {'chain': 'silpo', 'store_id': LOCAL, 'product_key': f'silpo:{sku}', 'card_version': version}


async def _recommendations(client):
    page = await body(client, 'POST', '/api/catalog/query', json={
        'version': 1, 'mode': 'recommendations', 'text': 'Мед', 'page_size': 6,
    })
    return {o['product_key']: o['card'].get('label_evidence') for it in page['items'] for o in it['offers']}


async def test_disabled_budget_and_cursor_survive_restart_without_mutating_prices(open_client, postgres_dsn, clock, tmp_path):
    first, second = _lookup(_EAN), _lookup(_SECOND)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(_card(777), _card(778, _SECOND)), first: _facts(), second: _facts(_SECOND),
    })
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    query = await _query(api, 777)

    async def catalog_card(client):
        page_data = await body(client, 'POST', '/api/catalog/query', json={'text': 'Мед'})
        [offer] = [entry for item in page_data['items'] for entry in item['offers']
                   if entry['product_key'] == query['product_key']]
        return offer['card']

    assert 'catalog_enrichment' not in await catalog_card(api)
    assert await _recommendations(api) == {'silpo:777': None, 'silpo:778': None}
    price_sql = 'SELECT to_jsonb(p) FROM prices p ORDER BY product_key, scope_id'
    stock_sql = 'SELECT to_jsonb(s) FROM catalog_snapshot s ORDER BY run_id, product_key'
    products_sql = 'SELECT to_jsonb(p) FROM products p ORDER BY product_key'
    before = [await rows(api, sql) for sql in (price_sql, stock_sql, products_sql)]
    assert all(before)
    async with _panel(api, clock, tmp_path) as panel:
        assert (await panel.get(_PATH, params=query, headers=MEMBER)).status == 404
    assert first not in transport.requests and second not in transport.requests
    await settings(api, catalog_enrichment_enabled=True, catalog_enrichment_daily_budget=0)
    assert await rows(api, 'SELECT attempts FROM catalog_enrichment_budget') == []
    await settings(api, catalog_enrichment_daily_budget=1)
    await _expect(api, clock, 'SELECT count(*) FROM catalog_enrichment_evidence', [(2,)])
    await api.close()
    restarted = await open_ready(open_client, postgres_dsn, transport, data_dir=tmp_path, scan_times=('01:00',),
                                 reference_sources=())
    version = await catalog_card(restarted)
    assert version['catalog_enrichment'] and version['card_version'] == query['card_version']
    async with _panel(restarted, clock, tmp_path) as panel:
        data = await body(panel, 'GET', _PATH, params=query, headers=MEMBER)
        [ingredients] = data['fields']['ingredients']['evidence']
        assert ingredients['value'] == 'Липовий мед'
        assert ingredients['source_updated_at'] == '2025-01-16T04:00:00+00:00'
        assert ingredients['confidence'] == 'exact_variant'
        assert data['fields']['rating']['evidence'][0]['value'] == {'mean': 4.5, 'count': 16, 'scale': 5}
        assert set(data['fields']) == {'ingredients', 'allergens', 'rating'}
        requests = list(transport.requests)
        assert 'label_evidence' not in version
        labels = await _recommendations(restarted)
        assert labels['silpo:777'] == {key: data['fields'][key] for key in ('ingredients', 'allergens')}
        assert labels['silpo:778'] is None
        assert ingredients['attribution'] == 'Open Food Facts' and ingredients['license'] == 'ODbL / DbCL'
        assert transport.requests == requests
        assert (await panel.get(_PATH, params={**query, 'card_version': 'bad'}, headers=MEMBER)).status == 404
    assert transport.requests.count(first) == 1 and second not in transport.requests
    assert await rows(restarted, 'SELECT attempts FROM catalog_enrichment_budget') == [(1,)]
    tomorrow = clock.now().astimezone(KYIV).date() + timedelta(days=1)
    clock.advance(datetime.combine(tomorrow, time(0, 1), KYIV) - clock.now())
    await _expect(restarted, clock, 'SELECT day::text, attempts FROM catalog_enrichment_budget', [(tomorrow.isoformat(), 1)])
    await _expect(restarted, clock, 'SELECT count(*) FROM catalog_enrichment_evidence', [(4,)])
    assert [await rows(restarted, sql) for sql in (price_sql, stock_sql, products_sql)] == before
    assert transport.requests.count(first) == 1 and transport.requests.count(second) == 1


async def test_excluded_category_ambiguous_packaging_and_wrong_variant_are_not_enriched(
    open_client, postgres_dsn, clock, tmp_path,
):
    allowed, excluded, invalid = _lookup(_EAN), _lookup(_SECOND), _lookup(_THIRD)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(_card(777), _card(778, _SECOND, category='grechka-4872'),
                      _card(779, _THIRD, title=f'{_TITLE} 2×125 г', displayRatio='2*125 г')),
        allowed: _facts(quantity='500 g'), excluded: _facts(_SECOND), invalid: _facts(_THIRD),
    })
    await choose(api, clock, tmp_path, ['pantry'], ['buckwheat'])
    await enable(api, catalog_enrichment_enabled=True)
    await _expect(api, clock, 'SELECT count(*) FROM catalog_enrichment_checks', [(1,)])
    assert [request for request in transport.requests if 'openfoodfacts' in request[1]] == [allowed]
    assert await rows(api, 'SELECT product_key FROM catalog_snapshot ORDER BY product_key') == [('silpo:777',), ('silpo:779',)]
    assert await rows(api, 'SELECT field FROM catalog_enrichment_evidence') == []
    query = await _query(api, 777)
    async with _panel(api, clock, tmp_path) as panel:
        assert set((await body(panel, 'GET', _PATH, params=query, headers=MEMBER))['fields']) == {'rating'}
        await choose(api, clock, tmp_path, ['pantry'], ['honey'])
        assert (await panel.get(_PATH, params=query, headers=MEMBER)).status == 404


async def test_check_accepts_only_verified_branch_day_pack_and_terms_and_obeys_withdrawals(
        open_client, postgres_dsn, clock, tmp_path):
    from dataclasses import replace
    from decimal import Decimal
    from price_radar.app.reference.storage import ReferencePoint, Tombstone, VerifiedFact, apply_release, reference_key

    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(_card(777, stock=20, price=80, oldPrice=None), _card(778, _SECOND, stock=12, price=75, oldPrice=90)),
    })
    await enable(api, catalog_enrichment_enabled=True, catalog_enrichment_daily_budget=0)
    await until(api, clock, lambda state: state['state'] == 'complete')
    query = await _query(api, 777)
    discounted = await _query(api, 778)
    own = 'SELECT to_jsonb(p) FROM prices p ORDER BY product_key, scope_id'
    before = await rows(api, own)
    baseline = list(transport.requests)
    db = api.app[DATABASE]
    session = api.app[REFERENCE_SESSION]
    point = ReferencePoint('minfin', 'silpo', _EAN, f'retailer_branch:{LOCAL}', 'retail', clock.today(),
                           Decimal('79.95'), promo='no', source_url='https://index.minfin.com.ua/synthetic/honey',
                           fetched_at=clock.now())
    others = (replace(point, gtin=_SECOND), replace(point, day=point.day-timedelta(days=1)),
              replace(point, source_scope='city:kyiv'), replace(point, source_scope=f'branch:{LOCAL}'),
              replace(point, source_scope='retailer_branch:other'), replace(point, price_kind='card'),
              replace(point, price_kind='unknown'), replace(point, chain='atb'))
    async with _panel(api, clock, tmp_path) as panel:
        async def comparisons(params):
            return (await body(panel, 'GET', _PATH, params=params, headers=MEMBER))['price_checks']

        async with db.acquire() as conn:
            await apply_release(conn, 'minfin', 1, [VerifiedFact(p, 1, 'R1') for p in (point, *others)])
        assert await comparisons(query) == []  # відновлення ще не звірене з чинним маніфестом
        async with db.acquire() as conn:
            await apply_release(conn, 'minfin', 1, [VerifiedFact(p, 1, 'R1') for p in (point, *others)],
                                current_session=session)
        [check] = await comparisons(query)
        assert check['day'] == point.day.isoformat() and check['source'] == 'minfin'
        assert Decimal(check['price']) == Decimal('79.95') and Decimal(check['catalog_price']) == 80
        assert not check['agrees'] and check['url'] == point.source_url
        assert await comparisons(discounted) == []
        async with db.acquire() as conn:
            await apply_release(conn, 'minfin', 2, [VerifiedFact(replace(point, price=Decimal('80')), 2, 'R2')],
                                base_revision=1, current_session=session)
        [correction] = await comparisons(query)
        assert correction['agrees']
        async with db.acquire() as conn:
            await apply_release(conn, 'minfin', 3, [Tombstone(reference_key(point), 3, 'R3')],
                                base_revision=2, current_session=session)
        assert await comparisons(query) == []
    assert await rows(api, own) == before and transport.requests == baseline


async def _make_due(api, clock):
    await _expect(api, clock, """SELECT true FROM catalog_enrichment_cursor
        WHERE singleton AND lease_until IS NULL AND isfinite(resume_at)""", [(True,)])
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.execute("UPDATE catalog_enrichment_checks SET retry_at='-infinity' WHERE step='off'")
        await conn.execute("""UPDATE catalog_enrichment_cursor
            SET resume_at='-infinity', chain='', store_id='', product_key='' WHERE singleton""")


async def test_lookup_retry_keeps_evidence_and_never_collapses_conflict_or_leaks_photo_url(
    open_client, postgres_dsn, clock, tmp_path,
):
    lookup = _lookup(_EAN)
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(_card(777, icon='honey.jpg')), lookup: _facts(image_front_small_url=_OFF_PHOTO[1]),
        _SHOP_PHOTO: HttpResponse(404, b'', {}), _OFF_PHOTO: _jpeg(),
    })
    await enable(api, catalog_enrichment_enabled=True)
    await _expect(api, clock, "SELECT source FROM catalog_enrichment_evidence WHERE field='photo'", [('open_food_facts',)])
    assert [req for req in transport.requests if req in {_SHOP_PHOTO, _OFF_PHOTO, lookup}] == [_SHOP_PHOTO, lookup, _OFF_PHOTO]
    query = await _query(api, 777)
    async with _panel(api, clock, tmp_path) as panel:
        before = await body(panel, 'GET', _PATH, params=query, headers=MEMBER)
        [photo] = before['fields']['photo']['evidence']
        assert photo['license'] == 'CC BY-SA 3.0' and photo['value'] is None and photo['url'] != _OFF_PHOTO[1]
        response = await panel.get(f'{_PATH}/photo', params=query, headers=MEMBER)
        assert response.status == 200 and response.content_type == 'image/jpeg' and (await response.read()).startswith(b'\xff\xd8')
        assert transport.requests.count(_OFF_PHOTO) == 1
        replies[lookup] = HttpResponse(503, b'', {})
        await _make_due(api, clock)
        await settings(api, catalog_enrichment_daily_budget=21)
        await _expect(api, clock, 'SELECT attempts FROM catalog_enrichment_budget', [(4,)])
        await _expect(api, clock, "SELECT count(*) FROM catalog_enrichment_checks WHERE step='off' AND isfinite(retry_at)", [(1,)])
        assert await body(panel, 'GET', _PATH, params=query, headers=MEMBER) == before
        replies[lookup] = _facts(ingredients_text_uk='Мед, вода')
        await _make_due(api, clock)
        await settings(api, catalog_enrichment_daily_budget=22)
        await _expect(api, clock, "SELECT count(*) FROM catalog_enrichment_evidence WHERE field='ingredients'", [(2,)])
        result = await body(panel, 'GET', _PATH, params=query, headers=MEMBER)
        field = result['fields']['ingredients']
        assert field['state'] == 'conflict'
        assert {entry['value'] for entry in field['evidence']} == {'Липовий мед', 'Мед, вода'}
        labels = (await _recommendations(api))['silpo:777']
        assert labels['ingredients'] == field and set(labels) == {'ingredients', 'allergens'}
        async with api.app[DATABASE].acquire() as conn:
            await conn.execute("UPDATE catalog_enrichment_evidence SET valid_until=$1 WHERE field='ingredients'",
                               clock.now())
        assert set((await _recommendations(api))['silpo:777']) == {'allergens'}
        await settings(api, catalog_enrichment_enabled=False)
        assert (await _recommendations(api))['silpo:777'] is None
        assert transport.requests.count(lookup) == 3 and transport.requests.count(_OFF_PHOTO) == 1

async def test_inflight_lookup_is_cancelled_after_category_scope_changes(open_client, postgres_dsn, clock, tmp_path):
    pending = asyncio.get_running_loop().create_future()
    lookup = _lookup(_EAN)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(_card(777)), lookup: pending,
    })
    await choose(api, clock, tmp_path, ['pantry'])
    await enable(api, catalog_enrichment_enabled=True)
    await until(api, clock, lambda state: state['state'] == 'complete' and lookup in transport.requests)
    await choose(api, clock, tmp_path, ['pantry'], ['honey'])
    await _expect(api, clock, 'SELECT lease_until IS NULL FROM catalog_enrichment_cursor', [(True,)])
    assert pending.cancelled() and transport.requests.count(lookup) == 1
    assert await rows(api, 'SELECT attempts FROM catalog_enrichment_budget') == [(1,)]
    assert await rows(api, 'SELECT field FROM catalog_enrichment_evidence') == []
    assert await rows(api, 'SELECT product_key FROM prices') == [('silpo:777',)]
