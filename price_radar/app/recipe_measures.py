"""Довідкові перерахунки мір складників без припущень про спосіб продажу."""

import json
import re
from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Literal, TypedDict

Number = int | float | Fraction | Decimal


class ReferenceInterval(TypedDict):
    minimum: Number
    estimate: Number
    maximum: Number


Reference = Number | ReferenceInterval


class MeasureOverrides(TypedDict, total=False):
    volumes_ml: Mapping[str, Reference]
    densities_g_ml: Mapping[str, Reference]
    transitions: Mapping[str, Reference]


@dataclass(frozen=True, slots=True)
class QuantityRange:
    minimum: Fraction
    maximum: Fraction


@dataclass(frozen=True, slots=True)
class ActualMeasure:
    """Фактична кількість `target` на одну відому одиницю `source`."""

    source: str
    target: str
    amount: Number


@dataclass(frozen=True, slots=True)
class Conversion:
    quantity: Fraction | QuantityRange | None
    unit: str
    approximate: bool = False
    bounds: QuantityRange | None = None
    issue: Literal["unknown_density", "incompatible_units"] | None = None


@dataclass(frozen=True, slots=True)
class _Factor:
    minimum: Fraction
    estimate: Fraction
    maximum: Fraction
    approximate: bool = False

    def multiply(self, other: "_Factor") -> "_Factor":
        return _Factor(
            self.minimum * other.minimum, self.estimate * other.estimate,
            self.maximum * other.maximum, self.approximate or other.approximate,
        )

    def inverse(self) -> "_Factor":
        return _Factor(1 / self.maximum, 1 / self.estimate, 1 / self.minimum, self.approximate)


def _positive_fraction(value: Number) -> Fraction:
    if isinstance(value, bool) or not isinstance(value, (int, float, Fraction, Decimal)):
        raise ValueError("Потрібне додатне скінченне число")
    try:
        fraction = Fraction(str(value)) if isinstance(value, float) else Fraction(value)
    except (ValueError, OverflowError) as exc:
        raise ValueError("Потрібне додатне скінченне число") from exc
    if fraction <= 0:
        raise ValueError("Потрібне додатне скінченне число")
    return fraction


def _exact(value: Fraction) -> _Factor:
    return _Factor(value, value, value)


def _reference(value: Reference) -> _Factor:
    if not isinstance(value, Mapping):
        fraction = _positive_fraction(value)
        return _Factor(fraction, fraction, fraction, True)
    if value.keys() != {"minimum", "estimate", "maximum"}:
        raise ValueError("Потрібні мінімум, оцінка й максимум")
    lower = _positive_fraction(value["minimum"])
    estimate = _positive_fraction(value["estimate"])
    upper = _positive_fraction(value["maximum"])
    if not lower <= estimate <= upper:
        raise ValueError("Оцінка має бути в межах інтервалу")
    return _Factor(lower, estimate, upper, True)


def _read_table(name: str) -> dict:
    path = Path(__file__).with_name("data") / name
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


_measures = _read_table("recipe_measures.uk.json")
_produce = _read_table("produce_weights.uk.json")
MEASURE_VERSION = _measures["version"]
PRODUCE_WEIGHT_VERSION = _produce["version"]
UNIT_ALIASES = {alias: unit for unit, aliases in _measures["aliases"].items() for alias in aliases}
SINGULAR_ALIASES = frozenset(_measures["singular"])
WHOLE_ITEMS = {alias: product for product, forms in _measures["whole_items"].items() for alias in forms}
_PRODUCT_FORMS = _measures["products"] | WHOLE_ITEMS
_APOSTROPHES = str.maketrans({char: "'" for char in "’‘ʼ`"})
_WORD = re.compile(r"[^\W\d_]+(?:'[^\W\d_]+)*")
_VOLUMES = {unit: _reference(value) for unit, value in _measures["volumes_ml"].items()}
_DENSITIES = {product: _reference(value) for product, value in _measures["densities_g_ml"].items()}
_TRANSITIONS = {
    key: (row["product"], row["from"], row["to"], _reference(row["factor"]))
    for key, row in _measures["transitions"].items()
}
_PRODUCE_WEIGHTS = {
    product: (row["unit"], _reference(row["factor"])) for product, row in _produce["weights_g"].items()
}
_UNITS = frozenset(_measures["aliases"])
_BASE_UNITS = {"kg": ("g", Fraction(1000)), "l": ("ml", Fraction(1000))}
_ONE = Fraction(1)
del _measures, _produce


def normalize_ingredient_text(text: str) -> str:
    return " ".join(text.translate(_APOSTROPHES).split())


def canonical_product(text: str) -> str:
    text = normalize_ingredient_text(text).casefold()
    return _WORD.sub(lambda word: _PRODUCT_FORMS.get(word[0], word[0]), text)


def _check_overrides(
    values: Mapping[str, Reference], known: Mapping | None = None,
) -> dict[str, _Factor]:
    result = {}
    for name, value in values.items():
        if known is not None and name not in known:
            raise ValueError("Невідома одиниця, продукт або перехід")
        if not name or (known is None and canonical_product(name) != name):
            raise ValueError("Потрібна канонічна назва продукту")
        result[name] = _reference(value)
    return result


