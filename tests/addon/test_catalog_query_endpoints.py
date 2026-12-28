from datetime import timedelta
from decimal import Decimal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from price_radar.app.catalog.food_panel import FOOD_PATH
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.product_priorities import save_priorities
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE

from test_bootstrap_consumer import _card, _consumer, _price
from test_bootstrap_consumer import _release as bootstrap_release
from test_catalog_access import ADMIN, MEMBER, ROLE, _panel
from test_catalog_worker import choose, enable, page, product, route, setup, until
from test_product_panel import PREFIX
from test_silpo import LOCAL, fixture
from test_silpo_catalog import selected_route
from test_store_discovery import body


API = '/api/catalog/query'
PANEL = '/products/catalog/query'


def offers(result):
    return {offer['product_key']: offer for item in result['items'] for offer in item['offers']}


async def published(open_client, postgres_dsn, clock, tmp_path):
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(41, title='Мед акацієвий 300 г', stock=7),
                      product(42, title='Мед квітковий 300 г', stock=8)),
    })
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    return api, transport


async def test_selected_sprats_publish_variant_price_and_votes_without_product_requests(
        open_client, postgres_dsn, clock, tmp_path):
    request = selected_route('rybna-4912', 0, 100)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        request: page(*fixture('catalog-fish')['canned']),
    })
    await choose(api, clock, tmp_path, ['canned_fish'])
    start = len(transport.requests)
    await enable(api, catalog_host_budget=1)
    await until(api, clock, lambda state: state['state'] == 'complete')
    result = await body(api, 'POST', API, json={'mode': 'search', 'text': 'шпроти', 'category': 'canned_fish'})
    found = offers(result)
    assert {key: (entry['price'], entry['review']['mean'], entry['review']['count'])
            for key, entry in found.items()} == {
        'silpo:329571': (269, 3.7, 78), 'silpo:635344': (199, 4.8, 12),
        'silpo:221171': (299, 4.6, 22), 'silpo:888767': (159, 4.6, 21),
    }
    premium = found['silpo:888767']
    assert (premium['unit_price'], premium['unit_price_unit']) == (993.75, 'kg')
    assert premium['old_price'] is None and premium['promo_until'] is None
    assert not offers(await body(api, 'POST', API, json={'category': 'lightly_salted_fish'}))
    assert transport.requests[start:] == [request]


