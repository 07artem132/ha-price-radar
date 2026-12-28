import json
from pathlib import Path

import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES
from price_radar.app.http import HttpClient, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import Store
from price_radar.app.providers.zakaz import ZakazProvider
from test_providers import ROOT, replay_json, run_with_clock

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'taxonomy'
GROCERY = json.loads((FIXTURES / 'zakaz-additional-grocery.json').read_text(encoding='utf-8'))
SPECIALTY = json.loads((FIXTURES / 'zakaz-additional-specialty.json').read_text(encoding='utf-8'))


def selection(*included, excluded=()):
    return CollectionScope(CATEGORIES, mode='selected', included=included, excluded=excluded)


def exclusion(*excluded):
    return CollectionScope(CATEGORIES, mode='all', included=(), excluded=excluded)


def native_ids(nodes):
    for node in nodes:
        yield node['title'].strip(), node['id']
        yield from native_ids(node['children'])


def decide(policy, chain, *native):
    return policy.decide(policy.provider_category(chain, category) for category in native)


@pytest.mark.parametrize('chain', tuple(GROCERY))
def test_grocery_uses_milk_and_cheese_leaves_without_narrowing_mixed_roots(chain):
    ids = dict(native_ids(GROCERY[chain]['categories']))
    milk = selection('milk')
    assert decide(milk, chain, ids['Pasteurized milk']) == 'accepted'
    assert decide(milk, chain, ids['Vegetable milk']) == 'unselected'
    assert decide(milk, chain, ids['Milk']) == 'unclassified'
    assert decide(milk, chain, ids['Eggs and dairy products']) == 'unclassified'
    assert decide(selection('plant_milk'), chain, ids['Vegetable milk']) == 'accepted'

    semi_hard = ids['Hard and semi-hard cheese']
    assert decide(selection('cheese'), chain, semi_hard) == 'accepted'
    assert decide(selection('hard_cheese'), chain, semi_hard) == 'unclassified'
    assert decide(selection('sausage'), chain, ids['Smoked sausage']) == 'accepted'
    assert decide(selection('milk'), chain, ids['Smoked sausage']) == 'unselected'


@pytest.mark.parametrize('chain', ('auchan', 'megamarket', 'ekomarket', 'ultramarket'))
def test_cream_cheese_exclusion_wins_and_butter_margarine_mix_does_not_prove_butter(chain):
    ids = dict(native_ids(GROCERY[chain]['categories']))
    scope = selection('milk', 'cheese', excluded=('cream_cheese',))
    assert decide(scope, chain, ids['Pickled cheese']) == 'accepted'
    assert decide(scope, chain, ids['Hard and semi-hard cheese']) == 'unclassified'
    assert decide(scope, chain, ids['Pasteurized milk'], ids['Cream-cheese']) == 'excluded'
    assert decide(selection('butter'), chain, ids['Butter and margarine']) == 'unclassified'
    assert decide(selection('rice'), chain, ids['Rice']) == 'accepted'


def test_mixed_meat_and_fish_roots_do_not_turn_into_narrow_product_categories():
    auchan = dict(native_ids(GROCERY['auchan']['categories']))
    assert decide(selection('meat'), 'auchan', auchan['Sausages']) == 'accepted'
    assert decide(selection('sausage'), 'auchan', auchan['Sausages']) == 'unclassified'
    assert decide(selection('fish'), 'auchan', auchan['Fish and seafood']) == 'unclassified'
    assert decide(selection('fish'), 'auchan', auchan['Canned fish']) == 'accepted'
    cans = selection('canned_fish')
    assert cans.selected_codes('auchan') == {auchan['Canned fish']}
    assert decide(cans, 'auchan', auchan['Fish and seafood']) == 'unclassified'
    assert decide(exclusion('canned_fish'), 'auchan', auchan['Canned fish']) == 'excluded'
    assert not selection('canned_fish', excluded=('fish',)).selected_codes('auchan')

    mega = dict(native_ids(GROCERY['megamarket']['categories']))
    assert decide(selection('meat'), 'megamarket', mega['Vegan sausage']) == 'unclassified'
    assert decide(exclusion('pet_food'), 'megamarket', mega['Discount Love'], mega['Dry cat food']) == 'excluded'
    assert decide(exclusion('pet_food'), 'megamarket', mega['Toilet litter for pets']) == 'accepted'


def test_native_ids_are_local_even_when_another_chain_uses_the_same_category_names():
    auf = dict(native_ids(GROCERY['auchan']['categories']))
    eko = dict(native_ids(GROCERY['ekomarket']['categories']))
    milk = selection('milk')
    assert decide(milk, 'ekomarket', eko['Pasteurized milk']) == 'accepted'
    assert decide(milk, 'ekomarket', auf['Pasteurized milk']) == 'unclassified'
    egg = dict(native_ids(GROCERY['zaraz']['categories']))['Quail eggs']
    assert decide(selection('eggs'), 'zaraz', egg) == 'accepted'
    assert decide(selection('eggs'), 'megamarket', egg) == 'unclassified'


