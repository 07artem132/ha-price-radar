import json
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
import pytest_asyncio

from price_radar.app.catalog.query import (
    CatalogField, CatalogQuery, CatalogReadContext, CatalogRevisions, catalog_query, parse_query,
)
from price_radar.app.catalog.taxonomy import CATEGORIES, category_descendants
from price_radar.app.product_priorities import save_priorities
from price_radar.app.server import DATABASE
from price_radar.app.settings import InvalidSettings
from test_product_panel import ready

_PROJECTION = """
    SELECT input.*, strpos(lower(input.search_text), lower($2::text::jsonb->>'text')) > 0 AS matches_text
    FROM jsonb_to_recordset($8::text::jsonb) AS input(
        chain text, store_id text, product_key text, variant_key text, family_key text, source text,
        search_text text, stock text, observed_at timestamptz, published_at timestamptz,
        not_found_since timestamptz, promo_ends_at timestamptz,
        price numeric, unit_price numeric, unit_price_unit text, verdict text,
        public_evidence boolean, collection_visible boolean, category_keys text[],
        resolved_attributes jsonb, card jsonb, review jsonb,
        publication_until timestamptz, review_at timestamptz, stock_observed_at timestamptz,
        evaluation jsonb, old_price numeric, scope_id text, stock_qty numeric,
        conditional_offer text, public_quantity jsonb, promo_from date, promo_until date,
        field_states jsonb, group_key text, family_title text
    )
"""
_REVISIONS = CatalogRevisions(1, 1, 1, 1, 1, 1, 1, 1)
_OWNER = 'a' * 32
_OTHER = 'b' * 32