async def test_live_publication_search_owned_offer_and_absence_invalidate_cursor(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, transport = await published(open_client, postgres_dsn, clock, tmp_path)
    db = api.app[DATABASE]
    request = {'version': 1, 'mode': 'search', 'text': 'мед', 'page_size': 1}
    before = list(transport.requests)
    first = await body(api, 'POST', API, json=request)
    assert first['total'] == first['offer_total'] == 2 and first['next_cursor']
    assert (await body(api, 'POST', API, json={**request, 'text': 'акац'}))['total'] == 1
    after = {**request, 'cursor': first['next_cursor']}
    second = await body(api, 'POST', API, json=after)
    by_key = offers(first) | offers(second)
    assert set(by_key) == {'silpo:41', 'silpo:42'} and second['next_cursor'] is None
    assert all((entry['source'], entry['status'], entry['price']) == ('catalog', 'live', 199)
               for entry in by_key.values())
    assert transport.requests == before

    await body(api, 'POST', '/api/watchlist', json={'kind': 'product', 'product_key': 'silpo:41'})
    clock.advance(timedelta(seconds=1))
    watch = Offer('silpo', LOCAL, 'store', '41', 'Мед акацієвий 300 г', Decimal(170),
                  'https://silpo.ua/product/med-41', 'in_stock', clock.now(), category='med-4922')
    await db.record_observation(watch, clock.now())
    changed = await api.post(API, json=after)
    assert changed.status == 409 and await changed.json() == {'error': 'selection_changed'}
    merged = await body(api, 'POST', API, json={**request, 'page_size': 10})
    assert merged['offer_total'] == 2
    assert (offers(merged)['silpo:41']['source'], offers(merged)['silpo:41']['price']) == ('offers', 170)

    clock.advance(timedelta(seconds=1))
    await db.mark_not_found('silpo:42', LOCAL, clock.now())
    current = offers(await body(api, 'POST', API, json={**request, 'page_size': 10}))['silpo:42']
    assert (current['source'], current['status'], current['price'], current['reference_price']) == (
        'catalog', 'not_found', None, 199,
    )
    assert current['confirmed_absent_at'] is not None
    available = await body(api, 'POST', API, json={'stock': 'in_stock'})
    assert set(offers(available)) == {'silpo:41'}
    fresh = await body(api, 'POST', API, json=request)
    clock.advance(timedelta(seconds=1))
    await db.record_availability(LOCAL, {'silpo:41': ('out_of_stock', Decimal(0))}, clock.now())
    stale = await api.post(API, json={**request, 'cursor': fresh['next_cursor']})
    assert stale.status == 409 and await stale.json() == {'error': 'selection_changed'}
    assert (await body(api, 'POST', API, json={'stock': 'in_stock'}))['offer_total'] == 0


async def test_catalog_http_never_accepts_body_or_service_identity_and_binds_private_cursor(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, _ = await published(open_client, postgres_dsn, clock, tmp_path)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    request = {'version': 1, 'page_size': 1}
    public = await body(api, 'POST', API, json=request)
    assert all(item['personal'] is None for item in public['items'])
    assert await body(api, 'POST', API, headers=ADMIN, json=request) == public
    forged = await api.post(API, json={**request, 'owner': ADMIN['X-Remote-User-Id']})
    assert forged.status == 400 and await forged.json() == {'error': 'unknown_catalog_parameter'}
    assert await save_priorities(api.app[DATABASE], ADMIN['X-Remote-User-Id'], {'category': 'honey', 'hidden': True})
    async with _panel(api, clock, tmp_path, roles) as panel:
        anonymous = await panel.post(PANEL, headers=PREFIX, json=request)
        assert anonymous.status == 200 and anonymous.headers['Cache-Control'] == 'private, no-store'
        assert offers(await anonymous.json()).keys() == offers(public).keys()
        assert not roles.requests
        denied = await panel.post(PANEL, headers={**PREFIX, 'X-Price-Radar-Personal': 'true'}, json=request)
        assert denied.status == 403
        personal = await body(panel, 'POST', PANEL, headers=ADMIN, json=request)
        assert personal['total'] == 0
        assert (await body(panel, 'POST', PANEL, headers=ADMIN, json={'text': 'мед'}))['total'] == 0
        key = public['items'][0]['variant_key']
        entry = {'ingredients': 'мед', 'composition': 4, 'experience': 5}
        assert await save_priorities(api.app[DATABASE], ADMIN['X-Remote-User-Id'], {'key': key, 'entry': entry})
        shown = await body(panel, 'POST', PANEL, headers=ADMIN, json={**request, 'show_hidden': True})
        assert shown['items'][0]['personal'] == entry
        member = await body(panel, 'POST', PANEL, headers=MEMBER, json=request)
        assert member['items'][0]['personal'] is None
        assert shown['total'] == 2 and shown['next_cursor']
        other = await panel.post(PANEL, headers=MEMBER, json={**request, 'show_hidden': True,
                                                             'cursor': shown['next_cursor']})
        assert other.status == 409 and await other.json() == {'error': 'selection_changed'}
        invalid = await panel.post(PANEL, headers=ADMIN, json={**request, 'owner': MEMBER['X-Remote-User-Id']})
        assert invalid.status == 400


async def test_catalog_filter_uses_confirmed_d8_evidence_and_invalidates_existing_pages(
    open_client, postgres_dsn, clock, tmp_path,
):
    category = 'vytrymani-parmezan-gauda-chedder-inshi-5011'
    api, _, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(61, category, title='Сир коров’ячий 45% у сухій речовині 0 днів', stock=6),
                      product(62, category, title='Сир коров’ячий 45% у сухій речовині 10 днів', stock=6)),
    })
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    role = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    field = 'cheese_aging_days'
    base = {'category': 'cheese', 'page_size': 1}
    first = await body(api, 'POST', API, json=base)
    assert first['total'] == 2 and first['next_cursor']
    target = offers(await body(api, 'POST', API, json={**base, 'page_size': 2}))['silpo:61']
    filtered = {**base, 'filters': [{'key': field, 'op': 'eq', 'value': 0}]}
    assert target['field_states'][field]['state'] == 'inferred'
    assert (await body(api, 'POST', API, json=filtered))['total'] == 0

    req = {'product_key': 'silpo:61', 'card_hash': target['card']['content_hash']}
    async with _panel(api, clock, tmp_path, role) as panel:
        current = await body(panel, 'GET', FOOD_PATH, headers=PREFIX, params=req)
        edit = await panel.post(FOOD_PATH, headers=ADMIN, json={
            **req, 'registry_version': current['registry_version'], 'revision': current['revision'],
            'field': field, 'state': 'value', 'value': 0, 'raw': '0 днів', 'locator': 'label/front',
            'reason': 'Підтверджено етикеткою',
        })
        assert edit.status == 201, await edit.text()
        verified = await body(panel, 'POST', PANEL, headers=PREFIX, json=filtered)
        assert verified == await body(api, 'POST', API, json=filtered)
    assert set(offers(verified)) == {'silpo:61'}
    assert offers(verified)['silpo:61']['attributes'][field] == 0
    assert offers(verified)['silpo:61']['field_states'][field]['state'] == 'known'
    version = await api.post(API, json={**base, 'cursor': first['next_cursor']})
    assert version.status == 409 and await version.json() == {'error': 'selection_changed'}
    invalid = await api.post(API, json={**base, 'filters': [{'key': 'unregistered', 'op': 'eq', 'value': 0}]})
    assert invalid.status == 400 and (await invalid.json())['error'] == 'unknown_catalog_filter'


