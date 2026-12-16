from fractions import Fraction

import pytest

from price_radar.app.recipe_ingredients import parse_ingredient
from price_radar.app.recipe_measures import QuantityRange, convert_quantity


@pytest.mark.parametrize(
    "raw, quantity, unit, product, note, clarification",
    [
        ("2 ст. л. борошна (просіяти)", 2, "tbsp", "борошно", "просіяти", None),
        ("2 столові ложки борошна", 2, "tbsp", "борошно", "", None),
        ("борошно — 200 г", 200, "g", "борошно", "", None),
        ("борошно 200 г", 200, "g", "борошно", "", None),
        ("борошно, 200 г, просіяти", 200, "g", "борошно", "просіяти", None),
        ("200 г борошна, просіяти", 200, "g", "борошно", "просіяти", None),
        ("1½ л молока 2,5%", Fraction(3, 2), "l", "молоко 2,5%", "", None),
        ("молоко 2,5 % — 1 1/2 л", Fraction(3, 2), "l", "молоко 2,5%", "", None),
        ("молоко (2,5 %) — 1 л", 1, "l", "молоко 2,5%", "", None),
        ("1/2 кг яблук", Fraction(1, 2), "kg", "яблуко", "", None),
        ("½ кг яблук", Fraction(1, 2), "kg", "яблуко", "", None),
        ("0,25 л олії", Fraction(1, 4), "l", "олія", "", None),
        ("1½ склянки молока", Fraction(3, 2), "cup", "молоко", "", None),
        ("1 ⁄ 2 склянки молока", Fraction(1, 2), "cup", "молоко", "", None),
        ("2–3 ст. л. олії", QuantityRange(2, 3), "tbsp", "олія", "", "range"),
        ("2 - 3 ч.л. олії", QuantityRange(2, 3), "tsp", "олія", "", "range"),
        ("2–3 перці", QuantityRange(2, 3), "pcs", "перець", "", "range"),
        ("2 морквини", 2, "pcs", "морква", "", None),
        ("зубчик часнику", 1, "clove", "часник", "", None),
        ("2 зубчики часнику", 2, "clove", "часник", "", None),
        ("5 зубчиків часнику", 5, "clove", "часник", "", None),
        ("часник — зубчик", 1, "clove", "часник", "", None),
        ("2 зубчики", 2, "clove", "", "", "missing_product"),
        ("5 зубчиків", 5, "clove", "", "", "missing_product"),
        ("1½ склянки", Fraction(3, 2), "cup", "", "", "missing_product"),
        ("2–3 ст. л.", QuantityRange(2, 3), "tbsp", "", "", "range"),
        ("зубчики часнику", None, None, "зубчики часник", "", "missing_quantity"),
        ("100 г мʼякого сиру (кімнатної температури)", 100, "g", "м'якого сир", "кімнатної температури", None),
        ("  100\u00a0г\u202fсиру (дрібно (не обов’язково)) ", 100, "g", "сир", "дрібно (не обов'язково)", None),
        ("1,5% молока", None, None, "1,5% молоко", "", "missing_quantity"),
        ("сіль за смаком", None, None, "сіль", "за смаком", "to_taste"),
        ("сіль (за смаком)", None, None, "сіль", "за смаком", "to_taste"),
        ("за смаком", None, None, "", "за смаком", "to_taste"),
        ("2 жмені борошна", None, None, "2 жмені борошна", "", "unknown_measure"),
        ("борошно — 2 жмені", None, None, "борошно — 2 жмені", "", "unknown_measure"),
        ("борошно 2 жмені", None, None, "борошно 2 жмені", "", "unknown_measure"),
        ("1/0 кг борошна", None, "kg", "борошно", "", "invalid_quantity"),
        ("3–2 г солі", None, "g", "сіль", "", "invalid_quantity"),
        ("-2 л молока", None, "l", "молоко", "", "invalid_quantity"),
        ("0 г солі", None, "g", "сіль", "", "invalid_quantity"),
        ("200 г борошна (вода 2 ст. л.)", 200, "g", "борошно", "вода 2 ст. л.", None),
        ("шоколад 70% (за бажанням)", None, None, "шоколад 70%", "за бажанням", "missing_quantity"),
    ],
)
def test_parse_ingredient(raw, quantity, unit, product, note, clarification):
    row = parse_ingredient(raw)
    assert (row.raw, row.quantity, row.unit, row.product, row.note, row.clarification) == (
        raw, quantity, unit, product, note, clarification,
    )


def test_parsed_flour_keeps_note_out_of_density_lookup():
    row = parse_ingredient("2 ст. л. борошна (просіяти)")
    result = convert_quantity(row.quantity, row.unit, "g", product=row.product)
    assert result.quantity == 18
    assert result.approximate
