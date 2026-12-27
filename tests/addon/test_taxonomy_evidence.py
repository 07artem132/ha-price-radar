import json
from pathlib import Path

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES, category_for
from price_radar.app.http import HttpClient, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import Store
from price_radar.app.providers.zakaz import ZakazProvider
from test_providers import ROOT, replay_json, run_with_clock
from test_silpo_catalog import STORE as SILPO, fixture as silpo_fixture, replay as silpo_replay, route as silpo_route

FIXTURES = Path(__file__).resolve().parents[1] / 'fixtures' / 'taxonomy'


def evidence(name):
    return json.loads((FIXTURES / name).read_text(encoding='utf-8'))


def selection(*included):
    return CollectionScope(CATEGORIES, mode='selected', included=included, excluded=())


def exclusion(*excluded):
    return CollectionScope(CATEGORIES, mode='all', included=(), excluded=excluded)


def test_silpo_branch_distinguishes_milk_cheese_sausage_and_pet_food_from_mixed_categories():
    # Тільки sectionSlug, якщо його повернула картка; title тут лише для читання витягу дерева.
    nodes = {row['title']: row['slug'] for row in evidence('silpo-categories.json')['items']}

    def decision(policy, title):
        return policy.decide((category_for('silpo', nodes[title]),))

    milk = selection('milk')
    assert decision(milk, 'Молоко') == 'accepted'
    assert decision(milk, 'Вершки') == 'unselected'
    assert decision(milk, 'Молоко, вершки') == 'unclassified'
    assert decision(milk, 'Молочні продукти та яйця') == 'unclassified'
    assert decision(selection('dairy'), 'Молоко, вершки') == 'accepted'
    assert decision(selection('cheese'), 'Сири тверді і напівтверді') == 'accepted'
    assert decision(selection('hard_cheese'), 'Сири тверді і напівтверді') == 'unclassified'
    assert decision(selection('processed_cheese'), 'Сири плавлені') == 'accepted'
    assert decision(selection('sausage'), 'Ковбаси') == 'accepted'
    assert decision(selection('sausage'), "Ковбаси і м'ясні делікатеси") == 'unclassified'

    no_feed = exclusion('pet_food')
    assert decision(no_feed, 'Корм для котів') == decision(no_feed, 'Корм для собак') == 'excluded'
    assert decision(no_feed, 'Наповнювачі і котячі туалети') == 'accepted'
    assert decision(no_feed, 'Для котів') == decision(no_feed, 'Для собак') == 'unclassified'
    assert decision(selection('cat_food'), 'Корм для собак') == 'unselected'


def test_atb_card_categories_allow_feed_exclusion_but_do_not_guess_species_or_butter():
    cards = evidence('atb-card-categories.json')
    feed, filler = cards['https://www.atbmarket.com/catalog/436-tovari-dlya-tvarin']
    feed = category_for('atb', feed)
    filler = category_for('atb', filler)
    policy = exclusion('pet_food')
    assert policy.decide((feed,)) == 'excluded'
    assert policy.decide((filler,)) == 'accepted'
    assert selection('cat_food').decide((feed,)) == 'unclassified'
    assert policy.excluded_roots('atb') == frozenset()
    assert exclusion('pets').excluded_roots('atb') == frozenset({'436-tovari-dlya-tvarin'})

    milk, butter_or_margarine = cards['https://www.atbmarket.com/catalog/molocni-produkti-ta-ajca']
    assert selection('milk').decide((category_for('atb', milk),)) == 'accepted'
    assert exclusion('butter').decide((category_for('atb', butter_or_margarine),)) == 'unclassified'
    assert all(selection('cheese').decide((category_for('atb', native),)) == 'accepted'
               for native in cards['https://www.atbmarket.com/catalog/siri'])
    sausage, delicatessen, frankfurters = cards['https://www.atbmarket.com/catalog/360-kovbasa-i-m-yasni-delikatesi']
    assert selection('sausage').decide((category_for('atb', sausage),)) == 'accepted'
    assert selection('sausage').decide((category_for('atb', delicatessen),)) == 'unclassified'
    assert selection('frankfurters').decide((category_for('atb', frankfurters),)) == 'accepted'


async def test_silpo_catalog_filters_recorded_items_by_section_slug(clock):
    provider, _ = silpo_replay(clock, {silpo_route(0, 10): silpo_fixture('catalog-first')})
    page = await provider.catalog_page(SILPO, None, 10)
    offers = {offer.product_id: offer for offer in page.offers}

    def decision(policy, product_id):
        offer = offers[product_id]
        return policy.decide((policy.provider_category(offer.chain, offer.category),))

    assert decision(selection('fish'), '329571') == 'accepted'  # Рибна консервація.
    assert decision(selection('vegetables'), '974596') == 'unclassified'  # Кабачкова ікра не свіжа городина.
    assert decision(selection('cheese'), '798887') == 'accepted'  # Раніше відомий розсільний сир.


async def test_metro_catalog_root_does_not_infer_leaf_from_product_title(clock):
    store = Store('metro', '48215611', 'МЕТРО', '', 50.45, 30.52, 'Київ')
    tree = f'{ROOT}{store.store_id}/categories/'
    products = f'{tree}for-animals-metro/products/?page=1&per_page=3'
    sample = evidence('metro-pets-page.json')
    transport = ReplayTransport({
        ('GET', tree): replay_json(200, sample['categories']),
        ('GET', products): replay_json(200, sample),
    })
    provider = ZakazProvider(HttpClient(transport, clock, MemoryPauseStore()), clock)
    page = await run_with_clock(provider.catalog_page(store, None, 3), clock)

    def collect(policy):
        return policy.select(page.offers, lambda offer: (policy.provider_category(offer.chain, offer.category),))

    pets = collect(selection('pets'))
    assert [offer.product_id for offer in pets.items] == ['04820284565424', '04820284560788', '04820284560733']
    no_feed = collect(exclusion('pet_food'))
    assert no_feed.items == () and no_feed.unclassified == 3
    assert collect(selection('cat_food')).unclassified == 3
    assert 'for-animals-metro' not in exclusion('pet_food').excluded_roots('metro')
    assert 'for-animals-metro' in exclusion('pets').excluded_roots('metro')
    assert ('GET', products) in transport.requests

    cat, dog, litter = sample['categories'][0]['children']
    assert exclusion('pet_food').decide((category_for('metro', cat['children'][0]['id']),)) == 'excluded'
    assert selection('dog_food').decide((category_for('metro', dog['children'][0]['id']),)) == 'accepted'
    assert exclusion('pet_food').decide((category_for('metro', litter['id']),)) == 'accepted'


def test_mixed_sausage_and_burger_roots_are_not_evidence_of_sausage():
    for chain, native in (('metro', 'sausages-and-burgers-metro'), ('novus', 'sausages-and-burgers')):
        assert selection('sausage').decide((category_for(chain, native),)) == 'unclassified'
        assert selection('meat').decide((category_for(chain, native),)) == 'accepted'