def _override_factors(
    measure_overrides: MeasureOverrides | None,
    produce_weight_overrides: Mapping[str, Reference] | None,
) -> tuple[dict[str, _Factor], dict[str, _Factor], dict[str, _Factor], dict[str, _Factor]]:
    overrides = {} if measure_overrides is None else measure_overrides
    if overrides.keys() - {"volumes_ml", "densities_g_ml", "transitions"}:
        raise ValueError("Невідома група перевизначень мір")
    return (
        _check_overrides(overrides.get("volumes_ml", {}), _VOLUMES),
        _check_overrides(overrides.get("densities_g_ml", {})),
        _check_overrides(overrides.get("transitions", {}), _TRANSITIONS),
        _check_overrides(produce_weight_overrides, _PRODUCE_WEIGHTS) if produce_weight_overrides else {},
    )


def validate_recipe_overrides(
    measure_overrides: MeasureOverrides | None,
    produce_weight_overrides: Mapping[str, Reference] | None,
) -> None:
    """Перевірити всі довідкові перевизначення перед атомарним записом."""
    _override_factors(measure_overrides, produce_weight_overrides)


type _Graph = dict[str, dict[str, _Factor]]


def _link(graph: _Graph, source: str, target: str, factor: _Factor) -> None:
    graph.setdefault(source, {})[target] = factor
    graph.setdefault(target, {})[source] = factor.inverse()


def _find_factor(graph: _Graph, source: str, target: str) -> tuple[_Factor | None, set[str]]:
    seen = {source}
    queue = deque([(source, _exact(_ONE))])
    while queue:
        unit, factor = queue.popleft()
        if unit == target:
            return factor, seen
        for following, edge in graph.get(unit, {}).items():
            if following not in seen:
                seen.add(following)
                queue.append((following, factor.multiply(edge)))
    return None, seen


def convert_quantity(
    quantity: Fraction | int | QuantityRange,
    source: str,
    target: str,
    *,
    product: str,
    measure_overrides: MeasureOverrides | None = None,
    produce_weight_overrides: Mapping[str, Reference] | None = None,
    actual: ActualMeasure | None = None,
) -> Conversion:
    """Перерахувати задану кількість; `bounds` — лише розкид довідкових коефіцієнтів."""
    if source not in _UNITS or target not in _UNITS:
        return Conversion(None, target, issue="incompatible_units")
    volumes, densities, transitions, weights = _override_factors(measure_overrides, produce_weight_overrides)
    source_base, source_scale = _BASE_UNITS.get(source, (source, _ONE))
    target_base, target_scale = _BASE_UNITS.get(target, (target, _ONE))
    scale = _exact(source_scale / target_scale)
    if source_base == target_base:
        return _converted(quantity, target, scale)

    graph: _Graph = {}
    if actual is not None:
        if actual.source not in _UNITS or actual.target not in _UNITS:
            raise ValueError("Невідома фактична одиниця")
        start, start_scale = _BASE_UNITS.get(actual.source, (actual.source, _ONE))
        end, end_scale = _BASE_UNITS.get(actual.target, (actual.target, _ONE))
        if start == end:
            raise ValueError("Фактичний вміст має поєднувати різні міри")
        _link(graph, start, end, _exact(_positive_fraction(actual.amount) * end_scale / start_scale))

    def link_reference(start: str, end: str, factor: _Factor) -> None:
        if end not in graph.get(start, {}):
            _link(graph, start, end, factor)

    product = canonical_product(product)
    for unit, factor in _VOLUMES.items():
        link_reference(unit, "ml", volumes.get(unit, factor))
    if (density := densities.get(product, _DENSITIES.get(product))) is not None:
        link_reference("ml", "g", density)
    if (entry := _PRODUCE_WEIGHTS.get(product)) is not None:
        unit, factor = entry
        link_reference(unit, "g", weights.get(product, factor))
    for name, (ingredient, start, end, factor) in _TRANSITIONS.items():
        if ingredient == product:
            link_reference(start, end, transitions.get(name, factor))

    factor, reachable = _find_factor(graph, source_base, target_base)
    if factor is not None:
        return _converted(quantity, target, factor.multiply(scale))
    if density is None:
        _, reverse = _find_factor(graph, target_base, source_base)
        if ("ml" in reachable and "g" in reverse) or ("g" in reachable and "ml" in reverse):
            return Conversion(None, target, issue="unknown_density")
    return Conversion(None, target, issue="incompatible_units")


def _converted(quantity: Fraction | int | QuantityRange, unit: str, factor: _Factor) -> Conversion:
    if isinstance(quantity, QuantityRange):
        lower, upper = quantity.minimum, quantity.maximum
        scaled = QuantityRange(lower * factor.estimate, upper * factor.estimate)
    else:
        lower = upper = quantity
        scaled = quantity * factor.estimate
    bounds = QuantityRange(lower * factor.minimum, upper * factor.maximum) if factor.minimum != factor.maximum else None
    return Conversion(scaled, unit, factor.approximate, bounds)
