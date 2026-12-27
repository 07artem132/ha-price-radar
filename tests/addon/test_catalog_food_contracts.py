import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.catalog.food_contracts import FoodEvidence, offer_evidence
from price_radar.app.catalog.food_matching import identity, price_per_kg, relationship
from price_radar.app.catalog.food_panel import FOOD_PATH
from price_radar.app.catalog.taxonomy import category_for
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.providers.base import Offer, ReviewAggregate
from price_radar.app.server import ACCOUNTS, DATABASE

from test_product_panel import PREFIX, ready


_ROLE = ('POST', 'http://supervisor/core/api/price_radar/catalog/access')
_OWNER = {**PREFIX, 'X-Remote-User-Id': 'a' * 32}
_GTIN = '4820153600164'


def milk(now):
    return Offer('atb', '200381', 'store', '168789', 'Молоко пастеризоване 0%', Decimal('49.90'),
                 'https://atbmarket.com/product/moloko-084-kg-ferma-25', 'in_stock', now,
                 brand='Ферма', category='Молоко', size_value=Decimal(840), size_unit='g',
                 sale_kind='packaged', explicit_package=True, explicit_pack_count=1, pack_count=1,
                 ean=_GTIN, review=ReviewAggregate(Decimal('4.7'), 23))


def proof(field, value, *, source='label', loc='photo/front', not_applicable=False):
    return FoodEvidence(field, value, str(value), source, loc, not_applicable)


def test_only_observed_store_categories_and_title_sources():
    silpo = Path(__file__).parents[1] / 'fixtures/providers/silpo/search.json'
    actual = json.loads(silpo.read_text(encoding='utf-8'))['items'][0]
    assert category_for('silpo', actual['sectionSlug']) == 'hard_cheese'
    assert category_for('atb', 'Молоко') == 'milk'  # Офіційний catalog-first.html data-category.
    assert category_for('atb', 'Сир кисломолочний') == 'cottage_cheese'
    assert category_for('silpo', 'syrov-ialena-syrokopchena-kovbasa-4738') == 'sausage'
    for chain, native in [('silpo', 'Молоко пастеризоване'), ('varus', None), ('metro', 'special-offers-metro')]:
        assert category_for(chain, native) is None
    offer = milk(datetime(2025, 1, 1, tzinfo=UTC))
    cheese = list(offer_evidence(replace(offer, title='Сир коров’ячий 45% у сухій речовині 0 днів'), 'cheese'))
    assert {(e.field, e.value, e.source) for e in cheese if not isinstance(e.value, list)} == {
        ('cheese_fat_dry_pct', Decimal(45), 'title'), ('cheese_aging_days', 0, 'title'),
    }
    sausage = list(offer_evidence(replace(offer, title='Ковбаса варено-копчена нарізана з курятини',
                                        weighted=True, sale_kind='weighted'), 'sausage'))
    assert {e.field: e.value for e in sausage} == {
        'sausage_kind': 'sausage', 'sausage_processing': 'cooked_smoked', 'sausage_meat': ['chicken'],
        'sausage_weighted': True, 'sausage_sliced': True,
    }


