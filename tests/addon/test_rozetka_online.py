from datetime import datetime

import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES
from price_radar.app.clock import KYIV
from price_radar.app.history.contract import online_product_id
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.online.selection import READERS, parse_targets
from price_radar.app.online.sources import OnlineTarget
from price_radar.app.settings import InvalidSettings
from test_online_sources import _fixture
from test_store_discovery import drive

ROOT = 'https://rozetka.com.ua/ua/'
FISH = ROOT + 'rybnye-konservy-i-moreprodukty/c4628075/'
SECTION = FISH + 'producer=banga/'
BANGA = ROOT + '611213699/p611213699/'
OTHER = ROOT + '644332730/p644332730/'
FROSCH = ROOT + 'frosch-4001499960260/p353035548/'
FISH_LINE = ROOT + 'fish_line_4750162301113/p15298776/'


def _reader(clock, pages):
    transport = ReplayTransport({('GET', key): HttpResponse(200, body, {}) for key, body in pages.items()})
    return READERS['rozetka'](HttpClient(transport, clock, MemoryPauseStore()), clock), transport


def _target(key, category=None):
    return dict(source='rozetka', kind='product', zone='kyiv', key=key, category=category)


@pytest.mark.parametrize('url, fixture, seller, code, variant, price, availability, gtin', [
    (BANGA, 'banga', 'shop:fantazyagurmana', '611213699', '611213699', 16500, 'in_stock', None),
    (OTHER, 'other', 'shop:apettarum', '644332730', '644332730', 14100, 'in_stock', None),
    (FROSCH, 'frosch', 'rozetka', '353035548', None, 45900, 'in_stock', '4001499974403'),
    (FISH_LINE, 'fish-line', 'rozetka', '15298776', '15298776', 13900, 'out_of_stock', '4750162301113'),
])
async def test_exact_offer_not_other_seller_minimum_old_price_or_code_from_slug(
        clock, url, fixture, seller, code, variant, price, availability, gtin):
    source, transport = _reader(clock, {url: _fixture(f'rozetka/{fixture}.html')})
    result = await source.observe(OnlineTarget('product', url))
    assert (result.status, result.inspected, result.unresolved) == ('observed', 1, 0)
    item, = result.observations
    assert item.product_key == 'rozetka:' + online_product_id(seller, code, variant)
    assert (item.price_kop, item.availability, item.gtin, item.scope_id, item.url) == (price, availability, gtin, '*', url)
    assert (item.condition, item.complete, item.package_count, item.stock_qty) == ('new', None, None, None)
    assert item.image.startswith('https://content') and item.observed_at == clock.now()
    assert transport.requests == [('GET', url)]


@pytest.mark.parametrize('before, after', [
    ('rel="canonical"', 'rel="other"'), ('"sku":"611213699"', '"sku":"123"'),
    ('Код:&nbsp;611213699', 'Код:&nbsp;644332730'), ('<h1>Шпроти', '<h1>Ікра'),
    ('/ua/seller/', '/ua/delivery/'), ('/seller/fantazyagurmana/', '/seller/'),
    ('</rz-marketplace-link>', '<a href="https://rozetka.com.ua/ua/seller/apettarum/"></a></rz-marketplace-link>'),
    ('"price":165', '"price":141'), ('"priceCurrency":"UAH"', '"priceCurrency":"EUR"'),
    ('"price":165', '"price":165.001'), ('"@type":"Offer"', '"@type":"AggregateOffer"'),
    ('product-price__big', 'product-price__small'), (' 165<span', ' 141<span'), ('₴', '€'),
    ('2027-06-28', '2025-01-19'), ('2027-06-28', '9999-12-31'), ('2027-06-28', 'не дата'),
    (OTHER, BANGA), ('"url":"' + BANGA + '","itemCondition"', '"url":"' + OTHER + '","itemCondition"'),
    ('"hasVariant":[', '"hasVariant":[{"@type":"Product","sku":"611213699"},'),
])
async def test_conflicting_or_missing_proof_never_becomes_a_sellers_price(clock, before, after):
    data = _fixture('rozetka/banga.html').replace(before.encode(), after.encode())
    source, replay = _reader(clock, {BANGA: data})
    result = await source.observe(OnlineTarget('product', BANGA))
    assert result.status in ('partial', 'format_changed') and not result.observations
    assert replay.requests == [('GET', BANGA)]


