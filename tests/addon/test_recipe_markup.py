import json
from decimal import Decimal
from fractions import Fraction

import pytest

from price_radar.app.recipe_markup import parse_recipe_page


def _script(value):
    return '<script type="application/ld+json">' + json.dumps(value, ensure_ascii=False) + '</script>'


def _recipe(**fields):
    return {"@type": "Recipe", "name": "Зразок", "recipeIngredient": ["1 г солі"], **fields}


def test_json_ld_graph_and_nested_recipe_survive_broken_neighbor():
    first = _recipe(**{
        "@type": ["https://schema.org/Recipe", "Thing"], "@id": "#first",
        "name": "<em>Зразок А</em><script>дія</script> &amp; Б",
        "recipeIngredient": ["<i>2 г</i> солі"], "recipeYield": ["4", "4 порції"],
        "totalTime": "PT45M", "prepTime": "PT1H", "cookTime": "PT12M",
        "image": ["/a.jpg", {"@type": "ImageObject", "contentUrl": "/b.jpg"}],
        "recipeInstructions": "не частина перегляду",
    })
    # Escape the synthetic HTML end tag exactly as a JSON-LD publisher must.
    html = _script([{"@graph": [{"@type": "Article", "mainEntity": first}, {"@type": "Recipe"}]}]).replace(
        "</script> &amp;", "<\\/script> &amp;"
    )
    html += '<script type="application/ld+json">{"неповний":</script>' + _script(_recipe(name="Зразок В"))
    result = parse_recipe_page(html.encode())
    first, second = result.recipes
    assert first.name == "Зразок А & Б"
    assert first.servings == 4
    assert [(time.kind, time.seconds) for time in first.times] == [("total", 2700)]
    assert first.image_candidates == ("/a.jpg", "/b.jpg")
    assert first.ingredients[0].raw == "2 г солі"
    assert first.ingredients[0].quantity == Fraction(2)
    assert second.name == "Зразок В"


def test_microdata_uses_recipe_scope_text_content_datetime_and_image():
    html = '''<div itemscope itemtype="https://schema.org/Recipe">
      <div itemprop="author" itemscope itemtype="https://schema.org/Person">
        <span itemprop="name">Не назва страви</span>
      </div>
      <meta itemprop="name" content="Зразок А">
      <span itemprop="recipeIngredient">2<b> г </b>солі</span>
      <meta itemprop="recipeIngredient" content="3 г цукру">
      <span itemprop="recipeYield">400 г</span>
      <div itemprop="image" itemscope itemtype="https://schema.org/ImageObject">
        <img itemprop="contentUrl" src="/a.jpg?id=1&amp;not=2">
      </div>
      <time itemprop="prepTime" datetime="PT1H15M">неточний напис</time>
      <meta itemprop="cookTime" content="PT15.5S">
      <section itemscope itemtype="http://schema.org/Recipe">
        <h2 itemprop="name">Зразок Б</h2><p itemprop="recipeIngredient">1 г солі</p>
      </section>
    </div>
    <span itemprop="recipeIngredient">11 г солі</span>'''
    first, second = parse_recipe_page(html).recipes
    assert first.servings is None
    assert [row.raw for row in first.ingredients] == ["2 г солі", "3 г цукру"]
    assert [(time.kind, time.seconds) for time in first.times] == [("prep", 4500), ("cook", Decimal("15.5"))]
    assert first.image_candidates == ("/a.jpg?id=1&not=2",)
    assert second.name == "Зразок Б"
    assert [row.raw for row in second.ingredients] == ["1 г солі"]


def test_legacy_pairs_stay_in_each_row_even_with_omitted_list_end_tags():
    html = '''<div itemscope itemtype="http://data-vocabulary.org/Recipe">
      <h2 itemprop="name">Зразок</h2>
      <img itemprop="photo" src="/sample.jpg">
      <ul itemprop="ingredient" itemscope itemtype="http://data-vocabulary.org/RecipeIngredient">
        <li><span itemprop="amount">2 г</span><span itemprop="name">сіль</span>
        <li><span itemprop="name">зубчик часнику</span>
        <li><span itemprop="name">цукор</span><span itemprop="amount">3 г</span>
      </ul>
    </div>'''
    recipe, = parse_recipe_page(html).recipes
    assert [row.raw for row in recipe.ingredients] == ["сіль — 2 г", "зубчик часнику", "цукор — 3 г"]
    assert [row.quantity for row in recipe.ingredients] == [Fraction(2), None, Fraction(3)]
    assert recipe.ingredients[1].clarification == "missing_quantity"
    assert recipe.image_candidates == ("/sample.jpg",)
    assert recipe.servings is None and not recipe.times