@pytest_asyncio.fixture
async def catalog_db(open_client, postgres_dsn, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    return api.app[DATABASE]


def sku(clock, key, *, ago=0, source='catalog', chain='silpo', price=60, **fields):
    stamp = (clock.now() - timedelta(hours=ago)).isoformat()
    variant = f'sku:{ord(key[0]):064x}'
    return {
        'chain': chain, 'store_id': 'centre', 'product_key': chain + ':' + key,
        'variant_key': variant, 'family_key': variant, 'source': source,
        'search_text': key, 'stock': 'in_stock', 'observed_at': stamp,
        'published_at': stamp if source == 'catalog' else None,
        'publication_until': (datetime.fromisoformat(stamp) + timedelta(hours=36)).isoformat()
        if source == 'catalog' else None,
        'field_states': {},
        'price': price, 'unit_price': price, 'unit_price_unit': 'kg', 'verdict': 'good',
        'public_evidence': True, 'collection_visible': True, 'category_keys': [],
        'resolved_attributes': {}, 'card': {'title': key}, **fields,
    }


async def read(catalog_db, clock, rows, query=CatalogQuery(), **kwargs):
    async with catalog_db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
        snapshot = CatalogReadContext(
            conn, _PROJECTION, kwargs.pop('revisions', _REVISIONS),
            (('silpo', 'centre'), ('atb', 'centre')), CATEGORIES,
            source_args=(json.dumps(rows),), **kwargs,
        )
        return await catalog_query(query, snapshot, clock)


def offers(page):
    return [offer for item in page['items'] for offer in item['offers']]


def titles(page):
    return [offer['card']['title'] for offer in offers(page)]


async def test_merge_independent_publication_and_price_limits(catalog_db, clock):
    rows = [
        sku(clock, 'a', ago=20, price=90, card={'title': 'a', 'pack': 900}),
        sku(clock, 'a', ago=22, source='offers', price=100, card={'title': 'a', 'pack': 850}),
        sku(clock, 'b', ago=3, price=45),
        sku(clock, 'b', ago=1, source='offers', price=8, public_evidence=False),
        sku(clock, 'c', ago=1, source='offers', stock='out_of_stock'),
        sku(clock, 'c', ago=3),
        sku(clock, 'd', ago=1, source='offers', price=None),
        sku(clock, 'd', ago=3),
        sku(clock, 'e', ago=10, price=80),
        sku(clock, 'e', ago=12, source='offers', not_found_since=(clock.now() - timedelta(hours=1)).isoformat()),
        sku(clock, 'f', ago=1, promo_ends_at=(clock.now() + timedelta(hours=1)).isoformat()),
        sku(clock, 'f', ago=2, source='offers'),
    ]
    page = await read(catalog_db, clock, rows)
    found = {offer['card']['title']: offer for offer in offers(page)}
    assert page['total'] == page['offer_total'] == len(found) == 6
    assert (found['a']['price'], found['a']['source'], found['a']['card']['pack']) == (90, 'catalog', 900)
    assert (found['b']['price'], found['b']['source']) == (45, 'catalog')
    assert [(found[key]['price'], found[key]['status']) for key in 'cde'] == [
        (None, 'out_of_stock'), (None, 'missing_price'), (None, 'not_found'),
    ]
    assert titles(await read(catalog_db, clock, rows, CatalogQuery(stock='out_of_stock'))) == ['c']
    clock.advance(timedelta(hours=1))
    found = {offer['card']['title']: offer for offer in offers(await read(catalog_db, clock, rows))}
    assert (found['f']['price'], found['f']['status']) == (None, 'promotion_ended')
    clock.advance(timedelta(hours=3))
    found = {offer['card']['title']: offer for offer in offers(await read(catalog_db, clock, rows))}
    assert (found['a']['price'], found['a']['reference_price'], found['a']['status']) == (None, 90, 'stale_price')
    clock.advance(timedelta(hours=12))
    found = {offer['card']['title']: offer for offer in offers(await read(catalog_db, clock, rows))}
    assert (found['a']['source'], found['a']['reference_price'], found['a']['status']) == ('offers', 100, 'stale_price')


@pytest.mark.parametrize('edge', ('price', 'publication', 'promotion'))
async def test_clock_expires_cursor_for_variant_after_first_page(catalog_db, clock, edge):
    later = sku(clock, 'b', ago=23 if edge == 'price' else 35 if edge == 'publication' else 1)
    if edge == 'promotion':
        later['promo_ends_at'] = (clock.now() + timedelta(hours=1)).isoformat()
    rows = [sku(clock, 'a'), later, sku(clock, 'c')]
    request = CatalogQuery(page_size=1)
    first = await read(catalog_db, clock, rows, request)
    assert titles(first) == ['a'] and first['total'] == 3
    assert datetime.fromisoformat(first['valid_until']) == clock.now() + timedelta(hours=1)
    second = await read(catalog_db, clock, rows, replace(request, cursor=first['next_cursor']))
    third = await read(catalog_db, clock, rows, replace(request, cursor=second['next_cursor']))
    assert titles(second) + titles(third) == ['c', 'b'] and third['next_cursor'] is None
    clock.advance(timedelta(hours=1))
    with pytest.raises(InvalidSettings, match='^selection_changed$') as error:
        await read(catalog_db, clock, rows, replace(request, cursor=first['next_cursor']))
    assert error.value.status == 409
    restarted = await read(catalog_db, clock, rows, request)
    assert titles(restarted) == ['a'] and restarted['total'] == (2 if edge == 'publication' else 3)


async def test_cursor_is_bound_to_all_revisions_filters_and_principal(catalog_db, clock):
    rows = [sku(clock, 'a'), sku(clock, 'b')]
    request = CatalogQuery(page_size=1)
    first = await read(catalog_db, clock, rows, request, owner=_OWNER)
    after = replace(request, cursor=first['next_cursor'])
    for field in ('generation', 'offers', 'availability', 'watch', 'registry', 'public_reviews',
                  'archive', 'policy', 'profile', 'personal'):
        with pytest.raises(InvalidSettings, match='^selection_changed$'):
            await read(catalog_db, clock, rows, after, owner=_OWNER, revisions=replace(_REVISIONS, **{field: 3}))
    for changed, owner in ((replace(after, text='a'), _OWNER), (replace(after, show_hidden=True), _OWNER),
                           (after, _OTHER), (after, None)):
        with pytest.raises(InvalidSettings, match='^selection_changed$'):
            await read(catalog_db, clock, rows, changed, owner=owner)


async def test_registry_operators_zero_false_and_rollback(catalog_db, clock):
    fields = (
        CatalogField('cheese', 'ripening_days', 'Визрівання, дні', 'integer', ('eq', 'gte'),
                     minimum=Decimal(0), maximum=Decimal(900), unit='days'),
        CatalogField('cheese', 'aged', 'Визрілий', 'boolean', ('eq',)),
    )
    values = ({'ripening_days': 0, 'aged': False}, {'ripening_days': 10, 'aged': True},
              {'ripening_days': None}, {}, {'ripening_days': 0, 'aged': False})
    rows = [sku(clock, key, category_keys=['hard_cheese'], resolved_attributes=value)
            for key, value in zip('abcde', values, strict=True)]
    base = {'category': 'cheese', 'page_size': 1}
    simple = parse_query(base)
    assert (await read(catalog_db, clock, rows, simple))['total'] == 5
    request = parse_query({**base, 'filters': [{'key': 'ripening_days', 'op': 'eq', 'value': 0},
                                               {'key': 'aged', 'op': 'eq', 'value': False}]})
    first = await read(catalog_db, clock, rows, request, fields=fields)
    assert titles(first) == ['a'] and first['total'] == 2
    assert {f['title'] for f in first['filter_descriptions']} == {'Визрівання, дні', 'Визрілий'}
    after = replace(request, cursor=first['next_cursor'])
    assert titles(await read(catalog_db, clock, rows, after, fields=fields)) == ['e']
    with pytest.raises(InvalidSettings, match='^selection_changed$'):
        await read(catalog_db, clock, rows, after, revisions=replace(_REVISIONS, registry=2))
    with pytest.raises(InvalidSettings, match='^unknown_catalog_filter$'):
        await read(catalog_db, clock, rows, request)
    for key, operator, value, code in [
        ('ripening_days', 'lte', 22, 'invalid_catalog_operator'),
        ('ripening_days', 'eq', True, 'invalid_catalog_filter_value'),
        ('ripening_days', 'eq', 901, 'invalid_catalog_filter_value'),
        ('aged', 'eq', 0, 'invalid_catalog_filter_value'),
    ]:
        bad = parse_query({**base, 'filters': [{'key': key, 'op': operator, 'value': value}]})
        with pytest.raises(InvalidSettings, match=f'^{code}$'):
            await read(catalog_db, clock, rows, bad, fields=fields)


async def test_profile_descendants_hide_across_modes_and_sources_before_limit(catalog_db, clock):
    rows = [
        sku(clock, 'a', source='offers', category_keys=['cat_food'], search_text='корм акції'),
        sku(clock, 'b', chain='atb', category_keys=['dog_food'], search_text='корм',
            card={'title': 'b', 'native_roots': ['Акції', 'Зоотовари']}),
        sku(clock, 'c', category_keys=['pet_supplies'], search_text='аксесуари'),
        sku(clock, 'd', search_text='корм невідома категорія'),
        sku(clock, 'e', source='archive', category_keys=['dog_food'], search_text='корм архів'),
        sku(clock, 'f', category_keys=['cat_food'], collection_visible=False),
    ]
    for mode in ('catalog', 'search', 'deals', 'recommendations'):
        query = CatalogQuery(mode=mode, include_archive=True, page_size=1)
        page = await read(catalog_db, clock, rows, query, owner=_OWNER, hidden=('pet_food',))
        assert (page['total'], titles(page)) == (2, ['c'])
        after = replace(query, cursor=page['next_cursor'])
        assert titles(await read(catalog_db, clock, rows, after, owner=_OWNER, hidden=('pet_food',))) == ['d']
        shown = await read(catalog_db, clock, rows, replace(query, show_hidden=True, page_size=12),
                           owner=_OWNER, hidden=('pet_food',))
        assert set(titles(shown)) == set('abcde' if mode in ('catalog', 'search') else 'abcd')
    query = CatalogQuery(include_archive=True)
    assert titles(await read(catalog_db, clock, rows, query, owner=_OWNER, hidden=('dog_food',))) == ['a', 'c', 'd']
    assert titles(await read(catalog_db, clock, rows, query, owner=_OTHER)) == list('abcde')
    assert titles(await read(catalog_db, clock, rows, query, hidden=('pet_food',))) == list('abcde')


async def test_confirmed_category_hides_exact_variant_but_not_namesake_in_other_chain(catalog_db, clock):
    first = sku(clock, 'a', chain='atb', category_keys=['cat_food'], search_text='корм')
    duplicate = sku(clock, 'a', source='offers', search_text='корм')
    unrelated = sku(clock, 'b', source='offers', search_text='корм')
    rows = [first, duplicate, unrelated]
    public = await read(catalog_db, clock, rows)
    assert (public['total'], public['offer_total']) == (2, 3)
    result = await read(catalog_db, clock, rows, CatalogQuery(chain='silpo'), owner=_OWNER, hidden=('pet_food',))
    assert (result['total'], result['offer_total'], titles(result)) == (1, 1, ['b'])


async def test_same_ranking_examples_as_product_panel_and_private_ratings(catalog_db, clock):
    rows = []
    for i, (brand, price, mean, count) in enumerate((
        ('Долина', 60, 5, 1), ('Левада', 70, 4.7, 300), ('Ферма', 50, None, None),
    )):
        row = sku(clock, brand, ago=i / 3600, price=price, family_key='milk', unit_price=price / 0.9)
        if mean is not None:
            row['review'] = {'mean': mean, 'count': count, 'source': 'metro', 'observed_at': row['observed_at']}
        rows.append(row)
    for row, composition, experience in zip(rows, (1, 5), (5, 1)):
        assert await save_priorities(catalog_db, _OWNER, {'key': row['variant_key'], 'entry': {
            'ingredients': 'молоко', 'composition': composition, 'experience': experience,
        }})
    request = CatalogQuery(order='priorities')
    public = await read(catalog_db, clock, rows, request, hidden=('milk',), weights={'composition': 100})
    assert titles(public) == ['Долина', 'Левада', 'Ферма']
    assert all(item['personal'] is None and item['ranking']['score'] is None for item in public['items'])
    for weights, expected in (
        ({'price': 25, 'public': 25}, ['Ферма', 'Долина', 'Левада']),
        ({'public': 25}, ['Левада', 'Долина', 'Ферма']),
        ({'experience': 25}, ['Долина', 'Левада', 'Ферма']),
        ({'composition': 25}, ['Левада', 'Долина', 'Ферма']),
    ):
        # One variant per page: ranking and explanation still see the entire family.
        query = replace(request, page_size=1)
        actual = []
        while True:
            page = await read(catalog_db, clock, rows, query, owner=_OWNER, weights=weights)
            actual.extend(titles(page))
            assert page['items'][0]['ranking']['total'] == 3
            if not page['next_cursor']:
                break
            query = replace(query, cursor=page['next_cursor'])
        assert actual == expected
    assert (await read(catalog_db, clock, rows, request, owner=_OWNER,
                       weights={'public': 25}))['items'][0]['ranking']['signals']['public']['value']['count'] == 300
    assert titles(await read(catalog_db, clock, rows, request, owner=_OTHER,
                             weights={'composition': 25})) == ['Долина', 'Левада', 'Ферма']
    incompatible = [*rows[:2], {**rows[2], 'unit_price_unit': 'l'}]
    assert titles(await read(catalog_db, clock, incompatible, request, owner=_OWNER,
                             weights={'price': 25})) == ['Долина', 'Левада', 'Ферма']


def test_expanding_current_tree_preserves_separately_hidden_descendant():
    assert category_descendants(CATEGORIES, ('pet_food', 'dog_food')) == {'pet_food', 'cat_food', 'dog_food'}
    assert category_descendants(CATEGORIES, ('dog_food', 'unknown_retired_node')) == {'dog_food'}


@pytest.mark.parametrize('body, code', [
    ({'owner': _OWNER}, 'unknown_catalog_parameter'),
    ({'weights': {'price': 100}}, 'unknown_catalog_parameter'),
    ({'version': True}, 'unsupported_catalog_version'),
    ({'page_size': 0}, 'invalid_catalog_query'),
    ({'cursor': 'x' * 16385}, 'invalid_cursor'),
    ({'filters': [{'key': 'fat', 'op': 'sql', 'value': '1'}]}, 'invalid_catalog_filter'),
])
def test_query_validation_accepts_no_identity_or_unknown_operations(body, code):
    with pytest.raises(InvalidSettings, match=f'^{code}$'):
        parse_query(body)
