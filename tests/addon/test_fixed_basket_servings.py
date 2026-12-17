import pytest

from price_radar.app.fixed_basket_servings import fixed_basket_servings


def ingredient(key, quantity, *, approximate=False, have=False):
    return {"group": key, "quantity": quantity, "have": have, "approximate": approximate}


def group(key, leftover, *, unit="g", approximate=False):
    return {"id": key, "product": key, "unit": unit, "leftover": leftover,
            "purchases": [{"product_key": "same-sku", "approximate": approximate, "reference_weight": False}]}


@pytest.mark.parametrize(("ingredients", "groups", "portions", "count", "limits", "estimate"), [
    ([ingredient("борошно", "300"), ingredient("цукор", "120")],
     [group("борошно", "200"), group("цукор", "120")], 4, 2, [("борошно", "25")], False),
    ([ingredient("борошно", "25"), ingredient("борошно", "25"), ingredient("цукор", "30")],
     [group("борошно", "100"), group("цукор", "60"), group("basket:pin", "900")], 1, 2,
     [("борошно", "50"), ("цукор", "30")], False),
    ([ingredient("борошно", "300", have=True), ingredient("цукор", "120")],
     [group("борошно", "0"), group("цукор", "120")], 4, 0, [("борошно", "75")], False),
    ([ingredient("морква", "1/2", approximate=True)],
     [group("морква", "20", unit="pcs", approximate=True)], 1, 40, [("морква", "1/2")], True),
])
def test_only_allocated_surplus_covers_extra_servings(ingredients, groups, portions, count, limits, estimate):
    result = fixed_basket_servings({"servings": portions, "ingredients": ingredients}, groups)
    assert result == {"servings": count, "approximate": estimate,
                      "limits": [{"product": key, "unit": next(g["unit"] for g in groups if g["id"] == key),
                                  "shortage": shortage} for key, shortage in limits]}


def test_approximate_reserve_for_another_dish_marks_capacity_as_estimated():
    dish = {"servings": 1, "ingredients": [ingredient("борошно", "75")]}
    groups = [group("борошно", "200")]
    unrelated = ingredient("цукор", "100", approximate=True)
    assert fixed_basket_servings(dish, groups, baseline=[unrelated])["approximate"] is False
    comparable = ingredient("борошно", "100", approximate=True)
    assert fixed_basket_servings(dish, groups, baseline=[comparable])["approximate"] is True


@pytest.mark.parametrize(("quantity", "unit", "leftover"), [(None, None, "0"), ("75", None, "20"),
                                                         ("75", "g", None), ("0", "g", "10")])
def test_unknown_or_no_positive_increment_never_becomes_zero(quantity, unit, leftover):
    dish = {"servings": 1, "ingredients": [ingredient("борошно", quantity, have=True)]}
    assert fixed_basket_servings(dish, [group("борошно", leftover, unit=unit)]) is None
