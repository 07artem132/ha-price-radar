from decimal import Decimal
from fractions import Fraction

import pytest

from price_radar.app.recipe_measures import ActualMeasure, QuantityRange, convert_quantity


@pytest.mark.parametrize(
    "quantity, source, target, product, expected, approximate, bounds",
    [
        (2, "tbsp", "ml", "борошно", 30, True, None),
        (2, "tbsp", "g", "борошно", 18, True, None),
        (Fraction(3, 2), "l", "ml", "молоко 2,5%", 1500, False, None),
        (Fraction(1, 2), "kg", "g", "яблуко", 500, False, None),
        (Fraction(1, 4), "l", "ml", "олія", 250, False, None),
        (Fraction(3, 2), "cup", "ml", "молоко", 375, True, None),
        (QuantityRange(2, 3), "tbsp", "ml", "олія", QuantityRange(30, 45), True, None),
        (2, "pcs", "g", "морква", 240, True, QuantityRange(200, 300)),
        (2, "pcs", "g", "цибуля", 200, True, None),
        (2, "pcs", "g", "картопля", 300, True, None),
        (2, "pcs", "g", "буряк", 500, True, None),
        (1, "head", "g", "часник", 50, True, None),
        (1, "head", "clove", "часник", 10, True, QuantityRange(8, 12)),
        (1, "clove", "head", "часник", Fraction(1, 10), True,
         QuantityRange(Fraction(1, 12), Fraction(1, 8))),
        (1, "clove", "g", "часник", 5, True, QuantityRange(Fraction(25, 6), Fraction(25, 4))),
        (1, "bunch", "g", "кріп", 40, True, QuantityRange(30, 50)),
        (QuantityRange(2, 3), "bunch", "g", "кріп", QuantityRange(80, 120), True,
         QuantityRange(60, 150)),
    ],
)
def test_converts_ingredient_quantities_without_averaging_ranges(
    quantity, source, target, product, expected, approximate, bounds,
):
    result = convert_quantity(quantity, source, target, product=product)
    assert (result.quantity, result.unit, result.approximate, result.bounds, result.issue) == (
        expected, target, approximate, bounds, None,
    )


@pytest.mark.parametrize(
    "source, target, product, overrides, weights, actual, expected, approximate",
    [
        ("tbsp", "g", "борошно", {"densities_g_ml": {"борошно": 0.5}}, None, None, 15, True),
        ("tbsp", "g", "борошно", {"volumes_ml": {"tbsp": 20}}, None, None, 24, True),
        ("ml", "g", "мед", {"densities_g_ml": {"мед": Decimal("1.4")}}, None, None,
         Fraction(14, 5), True),
        ("pcs", "g", "морква", None, {"морква": 150}, None, 300, True),
        ("pcs", "g", "морква", None, {"морква": 150}, ActualMeasure("pcs", "kg", Decimal("0.14")),
         280, False),
        ("head", "clove", "часник", {"transitions": {"garlic_head_cloves": 9}}, None, None, 18, True),
        ("head", "clove", "часник", {"transitions": {"garlic_head_cloves": 9}}, None,
         ActualMeasure("head", "clove", 8), 16, False),
        ("bunch", "g", "кріп", {"transitions": {"dill_bunch_grams": 45}}, None,
         ActualMeasure("bunch", "g", 50), 100, False),
    ],
)
def test_overrides_apply_to_one_conversion_and_actual_content_wins(
    source, target, product, overrides, weights, actual, expected, approximate,
):
    result = convert_quantity(
        2, source, target, product=product, measure_overrides=overrides,
        produce_weight_overrides=weights, actual=actual,
    )
    assert (result.quantity, result.approximate, result.bounds) == (expected, approximate, None)
    if product == "борошно":
        assert convert_quantity(2, "tbsp", "g", product=product).quantity == 18


def test_override_can_preserve_a_reference_interval():
    result = convert_quantity(2, "pcs", "g", product="морква", produce_weight_overrides={
        "морква": {"minimum": 140, "estimate": 150, "maximum": 180},
    })
    assert (result.quantity, result.bounds) == (300, QuantityRange(280, 360))


@pytest.mark.parametrize(
    "source, target, product, issue",
    [
        ("cup", "g", "сіль", "unknown_density"),
        ("g", "ml", "сіль", "unknown_density"),
        ("pcs", "g", "яйце", "incompatible_units"),
        ("clove", "head", "цибуля", "incompatible_units"),
        ("bunch", "g", "петрушка", "incompatible_units"),
        ("pinch", "g", "сіль", "incompatible_units"),
        ("pinch", "pinch", "сіль", "incompatible_units"),
    ],
)
def test_missing_factor_does_not_claim_a_quantity(source, target, product, issue):
    result = convert_quantity(1, source, target, product=product)
    assert result.quantity is None
    assert result.issue == issue


@pytest.mark.parametrize(
    "overrides, weights",
    [
        ({"volumes_ml": {"kg": 10}}, None),
        ({"densities_g_ml": {"борошно": 0}}, None),
        ({"densities_g_ml": {"борошно": True}}, None),
        ({"densities_g_ml": {"борошно": float("inf")}}, None),
        ({"transitions": {"pcs_to_l": 7}}, None),
        (None, {"морква": {"minimum": 140, "estimate": 120, "maximum": 150}}),
    ],
)
def test_rejects_invalid_reference_overrides(overrides, weights):
    with pytest.raises(ValueError):
        convert_quantity(
            1, "tbsp", "g", product="борошно", measure_overrides=overrides,
            produce_weight_overrides=weights,
        )
