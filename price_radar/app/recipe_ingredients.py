"""Розбір українського рядка складника без добору товарів."""

import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal

from .recipe_measures import (
    SINGULAR_ALIASES,
    UNIT_ALIASES,
    WHOLE_ITEMS,
    QuantityRange,
    canonical_product,
    normalize_ingredient_text,
)

Clarification = Literal["range", "to_taste", "missing_quantity", "missing_product", "unknown_measure", "invalid_quantity"]


@dataclass(frozen=True, slots=True)
class Ingredient:
    raw: str
    quantity: Fraction | QuantityRange | None
    unit: str | None
    product: str
    note: str
    clarification: Clarification | None


_VULGAR = dict(zip("¼½¾⅐⅑⅒⅓⅔⅕⅖⅗⅘⅙⅚⅛⅜⅝⅞", map(Fraction, (
    "1/4", "1/2", "3/4", "1/7", "1/9", "1/10", "1/3", "2/3", "1/5", "2/5", "3/5", "4/5",
    "1/6", "5/6", "1/8", "3/8", "5/8", "7/8",
)), strict=True))
_VULGAR_CHAR = f"[{''.join(_VULGAR)}]"
_FRACTION = r"[0-9]+\s*/\s*[0-9]+"
_NUMBER = rf"[-−]?(?:[0-9]+ (?:{_FRACTION})|{_FRACTION}|[0-9]*\s*{_VULGAR_CHAR}|[0-9]+(?:[.,][0-9]+)?)"
_QUANTITY = rf"(?P<lower>{_NUMBER})(?:\s*[-–—−]\s*(?P<upper>{_NUMBER}))?"


def _alternatives(forms: Iterable[str]) -> str:
    return "|".join(map(re.escape, sorted(forms, key=lambda form: (-len(form), form))))


_UNIT = rf"(?P<unit>{_alternatives(UNIT_ALIASES)})\.?(?!\w)"
_WHOLE = rf"(?P<whole>{_alternatives(WHOLE_ITEMS)})(?!\w)"
_SINGULAR = rf"(?P<unit>{_alternatives(SINGULAR_ALIASES)})(?!\w)"
_PREFIX = re.compile(rf"{_QUANTITY}\s*(?:{_UNIT}|{_WHOLE})")
_SUFFIX = re.compile(rf"(?<![\w/.,]){_QUANTITY}\s*{_UNIT}$")
_PREFIX_SINGULAR = re.compile(_SINGULAR)
_SUFFIX_SINGULAR = re.compile(rf"(?<!\w){_SINGULAR}$")
_MEASURE_ONLY = re.compile(rf"(?<![\w/.,]){_QUANTITY}")
_COMMA = re.compile(r"(?<![0-9]),|,(?![0-9])")
_TASTE = re.compile(r"\bза смаком\b", re.IGNORECASE)
_LETTER = re.compile(r"[^\W\d_]")
_PERCENT_SPACE = re.compile(r"(?<=[0-9]) +%")
_PERCENT_NOTE = re.compile(r"([0-9]+(?:[.,][0-9]+)?) *%")
_EDGE_PUNCTUATION = " ,:;–—-"


def _number(text: str) -> Fraction:
    text = text.strip().replace("−", "-").replace(",", ".")
    if (vulgar := _VULGAR.get(text[-1])) is not None:
        whole = text[:-1].rstrip().removeprefix("-")
        return (int(whole or 0) + vulgar) * (-1 if text.startswith("-") else 1)
    if "/" in text:
        numerator, denominator = text.split("/")
        whole, _, part = numerator.strip().rpartition(" ")
        fraction = Fraction(int(part), int(denominator))
        if whole:
            return int(whole) - fraction if whole.startswith("-") else int(whole) + fraction
        return fraction
    return Fraction(text)


def _quantity(match: re.Match) -> Fraction | QuantityRange | None:
    try:
        lower = _number(match["lower"])
        upper = _number(match["upper"]) if match["upper"] is not None else lower
    except ZeroDivisionError:
        return None
    if not 0 < lower <= upper:
        return None
    return QuantityRange(lower, upper) if match["upper"] is not None else lower


