from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from yarl import URL

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.atb import AtbProvider
from price_radar.app.providers.base import ProviderError

from test_providers import replay_json, run_with_clock

ROOT = 'https://www.atbmarket.com'
FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures/providers/atb'
HOME = b'''<meta name="csrf-param" content="_csrf-shop"><meta name="csrf-token" content="fixture-token">
<select name="city" id="city">
<option data-cityid="395" data-coord="50.401699,30.252512">\xd0\x9a\xd0\xb8\xd1\x97\xd0\xb2</option>
<option data-cityid="375" data-coord="48.4548677,34.9591055,12">\xd0\x94\xd0\xbd\xd1\x96\xd0\xbf\xd1\x80\xd0\xbe</option>
</select>'''


def search_url(query):
    return str(URL(ROOT + '/sch').with_query(query=query))


def replay(clock):
    card = (FIXTURES / 'search.html').read_bytes()
    stock_url = ROOT + '/shop/shop-store/list-by-city?product_code=97606&city_id=395'
    responses = {
        ('GET', ROOT + '/'): HttpResponse(200, HOME, {'Set-Cookie': 'test_session=first; Path=/'}),
        ('POST', ROOT + '/site/getstore'): HttpResponse(200, (FIXTURES / 'stores.json').read_bytes(), {}),
        ('POST', ROOT + '/site/setdelivery'): replay_json(200, {'res': 'ok'}),
        ('GET', search_url('молоко')): HttpResponse(200, card, {}),
        ('GET', search_url('97606')): HttpResponse(200, card, {}),
        ('GET', search_url('99999')): HttpResponse(200, b'<form class="header-search" data-search="1262"></form>'
            b'<input type="radio" id="self-delivery" name="delivery" value="0" checked>'
            + '<div class="info-page__text-title">В обраній категорії немає товарів</div>'.encode(), {}),
        ('GET', search_url('online')): HttpResponse(200, card.replace(b'200381', b'101332'), {}),
        ('GET', search_url('other')): HttpResponse(200, card.replace(b'data-search="1262"', b'data-search="1292"'), {}),
        ('GET', search_url('failure')): TimeoutError(),
        ('GET', stock_url): replay_json(200, [{'id': 1262, 'shop_id': 200381, 'city_id': 395}]),
    }
    transport = ReplayTransport(responses)
    return AtbProvider(HttpClient(transport, clock, MemoryPauseStore()), clock), transport, responses, stock_url


async def test_store_session_prices_and_city_stock_cache(clock):
    provider, transport, responses, stock_url = replay(clock)
    stores = await run_with_clock(provider.stores((50.4501, 30.5234), 'Київ'), clock)
    store, other = stores
    assert (store.store_id, other.store_id, store.city) == ('1262', '1292', 'Київ')
    assert (store.lat, store.lon) == (50.4459719382, 30.4167577657)
    offer, discount = await run_with_clock(provider.search(store, 'молоко', 2), clock)
    assert (discount.product_key, discount.price, discount.old_price, discount.conditional_offer) == (
        'atb:135089', Decimal('43.50'), Decimal('51.80'), None)
    assert discount.image == 'https://src.zakaz.atbmarket.com/cache/photos/111301/catalog_list_111301.jpg'
    assert (offer.product_key, offer.store_id, offer.price_scope) == ('atb:97606', '1262', 'store')
    assert (offer.price, offer.old_price, offer.ean, offer.stock) == (Decimal('69.50'), None, None, 'unknown')
    assert (offer.size_value, offer.size_unit) == (300, 'g')
    assert (offer.sale_kind, offer.pack_count) == ("packaged", None)
    assert offer.conditional_offer == 'З карткою АТБ — 65.96 ₴'
    assert offer.url == ROOT + '/product/moloko-300g-icna-zgusene-z-cukrom-ta-kakao'
    assert offer.image.endswith('catalog_list_108251.png')
    pickup_post = transport.requests.index(('POST', ROOT + '/site/setdelivery'))
    assert transport.request_headers[pickup_post]['Cookie'] == 'test_session=first'
    assert await run_with_clock(provider.fetch_offer(store, '99999'), clock) is None
    assert (await run_with_clock(provider.fetch_offer(store, '97606'), clock)).product_key == offer.product_key
    assert await run_with_clock(provider.availability(store, [offer]), clock) == {offer.product_key: 'in_stock'}
    assert await run_with_clock(provider.availability(other, [offer]), clock) == {offer.product_key: 'out_of_stock'}
    assert transport.requests.count(('GET', stock_url)) == 1
    responses[('GET', stock_url)] = HttpResponse(404, 'Товар не знайдено'.encode(), {})
    clock.advance(timedelta(days=1))
    assert await run_with_clock(provider.availability(store, [offer]), clock) == {offer.product_key: 'out_of_stock'}
    assert transport.requests.count(('GET', stock_url)) == 2


@pytest.mark.parametrize('wrong_shop', ['online', 'other'])
async def test_never_uses_another_shop_price(clock, caplog, wrong_shop):
    provider, transport, _, _ = replay(clock)
    store, _ = await run_with_clock(provider.stores((50.4501, 30.5234), 'Київ'), clock)
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(provider.search(store, wrong_shop, 1), clock)
    assert '1262' in caplog.text
    assert transport.requests.count(('POST', ROOT + '/site/setdelivery')) == 2
    with pytest.raises(ProviderError, match='unavailable'):
        await run_with_clock(provider.search(store, 'failure', 1), clock)