def test_legacy_bad_row_does_not_supply_name_or_amount_to_neighbor():
    html = '''<div itemscope itemtype="https://data-vocabulary.org/Recipe">
      <div itemprop="ingredient">
        <div><span itemprop="name">пропуск</span><span itemprop="name">повтор</span>
          <span itemprop="amount">99 г</span></div>
        <div><span itemprop="name">сіль</span></div>
        <div><span itemprop="amount">3 г</span><span itemprop="name">цукор</span></div>
      </div>
      <span itemprop="name">Зразок</span>
    </div>'''
    recipe, = parse_recipe_page(html).recipes
    assert recipe.name == "Зразок"
    assert [row.raw for row in recipe.ingredients] == ["сіль", "цукор — 3 г"]
    assert [row.quantity for row in recipe.ingredients] == [None, Fraction(3)]


@pytest.mark.parametrize("fields, issue", [
    ({"name": "а" * 201}, "name_too_long"),
    ({"recipeIngredient": ["б" * 501]}, "ingredient_too_long"),
    ({"recipeIngredient": ["1 г солі"] * 101}, "too_many_ingredients"),
])
def test_overlong_recipe_is_rejected_without_poisoning_next_recipe(fields, issue):
    result = parse_recipe_page(_script([_recipe(**fields), _recipe(name="Зразок Б")]))
    assert [recipe.name for recipe in result.recipes] == ["Зразок Б"]
    assert issue in result.issues


def test_oversize_input_is_not_partially_parsed():
    html = _script(_recipe()).encode()
    assert len(parse_recipe_page(html.ljust(2 * 1024**2)).recipes) == 1
    for body in (html.ljust(2 * 1024**2 + 1), _script(_recipe()) + "ю" * 1024**2):
        result = parse_recipe_page(body)
        assert not result.recipes and result.issues == ("page_too_large",)


@pytest.mark.parametrize("html", [
    "<article><h1>Зразок</h1><p>1 г солі</p></article>",
    _script(_recipe(recipeIngredient=[])),
    _script(_recipe(recipeIngredient=[{"name": "сіль"}])),
    _script(_recipe(name="<b> </b>")),
    '<div itemscope itemtype="https://other.example/Recipe"><b itemprop="name">Зразок</b>'
    '<b itemprop="recipeIngredient">1 г солі</b></div>',
])
def test_no_supported_recipe(html):
    assert not parse_recipe_page(html).recipes


def test_duplicate_blocks_collapse_without_changing_key_on_reordering():
    a = _recipe(recipeIngredient=["1 г солі", "2 г цукру"], recipeYield="4 порції")
    a_reordered = _recipe(recipeIngredient=["2 г цукру", "1 г солі"], recipeYield="4")
    b = _recipe(recipeIngredient=["3 г солі"])
    first = parse_recipe_page(_script([a, b, a_reordered])).recipes
    reordered = parse_recipe_page(_script([b, a_reordered])).recipes
    assert len(first) == 2
    assert [row.raw for row in first[0].ingredients] == ["1 г солі", "2 г цукру"]
    assert [recipe.dish_key for recipe in first] == [recipe.dish_key for recipe in reversed(reordered)]


def test_id_is_stable_across_edits_only_when_unambiguous():
    first = _recipe(**{"@id": "#один"})
    changed = _recipe(**{"@id": "#один", "recipeIngredient": ["2 г солі"]})
    a, = parse_recipe_page(_script([first, first])).recipes
    b, = parse_recipe_page(_script(changed)).recipes
    assert a.dish_key == b.dish_key
    duplicates = parse_recipe_page(_script([first, changed])).recipes
    assert len({a.dish_key, *(recipe.dish_key for recipe in duplicates)}) == 3


@pytest.mark.parametrize("value, seconds", [
    ("P1DT2H3M", 93780), ("P1W", 604800), ("PT0S", 0),
    ("P", None), ("P1M", None), ("P1DT", None), ("PT1.5H30M", None),
])
def test_iso_time_derives_seconds_only_for_fixed_duration(value, seconds):
    recipe, = parse_recipe_page(_script(_recipe(totalTime=value))).recipes
    assert [time.seconds for time in recipe.times] == ([] if seconds is None else [seconds])


def test_deep_json_recipe_is_not_used_and_valid_neighbor_survives():
    deep = _recipe(name="Надмірна вкладеність")
    for _ in range(80):
        deep = {"mainEntity": deep}
    result = parse_recipe_page(_script([deep, _recipe()]))
    assert [recipe.name for recipe in result.recipes] == ["Зразок"]