def test_masterzoo_keeps_species_roots_broad_but_classifies_feed_and_accessory_leaves():
    sample = SPECIALTY['masterzoo']
    ids = dict(native_ids(sample['categories']))
    for root in sample['categories']:
        assert decide(selection('pets'), 'masterzoo', root['id']) == 'accepted'
    assert exclusion('pets').excluded_roots('masterzoo') == {root['id'] for root in sample['categories']}
    assert not exclusion('pet_food').excluded_roots('masterzoo')

    no_feed = exclusion('pet_food')
    for title in ('Dry cat food', 'Wet dog food', 'Bird food', 'Food for rodents', 'Fish food', 'Dry food for reptiles'):
        assert decide(no_feed, 'masterzoo', ids[title]) == 'excluded'
    reptile_mix = ids['Food and supplements for reptiles']
    assert decide(selection('pets'), 'masterzoo', reptile_mix) == 'accepted'
    assert decide(no_feed, 'masterzoo', reptile_mix) == 'unclassified'
    assert decide(no_feed, 'masterzoo', ids['Litter for cats']) == 'accepted'
    assert decide(selection('pet_supplies'), 'masterzoo', ids['Flexi leashes for dogs']) == 'accepted'
    assert decide(selection('cat_food'), 'masterzoo', ids['Milk replacer for cats']) == 'accepted'
    assert decide(selection('milk'), 'masterzoo', ids['Milk replacer for cats']) == 'unselected'
    for row in sample['product_categories']:
        assert decide(selection('cat_food'), 'masterzoo', row['category_id']) == 'unclassified'


def test_specialty_stores_distinguish_food_from_mixed_or_similarly_named_categories():
    alco = dict(native_ids(SPECIALTY['alcohub']['categories']))
    okw = dict(native_ids(SPECIALTY['okwine']['categories']))
    biotus = dict(native_ids(SPECIALTY['biotus']['categories']))
    assert decide(selection('cheese'), 'alcohub', alco['Cheese']) == 'accepted'
    assert decide(selection('cheese'), 'alcohub', alco['Meat products and cheeses']) == 'unclassified'
    assert decide(selection('meat'), 'alcohub', alco['Jamon and prosciutto']) == 'accepted'
    assert decide(selection('tea'), 'okwine', okw['Loose tea']) == 'accepted'
    assert decide(selection('coffee'), 'okwine', okw['Tea, coffee']) == 'unclassified'
    assert decide(selection('sausage'), 'okwine', okw['Sausages']) == 'accepted'
    assert decide(selection('milk'), 'biotus', biotus['Milk thistle (silymarin)']) == 'unclassified'
    assert decide(exclusion('pets'), 'biotus', biotus['Pet supplement']) == 'excluded'
    assert decide(exclusion('pet_food'), 'biotus', biotus['Pet supplement']) == 'unclassified'


@pytest.mark.parametrize('excluded', ('pets', 'pet_food'))
async def test_auchan_skips_pure_pet_root_only_when_whole_group_is_excluded(excluded, clock):
    sample = GROCERY['auchan']
    ids = dict(native_ids(sample['categories']))
    dairy, pets = ids['Eggs and dairy products'], ids['Pets']
    nodes = [node for node in sample['categories'] if node['id'] in (dairy, pets)]
    store = Store('auchan', sample['store_id'], 'Ашан', '', 50.45, 30.52, 'Київ')
    tree_url = f'{ROOT}{store.store_id}/categories/'

    def products(root):
        return 'GET', f'{tree_url}{root}/products/?page=1&per_page=1'

    # Тіло порожнє навмисно: це перевірка маршруту, категорії дерева взято з публічного витягу.
    empty = replay_json(200, {'count': 0, 'categories': [], 'results': []})
    transport = ReplayTransport({('GET', tree_url): replay_json(200, nodes), products(dairy): empty,
                                 products(pets): empty})
    provider = ZakazProvider(HttpClient(transport, clock, MemoryPauseStore()), clock)
    scope = exclusion(excluded)
    roots = scope.excluded_roots(store.chain)
    first = await run_with_clock(provider.catalog_page(store, None, 1, excluded_roots=roots), clock)
    assert first.root == dairy
    assert ids['Household goods'] not in roots
    if excluded == 'pets':
        assert first.next_cursor is None
        assert transport.requests == [('GET', tree_url), products(dairy)]
    else:
        second = await run_with_clock(provider.catalog_page(store, first.next_cursor, 1, excluded_roots=roots), clock)
        assert second.root == pets and second.next_cursor is None
        assert transport.requests == [('GET', tree_url), products(dairy), products(pets)]
        for row in sample['product_categories']:
            assert decide(scope, store.chain, row['category_id']) == 'unclassified'