async def test_incomplete_next_night_cannot_replace_snapshot_and_time_expires_it(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, _, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(41, title='Мед акацієвий 300 г', stock=7),
                      product(42, title='Мед квітковий 300 г', stock=8)),
    })
    await enable(api)
    completed = await until(api, clock, lambda state: state['state'] == 'complete')
    request = {'mode': 'search', 'text': 'мед', 'page_size': 1}
    first = await body(api, 'POST', API, json=request)
    unfinished = product(99, title='Мед недовиданий', stock=2)
    replies[route()] = page(unfinished, total=2)
    replies[route(offset=1)] = page(unfinished, offset=1, total=2)
    clock.advance(timedelta(hours=24, minutes=1))
    failed = await until(api, clock, lambda state: state['state'] == 'incomplete')
    assert failed['last_complete'] == completed['last_complete']
    expired = await api.post(API, json={**request, 'cursor': first['next_cursor']})
    assert expired.status == 409
    current = await body(api, 'POST', API, json={**request, 'page_size': 10})
    assert set(offers(current)) == {'silpo:41', 'silpo:42'}
    assert all((offer['status'], offer['price'], offer['reference_price']) == ('stale_price', None, 199)
               for offer in offers(current).values())
    clock.advance(timedelta(hours=12))
    assert (await body(api, 'POST', API, json=request))['total'] == 0


async def test_real_archive_card_can_be_found_without_promoting_history_to_live_price(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, _, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(41, title='Мед акацієвий 300 г', stock=7)),
    })
    await choose(api, clock, tmp_path, ['pantry'], ['buckwheat'])
    key, repo = Ed25519PrivateKey.generate(), tmp_path / 'archive'
    bootstrap_release(repo, key, [_card('honey', 'honey'), _price('honey', 'honey'),
                                  _card('41', 'honey'), _price('41', 'honey')])
    service = _consumer(api, clock, repo, key, tmp_path / 'archive-staging')
    try:
        await service.start()
        await service.refresh()
        assert (await service.status())['state'] == 'complete'
    finally:
        await service.close()

    request = {'mode': 'search', 'text': 'hon'}
    assert (await body(api, 'POST', API, json=request))['total'] == 0
    archived = await body(api, 'POST', API, json={**request, 'include_archive': True})
    entry = offers(archived)['silpo:honey']
    assert (entry['source'], entry['status'], entry['store_id']) == ('archive', 'archive', LOCAL)
    assert (entry['price'], entry['reference_price'], entry['review']) == (None, None, None)
    history = await body(api, 'GET', '/api/history', params={'product_key': entry['product_key']})
    assert [(point['day'], point['price']) for point in history['points']] == [('2025-01-18', 100)]

    number = {'text': '41', 'include_archive': True}
    assert offers(await body(api, 'POST', API, json=number))['silpo:41']['source'] == 'archive'
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    assert (await body(api, 'POST', API, json=number))['total'] == 0
    match = await body(api, 'POST', API, json={'text': 'акац', 'include_archive': True})
    assert offers(match)['silpo:41']['source'] == 'catalog'

    await api.app[DATABASE].record_observation(Offer(
        'silpo', LOCAL, 'store', 'honey', 'Мед гречаний', Decimal(84),
        'https://silpo.ua/product/honey', 'in_stock', clock.now(), category='med-4922',
    ), clock.now())
    assert (await body(api, 'POST', API, json={**request, 'include_archive': True}))['total'] == 0
    updated = await body(api, 'POST', API, json={'text': 'греч', 'include_archive': True})
    assert offers(updated)['silpo:honey']['price'] == 84


