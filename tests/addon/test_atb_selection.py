import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import category_for
from price_radar.app.providers.atb_selection import select_atb_catalog

from test_atb_catalog import CHEESE, MEAT, MILK, PETS, STORE, SUSHI, fixture, replay, route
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
    ('selected', ('butter', 'eggs', 'brined_cheese', 'cream_cheese', 'fresh_meat'), (), ()),
    ('selected', ('pets', 'hard_cheese'), (), (PETS, CHEESE)),
    ('selected', ('hard_cheese',), ('cheese',), ()),
    ('selected', ('cottage_cheese',), (), (MILK,)),
    ('selected', ('sausage',), (), (MEAT,)),
    ('selected', ('frankfurters',), ('sausage',), (MEAT,)),
    ('selected', ('meat',), ('sausage', 'frankfurters'), ()),
    ('selected', ('pet_food',), ('pets',), ()),
    ('selected', ('pet_food',), ('dog_food',), ()),
    ('selected', ('cat_food', 'dog_food'), (), ()),
    ('selected', ('pets',), ('pet_food',), (PETS,)),
    ('selected', ('milk',), (), (MILK,)),
    ('selected', ('dairy',), ('yogurt',), (MILK, CHEESE)),
    ('selected', ('cheese',), (), (MILK, CHEESE)),
    ('selected', ('cheese',), ('cottage_cheese',), (CHEESE,)),
    ('selected', ('dairy', 'milk'), ('dairy',), ()),
    ('selected', ('pantry',), (), (SUSHI,)),
    ('selected', ('japanese_food',), ('pantry',), ()),
    ('selected', ('pantry', 'japanese_food'), ('japanese_food',), ()),
    ('selected', ('dairy', 'pantry'), (), (MILK, SUSHI, CHEESE)),
])
def test_atb_only_enables_proven_selected_d13_branches(mode, include, exclude, roots):
    plan = select_atb_catalog(policy(mode, include, exclude))
    assert plan.roots == frozenset(roots)
    assert plan.reason == ('selected_showcase' if roots else 'unsupported')


async def test_atb_mixed_showcase_keeps_counts_before_d13_and_does_not_guess_butter(clock):
    selected = policy('selected', ('yogurt', 'pantry'), ('japanese_food',))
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