@pytest.mark.parametrize('before, after', [
    ('alt="Rozetka"', 'alt="Інший магазин"'), ('/sellers/logo_svg/', '/goods/images/'),
    ('content1.rozetka.com.ua/', 'content1.rozetka.com.ua.invalid/'),
])
async def test_official_store_is_not_a_fallback_for_a_missing_seller(clock, before, after):
    data = _fixture('rozetka/frosch.html').replace(before.encode(), after.encode())
    source, _ = _reader(clock, {FROSCH: data})
    assert not (await source.observe(OnlineTarget('product', FROSCH))).observations


async def test_unknown_stock_bad_photo_and_invalid_gtin_do_not_invent_sale_or_identity(clock):
    data = (_fixture('rozetka/frosch.html').replace('В наявності'.encode(), 'Немає в наявності'.encode())
            .replace(b'content2.rozetka.com.ua/', b'content2.rozetka.com.ua.invalid/')
            .replace(b'"gtin":"4001499974403"', b'"gtin":"4001499974404"')
            .replace(b'2027-01-04', b'2025-01-20'))
    source, _ = _reader(clock, {FROSCH: data})
    result = await source.observe(OnlineTarget('product', FROSCH))
    offer, = result.observations
    assert (result.status, offer.availability, offer.gtin, offer.image) == ('unknown_availability', 'unknown', None, None)
    assert offer.valid_until == datetime(2025, 1, 21, tzinfo=KYIV)


@pytest.mark.parametrize('before,after,detail', [
    ('rel="canonical"', 'rel="other"', False), ('"price":165', '"price":141', True),
    ('"priceCurrency":"UAH"', '"priceCurrency":"EUR"', False),
    ('<a href="' + BANGA, '<a href="' + OTHER, False), ('"url":"' + BANGA, '"url":"' + OTHER, False),
    ('"url":"' + SECTION, '"url":"' + FISH, False), ('"name":"Шпроти', '"name":"Ікра', True),
    ('"availability":"https://schema.org/InStock"', '"availability":"https://schema.org/OutOfStock"', True),
])
async def test_section_requires_exact_list_tile_and_same_price_title_and_stock(clock, before, after, detail):
    section = _fixture('rozetka/category.html').replace(before.encode(), after.encode())
    source, replay = _reader(clock, {SECTION: section, BANGA: _fixture('rozetka/banga.html')})
    result = await drive(clock, source.observe(OnlineTarget('product', BANGA, SECTION)))
    assert not result.observations and result.status in ('partial', 'not_seen', 'format_changed')
    assert replay.requests == [('GET', SECTION)] + ([('GET', BANGA)] if detail else [])


@pytest.mark.parametrize('change', [b'/c4628075/', b'producer=banga/'])
async def test_selected_section_cannot_replace_the_category_on_the_card(clock, change):
    detail = _fixture('rozetka/banga.html').replace(change, b'/c1461212/' if change.startswith(b'/') else b'producer=other/')
    source, replay = _reader(clock, {SECTION: _fixture('rozetka/category.html'), BANGA: detail})
    result = await drive(clock, source.observe(OnlineTarget('product', BANGA, SECTION)))
    assert result.status == 'partial' and not result.observations
    assert replay.requests == [('GET', SECTION), ('GET', BANGA)]


@pytest.mark.parametrize('value', [
    _target(BANGA + '?q=test'), _target(BANGA + '#x'), _target(BANGA.replace('https:', 'http:')),
    _target(BANGA.replace('.ua/', '.ua.invalid/')), _target(BANGA.replace('.ua/', '.ua:443/')),
    _target(BANGA.replace('ua/611', 'ua/../611')), _target(BANGA.replace('/p6', '/p06')),
    _target('611213699'), _target(BANGA, SECTION + 'producer=other/'), _target(BANGA, BANGA),
    dict(_target(SECTION), kind='category'), dict(_target(BANGA), kind='listing'),
])
def test_only_public_product_and_optional_exact_section_urls_are_storable(value):
    with pytest.raises(InvalidSettings, match='unsupported_online_target'):
        parse_targets([value])


def test_restricted_collection_needs_mapped_section_not_just_an_id():
    sections = (SECTION, FISH, FISH.replace('rybnye-konservy-i-moreprodukty', 'other'),
                ROOT + 'food_for_cats/c1461212/', ROOT + 'food_for_dogs/c1461202/', ROOT + 'bumaga-tualetnaya/c4624983/')
    targets = parse_targets([_target(BANGA, section) for section in sections])
    scope = CollectionScope(CATEGORIES, mode='all', included=[], excluded=['pets'])
    assert [t.scope_reason(scope) for t in targets] == [None, None, 'outside_scope', 'outside_scope', 'outside_scope', None]
    assert [t.section_groups() for t in targets] == [('canned_fish',), ('canned_fish',), (), ('cat_food',),
                                                     ('dog_food',), ('toilet_paper',)]