def _extract_notes(text: str) -> tuple[str, list[str]]:
    fragments = []
    notes = []
    depth = start = end = 0
    for index, char in enumerate(text):
        if char == "(":
            if depth == 0:
                start = index
            depth += 1
        elif char == ")" and depth:
            depth -= 1
            if depth == 0:
                fragments.append(text[end:start])
                if note := text[start + 1:index].strip():
                    notes.append(note)
                end = index + 1
    if end == 0:
        return text, notes
    fragments.append(text[end:])
    return normalize_ingredient_text(" ".join(fragments)), notes


def _measured(text: str) -> tuple[Fraction | QuantityRange | None, str, str] | None:
    if match := _PREFIX.match(text):
        rest = text[match.end():].strip(_EDGE_PUNCTUATION)
        if whole := match["whole"]:
            return _quantity(match), "pcs", f"{WHOLE_ITEMS[whole]} {rest}".rstrip()
        return _quantity(match), UNIT_ALIASES[match["unit"]], rest
    if match := _SUFFIX.search(text):
        return _quantity(match), UNIT_ALIASES[match["unit"]], text[:match.start()].strip(_EDGE_PUNCTUATION)
    if match := _PREFIX_SINGULAR.match(text):
        return Fraction(1), UNIT_ALIASES[match["unit"]], text[match.end():].strip(_EDGE_PUNCTUATION)
    if match := _SUFFIX_SINGULAR.search(text):
        product = text[:match.start()].strip(_EDGE_PUNCTUATION)
        if _LETTER.search(product) and not any(_non_percent_quantities(product)):
            return Fraction(1), UNIT_ALIASES[match["unit"]], product
    return None


def _non_percent_quantities(text: str) -> Iterator[re.Match[str]]:
    for match in _MEASURE_ONLY.finditer(text):
        if not text[match.end():].lstrip().startswith("%"):
            yield match


def _measured_with_note(text: str) -> tuple[tuple[Fraction | QuantityRange | None, str, str] | None, str]:
    for comma in _COMMA.finditer(text):
        if (result := _measured(text[:comma.start()].rstrip().casefold())) is not None and result[2]:
            return result, text[comma.end():].strip(_EDGE_PUNCTUATION)
    return _measured(text.casefold()), ""


def parse_ingredient(raw: str) -> Ingredient:
    """Зберегти початковий рядок та відокремити міру, назву й уточнення."""
    text, notes = _extract_notes(normalize_ingredient_text(raw).replace("⁄", "/"))
    text, mentions_taste = _TASTE.subn("", text)
    if mentions_taste:
        notes.append("за смаком")
    text = _PERCENT_SPACE.sub("%", normalize_ingredient_text(text)).strip(" ,:;")
    result, comma_note = _measured_with_note(text)
    if comma_note:
        notes.append(comma_note)
    product_percentages = []
    culinary_notes = []
    for note in notes:
        if match := _PERCENT_NOTE.fullmatch(note):
            product_percentages.append(f"{match[1]}%")
        else:
            culinary_notes.append(note)
    note = "; ".join(culinary_notes)
    if result is None:
        to_taste = mentions_taste or _TASTE.search(note)
        unknown_measure = any(_non_percent_quantities(text))
        clarification: Clarification = "to_taste" if to_taste else (
            "unknown_measure" if unknown_measure else "missing_quantity"
        )
        # Невідому міру не відділяємо евристично від продукту.
        product = text if unknown_measure else canonical_product(text)
        return Ingredient(raw, None, None, " ".join(filter(None, [product, *product_percentages])), note, clarification)
    quantity, unit, product = result
    if quantity is None:
        clarification = "invalid_quantity"
    elif isinstance(quantity, QuantityRange):
        clarification = "range"
    elif not _LETTER.search(product):
        clarification = "missing_product"
    else:
        clarification = None
    product = " ".join(filter(None, [canonical_product(product), *product_percentages]))
    return Ingredient(raw, quantity, unit, product, note, clarification)