async def test_search_never_revives_superseded_titles(open_client, postgres_dsn, clock, tmp_path):
    api, transport = await published(open_client, postgres_dsn, clock, tmp_path)
    before = list(transport.requests)
    clock.advance(timedelta(seconds=1))
    await api.app[DATABASE].record_observation(Offer(
        'silpo', LOCAL, 'store', '41', 'Мед травневий', Decimal(170),
        'https://silpo.ua/product/med-41', 'in_stock', clock.now(), category='med-4922',
    ), clock.now())
    older = clock.now() - timedelta(minutes=1)
    await api.app[DATABASE].record_observation(Offer(
        'silpo', LOCAL, 'store', '42', 'Мед соняшниковий', Decimal(132),
        'https://silpo.ua/product/med-42', 'in_stock', older, category='med-4922',
    ), older)
    for text, keys in [('акац', set()), ('соняш', set()), ('трав', {'silpo:41'}), ('мед', {'silpo:41', 'silpo:42'})]:
        result = await body(api, 'POST', API, json={'text': text, 'mode': 'search', 'include_archive': True})
        assert set(offers(result)) == keys
    assert transport.requests == before


async def test_text_filter_keeps_other_titles_as_gtin_family_and_hidden_evidence(
    open_client, postgres_dsn, clock, tmp_path,
):
    package = dict(barcodes=['4820000195461'], displayRatio='250 г', ratio='шт', weighted=False, stock=7)
    api, _, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(product(91, 'med-4922', title='Квітковий мед 250 г', **package),
                      product(92, 'grechka-4872', title='Десерт гречаний 250 г', **package)),
    })
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    full = await body(api, 'POST', API, json={})
    assert full['total'] == 1 and full['offer_total'] == 2
    for text, sku in [('квіт', 'silpo:91'), ('десерт', 'silpo:92')]:
        result = await body(api, 'POST', API, json={'text': text})
        assert set(offers(result)) == {sku}
        assert result['items'][0]['family_key'] == full['items'][0]['family_key']
    assert await save_priorities(api.app[DATABASE], ADMIN['X-Remote-User-Id'], {'category': 'honey', 'hidden': True})
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    async with _panel(api, clock, tmp_path, roles) as panel:
        request = {'text': 'десерт'}
        hidden = await body(panel, 'POST', PANEL, headers=ADMIN, json=request)
        assert hidden['total'] == 0
        shown = await body(panel, 'POST', PANEL, headers=ADMIN, json={**request, 'show_hidden': True})
        assert set(offers(shown)) == {'silpo:92'}


async def test_assistant_recommendations_keep_only_current_sprat_offers_and_verified_votes(
    open_client, postgres_dsn, clock, tmp_path,
):
    def tin(sku, stock, count):
        return product(sku, title=f'Шпроти тестові {sku} в олії 190 г', displayRatio='190г', weighted=False,
                       ratio='шт', price=149, oldPrice=189, stock=stock, guestProductRating=4.6,
                       guestProductRatingCount=count)

    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(tin(41, 3, 40), tin(42, 0, 20), tin(43, None, 50), tin(44, 5, 0),
                      product(45, title='Мед липовий 100 г', stock=5)),
    })
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    request = {'version': 1, 'mode': 'recommendations', 'text': 'шпроти', 'page_size': 6}
    before = list(transport.requests)
    result = await body(api, 'POST', API, json=request)
    rows = offers(result)
    assert result['offer_total'] == 2 and set(rows) == {'silpo:41', 'silpo:44'}
    rated = rows['silpo:41']
    assert (rated['status'], rated['card']['size_value'], rated['unit_price_unit']) == ('live', 190, 'kg')
    assert rated['review']['mean'] == 4.6 and rated['review']['count'] == 40
    assert rows['silpo:44']['review'] is None
    assert transport.requests == before
