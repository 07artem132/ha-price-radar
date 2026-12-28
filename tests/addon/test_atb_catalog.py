import re
from dataclasses import replace
from decimal import Decimal

import pytest

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.atb import AtbProvider
from price_radar.app.providers.base import ProviderError, Store

from test_atb import FIXTURES, HOME, ROOT
from test_providers import replay_json, run_with_clock

STORE = Store('atb', '1262', 'АТБ', '', 50.4501, 30.5234, 'Київ')
MILK = 'molocni-produkti-ta-ajca'
SUSHI = '415-yapons-ka-kukhnya'
PETS = '436-tovari-dlya-tvarin'
CHEESE = 'siri'
MEAT = '360-kovbasa-i-m-yasni-delikatesi'


def fixture(name):
    return (FIXTURES / f'catalog-{name}.html').read_text(encoding='utf-8')


def menu(roots):
    links = ''.join(f'<li><a href="/catalog/{key}" class="category-menu__link-wrap"></a></li>'
                    for key in ('economy', 'novetly', '388-aktsiya-7-dniv', *roots))
    return f'<ul class="category-menu">{links}</ul>'


def route(root, number=1):
    suffix = f'?page={number}' if number > 1 else ''
    return 'GET', f'{ROOT}/catalog/{root}{suffix}'


def replay(clock, roots, pages):
    nav = menu(roots)
    home = HOME + b'<form class="header-search" data-search="1262"></form><input id="self-delivery" checked>'
    responses = {
        ('GET', ROOT + '/'): HttpResponse(200, home + nav.encode(), {}),
        ('POST', ROOT + '/site/setdelivery'): replay_json(200, {'res': 'ok'}),
    }
    for request, page in pages.items():
        responses[request] = (HttpResponse(200, (nav + page).encode(), {}) if isinstance(page, str) else page)
    transport = ReplayTransport(responses)
    return AtbProvider(HttpClient(transport, clock, MemoryPauseStore()), clock), transport


def middle(first, number, root=MILK):
    # Проміжні сторінки: унікальні SKU та продовження; краї зафіксовано з вітрини.
    result = re.sub(r'data-productid="(\d+)"', rf'data-productid="{number}\g<1>"', first)
    start = result.index('<nav ')
    end = result.index('</nav>', start)
    return result[:start] + (
        '<nav class="product-pagination__nav"><ul>'
        f'<li class="product-pagination__item active"><a href="/catalog/{root}?page={number}">{number}</a></li>'
        f'<li class="product-pagination__item next"><a href="/catalog/{root}?page={number + 1}"></a></li>'
        '</ul>'
    ) + result[end:]


async def test_atb_selected_roots_counts_restart_and_disabled_next(clock):
    first = fixture('first')
    roots = [SUSHI, PETS, MILK]
    provider, transport = replay(clock, roots, {route(SUSHI): fixture('single'), route(MILK): first,
        **{route(MILK, n): middle(first, n) for n in range(2, 9)}})

    async def fetch(cursor, source=provider):
        return await run_with_clock(source.catalog_page(STORE, cursor, 36, selected_roots=frozenset({MILK, SUSHI})), clock)

    single = await fetch(None)
    assert (single.chain, single.store_id, single.root, single.root_total, single.root_done) == (
        'atb', '1262', SUSHI, 3, True)
    assert single.total is None and single.next_cursor and single.row_count == 3
    assert single.offers[0].price == Decimal('70.90')
    page = await fetch(single.next_cursor)
    assert (page.root, page.root_total, page.root_done, page.row_count) == (MILK, 291, False, 36)
    assert (page.offers[0].product_key, page.offers[0].scope_id, page.offers[0].price,
            page.offers[0].old_price) == ('atb:188266', STORE.store_id, Decimal('64.90'), Decimal('76.90'))
    assert (page.offers[2].price, page.offers[2].card_price) == (Decimal('22.40'), Decimal('21.26'))
    assert all(offer.stock == 'unknown' for offer in page.offers)
    count = page.row_count
    for _ in range(2, 9):
        page = await fetch(page.next_cursor)
        count += page.row_count
    restarted, after = replay(clock, roots, {route(MILK, 9): fixture('last')})
    last = await fetch(page.next_cursor, restarted)
    assert last.next_cursor is None and last.root_done and count + last.row_count == last.root_total == 291
    assert last.offers[-1].product_key == 'atb:174425'
    assert last.offers[-1].price == Decimal('47.40')
    session = [('GET', ROOT + '/'), ('POST', ROOT + '/site/setdelivery')]
    assert transport.requests == [*session, ('GET', ROOT + '/'), route(SUSHI), *(route(MILK, n) for n in range(1, 9))]
    assert after.requests == [*session, route(MILK, 9)]


