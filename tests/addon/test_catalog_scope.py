import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES, category_for


def scope(*allowed, excluded=(), mode='selected'):
    return CollectionScope(CATEGORIES, mode=mode, included=allowed, excluded=excluded)


def test_selection_includes_descendants_but_never_overrides_exclusions():
    selection = scope('milk', 'cheese', 'dog_food', excluded=('pets', 'cream_cheese'))
    assert selection.decide(['milk']) == 'accepted'
    assert selection.decide(['hard_cheese']) == 'accepted'
    assert selection.decide(['cream_cheese']) == 'excluded'
    assert selection.decide(['dog_food']) == 'excluded'
    assert selection.decide(['milk', 'cat_food']) == 'excluded'
    assert selection.decide(['cat_food', 'milk']) == 'excluded'
    assert selection.decide(['sausage']) == 'unselected'
    assert selection.decide(['dairy']) == 'unclassified'
    assert selection.decide(['cheese']) == 'unclassified'
    assert selection.decide(['unknown_source_category']) == 'unclassified'
    assert selection.decide([]) == 'unclassified'
    assert not selection.empty


def test_disabling_selection_retains_rules_without_restricting_other_installations():
    first = scope('cat_food', mode='all', excluded=['dairy'])
    assert first.decide(['hard_cheese']) == 'excluded'
    assert first.decide(['sausage']) == 'accepted'
    assert first.decide([]) == 'unclassified'
    assert scope(mode='all').decide([]) == 'accepted'
    assert scope(mode='all').decide(['hard_cheese']) == 'accepted'
    assert scope('cat_food', mode='all').decide(['milk']) == 'accepted'


def test_restricted_scope_does_not_require_a_request_for_a_disjoint_file_or_root():
    selection = scope('cat_food', 'hard_cheese')
    assert not selection.request_part(['dog_food', 'milk'])
    assert selection.request_part(['pets'])
    assert selection.request_part(['pet_food', 'sausage'])
    assert selection.request_part(['dairy'])
    assert selection.request_part(['unmapped_part'])
    assert selection.request_part([])
    assert not scope('milk', excluded=['pets']).request_part(['pets'])
    assert not scope(mode='all', excluded=['pets']).request_part(['cat_food', 'dog_food'])
    assert scope('milk').request_part(['pets'], compatible=False)


@pytest.mark.parametrize('selection', [scope(), scope('cat_food', excluded=['pets']), scope('retired_key'),
                                       scope('pet_food', excluded=['cat_food', 'dog_food']),
                                       scope(mode='all', excluded=[c.key for c in CATEGORIES if c.parent is None])])
def test_empty_scope_never_falls_back_to_everything(selection):
    assert selection.empty
    assert not selection.request_part([])
    assert not selection.request_part(['milk'])
    assert selection.decide(['milk']) != 'accepted'
    assert selection.decide([]) != 'accepted'


def test_provider_category_evidence_is_exact_and_namespaced():
    assert category_for('atb', 'Молоко') == 'milk'
    assert category_for('atb', 'Згущене молоко') == 'condensed_milk'
    assert category_for('atb', 'Молоко для котів') is None
    assert category_for('silpo', 'Молоко') is None
    assert category_for('silpo', 'krem-syry-5005') == 'cream_cheese'
    assert category_for('metro', 'special-offers-metro') is None
    assert category_for('metro', None) is None
    selection = scope('milk')
    assert '436-tovari-dlya-tvarin' in selection.excluded_roots('atb')
    assert 'molocni-produkti-ta-ajca' not in selection.excluded_roots('atb')
    assert not selection.excluded_roots('silpo')
    assert '436-tovari-dlya-tvarin' not in scope('cat_food').excluded_roots('atb')
    assert 'molocni-produkti-ta-ajca' not in scope('eggs').excluded_roots('atb')


def test_varus_canned_fish_is_not_all_preserves_or_a_promotion():
    fish = scope('fish')
    assert fish.includes_native('varus', '59442')
    assert not fish.includes_native('varus', '58295')
    assert not fish.includes_native('varus', '59602')
    assert scope('canned_fish', excluded=['fish']).selected_codes('varus') == frozenset()
    assert scope('fish', 'rice', excluded=['canned_fish']).selected_codes('varus') == {'52902'}


def test_varus_product_groups_are_exact_and_mixed_cheeses_do_not_bypass_exclusions():
    selected = scope('milk', 'cheese', 'cat_food', 'rice', excluded=['cream_cheese', 'pets'])
    categories = ['53047', '59280', '59282', '59283', '53246', '59505', '52902', None]
    result = selected.select(categories, lambda native: (selected.provider_category('varus', native),))
    assert result.items == ('53047', '59282', '52902')
    assert (result.excluded, result.unclassified) == (2, 3)
    assert scope('cat_food').includes_native('varus', '53246')
    assert not scope('cat_food').includes_native('varus', '59505')
    assert not scope('hard_cheese').includes_native('varus', '59280')
    assert not scope('flour').includes_native('varus', '52913')
    assert not scope('milk').includes_native('metro', '53047')


def test_mixed_page_keeps_counters_and_never_returns_hidden_rows():
    selection = scope('dairy', excluded=['yogurt'])
    rows = ['Йогурти', 'Молоко', 'Згущене молоко', None, 'Норі і Паніровка']
    result = selection.select(rows, lambda category: (category_for('atb', category),))
    assert result.items == ('Молоко', 'Згущене молоко')
    assert (result.received, result.excluded, result.unselected, result.unclassified) == (5, 1, 1, 1)
    assert selection.select(['Йогурти'], lambda category: (category_for('atb', category),)).items == ()
