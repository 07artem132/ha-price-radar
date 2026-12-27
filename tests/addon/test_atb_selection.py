from decimal import Decimal

import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import Category, category_for
from price_radar.app.providers.atb_selection import select_atb_catalog

from test_atb_catalog import CHEESE, MEAT, MILK, PETS, STORE, SUSHI, fixture, middle, replay, route
from test_providers import run_with_clock


def policy(mode, include, exclude):
    return {'global': {
        'catalog_collection_mode': {'value': mode},
        'catalog_included_categories': {'value': include},
        'catalog_excluded_categories': {'value': exclude},
    }}


@pytest.mark.parametrize(('mode', 'include', 'exclude', 'roots'), [
    ('all', ('milk', 'pantry'), (), ()),
    ('all', (), ('pets',), ()),
    ('selected', (), (), ()),
    ('selected', ('butter', 'eggs', 'brined_cheese', 'cream_cheese', 'coffee', 'citrus', 'rice', 'buckwheat'), (), ()),
    ('selected', ('pets', 'hard_cheese'), (), (PETS, CHEESE)),
    ('selected', ('hard_cheese',), ('cheese',), ()),
    ('selected', ('cottage_cheese',), (), (MILK,)),
    ('selected', ('sausage',), (), (MEAT,)),
    ('selected', ('frankfurters',), ('sausage',), (MEAT,)),
    ('selected', ('meat',), ('sausage', 'frankfurters'), ('maso',)),
    ('selected', ('meat',), ('fresh_meat', 'sausage', 'frankfurters'), ()),
    ('selected', ('meat',), (), (MEAT, 'maso')),
    ('selected', ('bread', 'fish', 'tea'), ('bakery', 'fish', 'hot_drinks'), ()),
    ('selected', ('pet_food',), ('pets',), ()),
    ('selected', ('pet_food',), ('dog_food',), ()),
    ('selected', ('cat_food', 'dog_food'), (), ()),
    ('selected', ('pets',), ('pet_food',), (PETS,)),
    ('selected', ('milk',), (), (MILK,)),
    ('selected', ('dairy',), ('yogurt',), (MILK, CHEESE)),
    ('selected', ('cheese',), (), (MILK, CHEESE)),
    ('selected', ('cheese',), ('cottage_cheese',), (CHEESE,)),
    ('selected', ('dairy', 'milk'), ('dairy',), ()),
    ('selected', ('pantry',), (), (SUSHI, '285-bakaliya')),
    ('selected', ('japanese_food',), ('pantry',), ()),
    ('selected', ('pantry', 'japanese_food'), ('japanese_food',), ('285-bakaliya',)),
    ('selected', ('dairy', 'pantry'), (), (MILK, SUSHI, CHEESE, '285-bakaliya')),
])
def test_atb_only_enables_proven_selected_d13_branches(mode, include, exclude, roots):
    plan = select_atb_catalog(policy(mode, include, exclude))
    assert plan.roots == frozenset(roots)
    assert plan.reason == ('selected_showcase' if roots else 'unsupported')


@pytest.mark.parametrize(('root', 'name', 'category', 'total', 'pages', 'sku', 'price', 'allowed'), [
    ('287-ovochi-ta-frukti', 'produce', 'vegetables', 117, 4, '22401', '199.95', {'Овочі'}),
    ('285-bakaliya', 'grocery', 'flour', 535, 15, '68980', '62.90', {'Борошно'}),
    ('maso', 'chilled', 'fresh_meat', 27, 1, '182932', '89.90', {"М'ясо охолоджене"}),
    ('353-riba-i-moreprodukti', 'fish', 'fish', 95, 3, '202189', '259.90',
     {'Риба', 'Рибна нарізка', 'Ікра та рибна паста', 'Морепродукти'}),
    ('325-khlibobulochni-virobi', 'bakery', 'bread', 144, 4, '91897', '26.70', {'Хліб', 'Батон', 'Лаваш'}),
    ('kava-caj', 'tea', 'tea', 195, 6, '173726', '48.80', {'Чай'}),
])
async def test_atb_grocery_scope_and_terminal_page(clock, root, name, category, total, pages, sku, price, allowed):
    selected = policy('selected', (category,), ('pets',))
    scope = CollectionScope.from_policy(selected)
    plan = select_atb_catalog(selected, scope=scope)
    assert plan.roots == {root}
    first = fixture(f'{name}-first')
    responses = {route(root): first}
    for number in range(2, pages):
        responses[route(root, number)] = middle(first, number, root)
    if pages > 1:
        responses[route(root, pages)] = fixture(f'{name}-last')
    source, transport = replay(clock, [PETS, root, SUSHI], responses)
    cursor, received, accepted = None, 0, {}
    for _ in range(pages):
        page = await run_with_clock(source.catalog_page(STORE, cursor, 36, selected_roots=plan.roots), clock)
        assert page.root_total == total and page.total is None and not page.skipped
        result = scope.select(page.offers, lambda card: (scope.provider_category(page.chain, card.category),))
        received += result.received
        accepted.update((card.product_id, card) for card in result.items)
        cursor = page.next_cursor
    assert cursor is None and page.root_done and received == total
    assert [call for call in transport.requests if '/catalog/' in call[1]] == list(responses)
    assert {card.category for card in accepted.values()} == allowed
    assert (accepted[sku].price, accepted[sku].scope_id) == (Decimal(price), STORE.store_id)


def test_atb_custom_category_cannot_reuse_the_source_grant():
    selected = policy('selected', ('tea',), ())
    # Локальний адміністратор використав той самий ключ під іншим батьком.
    tree = [Category('pantry', 'Бакалія'), Category('tea', 'Власна група', 'pantry')]
    scope = CollectionScope.from_policy(selected, tree)
    assert scope.decide(('tea',)) == 'accepted'
    assert not select_atb_catalog(selected, scope=scope).roots


async def test_atb_mixed_showcase_keeps_counts_before_d13_and_does_not_guess_butter(clock):
    selected = policy('selected', ('yogurt', 'japanese_food'), ('japanese_food',))
    scope = CollectionScope.from_policy(selected)
    plan = select_atb_catalog(selected, scope=scope)
    source, transport = replay(clock, [PETS, SUSHI, MILK], {route(MILK): fixture('first')})
    page = await run_with_clock(source.catalog_page(STORE, None, 36, selected_roots=plan.roots), clock)
    parsed = scope.select((*page.offers, *page.skipped), lambda card: (category_for(page.chain, card.category),))
    assert [key for key in transport.requests if '/catalog/' in key[1]] == [route(MILK)]
    assert page.total is None and page.root_total == 291 and not page.root_done and page.next_cursor
    assert parsed.received == page.row_count == 36
    assert parsed.unclassified == 4 and parsed.unselected > 0
    assert '200886' in {card.product_id for card in parsed.items}
    assert {card.category for card in parsed.items} == {'Йогурти'}