@pytest.mark.parametrize(('root', 'name', 'total', 'category', 'item', 'price'), [
    (CHEESE, 'cheese', 81, "Сири м'які", '172652', '481.95'),
    (MEAT, 'sausage', 86, 'Ковбаса', '171736', '498.95'),
])
async def test_atb_category_edges_keep_store_weight_and_price(clock, root, name, total, category, item, price):
    first = fixture(f'{name}-first')
    source, transport = replay(clock, [PETS, CHEESE, MEAT], {
        route(root): first, route(root, 2): middle(first, 2, root), route(root, 3): fixture(f'{name}-last'),
    })
    cursor = None
    received = 0
    for number in range(1, 4):
        page = await run_with_clock(source.catalog_page(STORE, cursor, 36, selected_roots=frozenset({root})), clock)
        assert (page.root, page.root_total, page.root_done) == (root, total, number == 3)
        received += page.row_count
        cursor = page.next_cursor
    assert received == total and cursor is None
    assert [key for key in transport.requests if '/catalog/' in key[1]] == [route(root, n) for n in (1, 2, 3)]
    offer, = (row for row in page.offers if row.product_id == item)
    assert offer.weighted and offer.stock == 'unknown'
    assert (offer.category, offer.scope_id, offer.price) == (category, '1262', Decimal(price))


@pytest.mark.parametrize(('field', 'other'), [
    ('data-store="1262"', 'data-store="1292"'), ('data-cat="591"', 'data-cat="436"'),
    ('action="/catalog/siri"', 'action="/catalog/maso"'),
    ('catalog-filter--desktop', 'catalog-filter--mobile'),
])
async def test_atb_requires_mobile_and_desktop_to_agree(clock, field, other):
    mobile, desktop = fixture('cheese-first').split('catalog-filter--desktop')
    html = mobile + ('catalog-filter--desktop' + desktop).replace(field, other, 1)
    source, _ = replay(clock, [CHEESE], {route(CHEESE): html})
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(source.catalog_page(STORE, None, 36, selected_roots=frozenset({CHEESE})), clock)


async def test_atb_unpriced_and_invalid_rows_still_count(clock):
    html = (fixture('single').replace('value="70.90"', 'value=""').replace('value="52.50"', 'value="0"')
            .replace('/product/imbir-', '/other/imbir-'))
    provider, _ = replay(clock, [SUSHI], {route(SUSHI): html})
    page = await run_with_clock(provider.catalog_page(STORE, None, 36, selected_roots=frozenset({SUSHI})), clock)
    assert not page.offers and page.row_count == page.root_total == 3 and page.root_done
    assert [(s.product_id, s.reason) for s in page.skipped] == [
        ('128128', 'no_price'), ('197026', 'invalid_price'), ('74181', 'invalid_row')]


@pytest.mark.parametrize(('before', 'after'), [
    ('data-search="1262"', 'data-search="1292"'), ('data-store="1262"', 'data-store="1292"'),
    ('id="self-delivery" checked', 'id="self-delivery"'), ('200381', '101332'),
    ('data-shopid="200381" data-productid="188266"', 'data-shopid="200382" data-productid="188266"'),
    ('data-productid="188266"', ''), ('data-productid="188266"', 'data-productid="200886"'),
    ('Показано 36 з 291', 'Показано 35 з 291'), ('Показано 36 з 291', 'невідомо'),
    ('slider-arrow next"', 'slider-arrow next disabled"'), ('?page=2"', '?page=1"'),
    ('product-pagination__item active', 'product-pagination__item'),
    ('action="/catalog/molocni-produkti-ta-ajca"', 'action="/catalog/maso"'),
    ('data-cat="585"', 'data-cat="415"'),
    ('</nav>', ''),
])
async def test_atb_stops_on_unproven_scope_count_or_route(clock, before, after):
    provider, _ = replay(clock, [MILK], {route(MILK): fixture('first').replace(before, after)})
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(provider.catalog_page(STORE, None, 36, selected_roots=frozenset({MILK})), clock)