async def test_public_card_clarification_replay_and_revoke(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    database = api.app[DATABASE]
    now = clock.now()
    proofs = (proof('milk_fat_pct', Decimal(0)), proof('milk_fat_pct', Decimal('2.5'), loc='photo/back'),
              proof('milk_species', None, not_applicable=True))
    offer = replace(milk(now), food_evidence=proofs)
    preserved = replace(offer, product_id='second', price=Decimal('68.75'), review=None)
    await database.record_observation_page((offer, preserved), now)

    async def snapshot():
        async with database.acquire() as conn:
            card = await conn.fetchval('SELECT card_hash FROM offers WHERE product_key = $1', offer.product_key)
            revision = await conn.fetchval('SELECT revision FROM catalog_food_clock WHERE singleton')
            events = await conn.fetchval('SELECT count(*) FROM catalog_food_events')
        return card, revision, events

    card, _, _ = await snapshot()
    req = {'product_key': offer.product_key, 'card_hash': card}
    login = LoginManager(BrowserEngine(tmp_path, api.session), api.app[ACCOUNTS], clock, tmp_path)
    roles = {_ROLE: HttpResponse(403, b'', {})}
    panel = create_panel(login, api.app[ACCOUNTS], database, allowed_peer='127.0.0.1', clock=clock,
                         catalog_access=CatalogAccess(ReplayTransport(roles), 'test-supervisor-token'))
    async with TestClient(TestServer(panel)) as client:
        async def read(params=req, headers=PREFIX):
            async with client.get(FOOD_PATH, headers=headers, params=params) as response:
                assert response.status == 200, await response.text()
                return await response.json()

        base = await read()
        assert base['fields']['milk_fat_pct']['state'] == 'conflict'
        assert base['fields']['milk_processing']['state'] == 'unknown'  # Назва не є підтвердженням.
        assert base['fields']['milk_species']['state'] == 'not_applicable'
        assert base['fields']['milk_lactose']['state'] == 'unknown'
        assert 'evidence' not in base
        payload = {**req, 'registry_version': base['registry_version'], 'revision': base['revision'],
                   'field': 'milk_fat_pct', 'state': 'value', 'value': 0, 'raw': '0%', 'locator': 'label/front',
                   'reason': 'Конфлікт розв’язано за етикеткою'}
        assert (await api.post(FOOD_PATH, headers=_OWNER, json=payload)).status == 404
        assert (await client.post(FOOD_PATH, headers={**_OWNER, 'X-Remote-User-Admin': 'true'}, json=payload)).status == 403
        assert (await client.get(FOOD_PATH, headers=_OWNER, params={**req, 'details': '1'})).status == 403
        roles[_ROLE] = HttpResponse(204, b'', {})
        response = await client.post(FOOD_PATH, headers=_OWNER, json=payload)
        assert response.status == 201, await response.text()
        edit = await response.json()
        assert (await client.post(FOOD_PATH, headers=_OWNER, json=payload)).status == 409
        public = await read()
        fat = public['fields']['milk_fat_pct']
        assert (fat['state'], fat['value'], fat['unit'], fat['basis'], fat['source']) == ('known', 0, 'percent', 'product', 'editor')
        assert payload['reason'] not in str(public) and _OWNER['X-Remote-User-Id'] not in str(public)
        detailed = await read({**req, 'details': '1'}, headers=_OWNER)
        assert detailed['fields']['milk_processing']['state'] == 'inferred'
        audit = next(item for item in detailed['evidence'] if item['id'] == edit['clarification_id'])
        assert (audit['raw'], audit['locator'], audit['reason'], audit['editor']) == (
            '0%', 'label/front', payload['reason'], _OWNER['X-Remote-User-Id'],
        )
        saved = await snapshot()
        clock.advance(timedelta(seconds=1))
        await database.record_observation_page((replace(offer, seen_at=clock.now()),), clock.now())
        assert await snapshot() == saved
        assert await read() == public
        previous = await read({**req, 'revision': str(base['revision']), 'registry_version': str(base['registry_version'])})
        assert previous == base

        renamed = replace(offer, title='Молоко Ферма 0%', seen_at=clock.now(), food_evidence=())
        await database.record_observation_page((renamed,), clock.now())
        new_card, _, _ = await snapshot()
        assert new_card != card
        assert (await read({**req, 'card_hash': new_card}))['fields']['milk_fat_pct']['state'] == 'unknown'
        assert await read() == public

        path = f"{FOOD_PATH}/{edit['clarification_id']}/revoke"
        body = {'registry_version': base['registry_version'], 'revision': edit['revision'], 'reason': 'Перевірити повторно'}
        roles[_ROLE] = HttpResponse(403, b'', {})
        assert (await client.post(path, headers=_OWNER, json=body)).status == 403
        roles[_ROLE] = HttpResponse(204, b'', {})
        assert (await client.post(path, headers=_OWNER, json=body)).status == 200
        assert (await read())['fields']['milk_fat_pct']['state'] == 'conflict'
        assert (await read({**req, 'revision': str(edit['revision'])}))['fields']['milk_fat_pct']['value'] == 0
        async with database.acquire() as conn:
            prices = await conn.fetch('SELECT product_key,price FROM prices ORDER BY product_key')
            reviews = await conn.fetch('SELECT product_key,review_mean,review_count FROM products ORDER BY product_key')
            assert [tuple(row.values()) for row in prices] == [(offer.product_key, offer.price), (preserved.product_key, preserved.price)]
            assert [tuple(row.values()) for row in reviews] == [(offer.product_key, Decimal('4.7'), 23), (preserved.product_key, None, None)]


async def test_exact_group_keeps_each_observed_price_and_rating(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    database, now = api.app[DATABASE], clock.now()
    label = (proof('milk_species', 'cow'), proof('milk_processing', 'pasteurized'),
             proof('milk_fat_pct', Decimal('2.5')), proof('milk_lactose', 'contains'),
             proof('milk_gtin', _GTIN))
    first = replace(milk(now), title='Молоко Ферма 2,5%', size_value=Decimal(900), food_evidence=label)
    second = replace(first, product_id='second', price=Decimal('51.20'), review=None)
    other_size = replace(second, product_id='third', price=Decimal('60.25'), size_value=Decimal(950))
    await database.record_observation_page((first, second, other_size), now)
    async with database.acquire() as conn:
        a, b, c = await conn.fetch('''
            SELECT o.product_key, a.variant_key, a.family_key, a.resolved_attributes->'milk_fat_pct' AS fat,
                   o.price, p.review_mean, p.review_count
            FROM offers o
            JOIN catalog_food_projection a USING (product_key, card_hash)
            JOIN products p USING (product_key)
            ORDER BY o.product_key
            ''')
    assert a['variant_key'] == b['variant_key'] != c['variant_key']
    assert a['family_key'] == b['family_key'] == c['family_key']
    assert all(row['fat'] == 2.5 for row in (a, b, c))
    assert [(row['price'], row['review_mean'], row['review_count']) for row in (a, b, c)] == [
        (first.price, first.review.mean, first.review.count), (second.price, None, None), (other_size.price, None, None),
    ]


def test_exact_family_and_recipe_substitution_require_different_proofs():
    def known(values):
        return {key: {'state': 'known', 'value': value} for key, value in values.items()}

    def card(key, **attrs):
        return {'product_key': key, 'card_hash': 'some hash', 'brand': 'Ферма', 'size_value': Decimal(950),
                'size_unit': 'ml', 'sale_kind': 'packaged', 'weighted': False, 'explicit_package': True,
                'pack_count': 1, 'explicit_pack_count': 1, 'ean': _GTIN, **attrs}

    milk_values = {'milk_species': 'cow', 'milk_processing': 'pasteurized', 'milk_fat_pct': Decimal('2.5'),
                   'milk_lactose': 'free', 'milk_gtin': _GTIN}
    left = identity(card('atb:a'), 'milk', known(milk_values), essential=())
    assert relationship(left, identity(card('silpo:b'), 'milk', known(milk_values), essential=())).kind == 'exact'
    for fields in ({'size_value': Decimal(500)}, {'explicit_pack_count': 2, 'pack_count': 2},
                   {'ean': '4820153600165'}, {'explicit_package': False}):
        assert relationship(left, identity(card('b', **fields), 'milk', known(milk_values), essential=())).kind == 'family'
    for fields in ({'milk_processing': 'uht'}, {'milk_lactose': 'contains'}, {'milk_fat_pct': Decimal(0)}):
        assert relationship(left, identity(card('b'), 'milk', known({**milk_values, **fields}), essential=())).kind == 'unrelated'
    for fields in ({'size_unit': 'g'}, {'brand': 'Інший виробник'}):
        assert relationship(left, identity(card('b', **fields), 'milk', known(milk_values), essential=())).kind == 'unrelated'
    for state in ('inferred', 'unknown', 'conflict'):
        uncertain = known(milk_values) | {'milk_fat_pct': {'state': state}}
        assert relationship(left, identity(card('b'), 'milk', uncertain, essential=())).kind == 'unrelated'

    cheese_values = {'cheese_kind': 'hard', 'cheese_milk': ['cow'], 'cheese_aging_days': 0, 'cheese_gtin': _GTIN}
    hard = identity(card('c', size_unit='g'), 'hard_cheese', known(cheese_values | {'cheese_fat_dry_pct': Decimal(45)}), essential=())
    product_fat = identity(card('d', size_unit='g'), 'hard_cheese', known(cheese_values | {'cheese_fat_product_pct': Decimal(45)}), essential=())
    assert relationship(hard, product_fat).kind == 'unrelated'
    substitute = identity(card('e', size_unit='g'), 'processed_cheese', {}, essential=())
    rule = {('hard_cheese', 'processed_cheese')}
    assert relationship(hard, substitute).kind == 'unrelated'
    assert relationship(hard, substitute, recipe_substitutes=rule).kind == 'substitute'
    assert relationship(substitute, hard, recipe_substitutes=rule).kind == 'unrelated'

    sausage = {'sausage_kind': 'sausage', 'sausage_processing': 'cooked', 'sausage_meat': ['pork'],
               'sausage_sliced': False, 'sausage_weighted': False, 'sausage_gtin': _GTIN}
    packaged = identity(card('s', size_unit='g'), 'sausage', known(sausage), essential=())
    for field, value in [('sausage_weighted', True), ('sausage_sliced', True), ('sausage_meat', ['beef']),
                         ('sausage_processing', 'dry_cured')]:
        other = identity(card('t', size_unit='g'), 'sausage', known(sausage | {field: value}), essential=())
        assert relationship(packaged, other).kind == 'unrelated'
    assert price_per_kg(Decimal(50), Decimal(250), 'g', weighted=False) == Decimal(200)
    assert price_per_kg(Decimal(50), Decimal(250), 'g', weighted=True) is None
    assert price_per_kg(Decimal(50), None, None, weighted=True, unit_price=Decimal(300), unit_price_unit='kg') == Decimal(300)
    assert price_per_kg(Decimal(50), Decimal(950), 'ml', weighted=False) is None