@pytest.mark.parametrize('ambiguous', [
    '<li class="product-pagination__item next"></li>',
    '<li class="product-pagination__item active"></li>',
    '<div class="product-search-count-bottom"></div>',
    '<form class="catalog-filter" action="/catalog/415-yapons-ka-kukhnya" data-store="1262" data-cat="415"></form>',
])
async def test_atb_singleton_requires_unambiguous_terminal_evidence(clock, ambiguous):
    html = fixture('single')
    if ambiguous.startswith('<li'):
        html = html.replace('</nav>', f'<ul>{ambiguous}</ul></nav>')
    else:
        html += ambiguous
    provider, transport = replay(clock, [SUSHI], {route(SUSHI): html})
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(provider.catalog_page(STORE, None, 36, selected_roots=frozenset({SUSHI})), clock)
    assert transport.requests[-1] == route(SUSHI)


@pytest.mark.parametrize('change', ['scope', 'menu', 'shop', 'number', 'total', 'cursor', 'allowlist'])
async def test_atb_continuation_is_bound_to_the_previous_snapshot(clock, change):
    first = fixture('first')
    source, _ = replay(clock, [MILK], {route(MILK): first})
    page = await run_with_clock(source.catalog_page(STORE, None, 36, selected_roots=frozenset({MILK})), clock)
    second = middle(first, 2)
    if change == 'shop':
        second = second.replace('200381', '200382')
    if change == 'number':
        second = first
    if change == 'total':
        second = second.replace('36 з 291', '36 з 292')
    source, transport = replay(clock, [MILK, SUSHI] if change == 'menu' else [MILK], {route(MILK, 2): second})
    store = replace(STORE, store_id='1292') if change == 'scope' else STORE
    cursor = '../product/1' if change == 'cursor' else page.next_cursor
    selected = frozenset({MILK, SUSHI}) if change == 'allowlist' else frozenset({MILK})
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(source.catalog_page(store, cursor, 36, selected_roots=selected), clock)
    if change in ('scope', 'cursor', 'allowlist'):
        assert not transport.requests


async def test_atb_host_pause_stops_catalog_and_search(clock):
    provider, transport = replay(clock, [MILK], {route(MILK): HttpResponse(429, b'', {})})
    with pytest.raises(ProviderError, match='paused'):
        await run_with_clock(provider.catalog_page(STORE, None, 36, selected_roots=frozenset({MILK})), clock)
    with pytest.raises(ProviderError, match='paused'):
        await run_with_clock(provider.search(STORE, 'молоко', 10), clock)
    assert transport.requests[-1] == route(MILK)


@pytest.mark.parametrize('roots', [frozenset(), frozenset({'322-zamorozheni-produkti'}), frozenset({MILK, 'economy'})])
async def test_atb_rejects_empty_or_unproven_allowlist_without_requests(clock, roots):
    provider, transport = replay(clock, ['322-zamorozheni-produkti', MILK, SUSHI], {})
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(provider.catalog_page(STORE, None, 36, selected_roots=roots), clock)
    assert not transport.requests


async def test_atb_missing_selected_menu_entry_never_falls_back_to_other_root(clock):
    provider, transport = replay(clock, [PETS, SUSHI], {route(SUSHI): fixture('single')})
    with pytest.raises(ProviderError, match='format_changed'):
        await run_with_clock(provider.catalog_page(STORE, None, 36, selected_roots=frozenset({SUSHI, MILK})), clock)
    assert not any('/catalog/' in url for _, url in transport.requests)
