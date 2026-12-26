"""Декларативні контракти D8; з БД не виконується довільний код."""

import re
from decimal import Decimal, InvalidOperation

from .catalog.taxonomy import Category
from .settings import InvalidSettings

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
_LOCALE = re.compile(r"[a-z]{2,3}(?:-[A-Z]{2})?")
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]+)?)(?:[eE][+-]?[0-9]+)?")
_FILTERS = {
    "boolean": {"equals"}, "integer": {"equals", "range"}, "decimal": {"equals", "range"},
    "enum": {"equals"}, "enum_set": {"contains"}, "text": {"equals", "contains"},
}


def label(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and value.isprintable()


def _key(value: object) -> bool:
    return isinstance(value, str) and _KEY.fullmatch(value) is not None


def categories(value: object) -> tuple[Category, ...]:
    if not isinstance(value, list) or not value:
        raise InvalidSettings("invalid_catalog_categories")
    parents = {}
    for node in value:
        if not isinstance(node, dict) or node.keys() != {"key", "title", "parent"}:
            raise InvalidSettings("invalid_catalog_category")
        key, parent = node["key"], node["parent"]
        if not _key(key) or not label(node["title"], 160) or parent is not None and not _key(parent):
            raise InvalidSettings("invalid_catalog_category")
        if key in parents:
            raise InvalidSettings("duplicate_catalog_category", field=key)
        parents[key] = parent
    resolved = set()
    for key in parents:
        path = set()
        while key is not None and key not in resolved:
            if key in path or key not in parents:
                raise InvalidSettings("invalid_category_parent", field=key)
            path.add(key)
            key = parents[key]
        resolved.update(path)
    return tuple(Category(**node) for node in value)


def _labels(value: object) -> dict:
    if not isinstance(value, dict) or any(not _LOCALE.fullmatch(key) or not label(title, 160)
                                          for key, title in value.items()):
        raise InvalidSettings("invalid_catalog_labels")
    return value


def _number(kind: str, value: object) -> Decimal:
    if kind == "integer":
        if type(value) is not int or abs(value) >= 10**100:
            raise ValueError
        return Decimal(value)
    if type(value) not in (str, int, float, Decimal):
        raise ValueError
    raw = str(value)
    if len(raw) > 128 or not _NUMBER.fullmatch(raw):
        raise ValueError
    try:
        number = Decimal(raw)
    except InvalidOperation:
        raise ValueError from None
    if abs(number.adjusted()) > 100 or abs(number.as_tuple().exponent) > 100:
        raise ValueError
    return number


def json_number(kind: str, value: Decimal | None) -> int | str | None:
    if value is None:
        return None
    return int(value) if kind == "integer" else str(value)


def typed_value(field: dict, value: object) -> Decimal | bool | str | frozenset[str]:
    """Normalize a value for a validated descriptor; raise ValueError on mismatch."""
    kind = field["kind"]
    if kind in ("integer", "decimal"):
        value = _number(kind, value)
        minimum, maximum = field["minimum"], field["maximum"]
        if minimum is not None and value < minimum or maximum is not None and value > maximum:
            raise ValueError
    elif kind == "boolean":
        if type(value) is not bool:
            raise ValueError
    elif kind == "text":
        if not label(value, 2000):
            raise ValueError
    elif kind == "enum":
        if not isinstance(value, str) or value not in field["values"]:
            raise ValueError
    elif kind == "enum_set":
        if not isinstance(value, list) or any(not isinstance(key, str) or key not in field["values"] for key in value):
            raise ValueError
        values = frozenset(value)
        if len(value) != len(values):
            raise ValueError
        value = values
    else:
        raise ValueError
    return value


_HANDLERS = {"typed": typed_value}
_FIELD_REQUIRED = {"key", "category", "title", "kind"}
_FIELD_OPTIONAL = {"labels", "unit", "basis", "multiple", "minimum", "maximum", "filters", "matching_role", "handler", "values"}


def fields(value: object, tree: tuple[Category, ...]) -> dict[str, dict]:
    if not isinstance(value, list):
        raise InvalidSettings("invalid_catalog_fields")
    known = {node.key for node in tree}
    result = {}
    for field in value:
        if (not isinstance(field, dict) or not _FIELD_REQUIRED <= field.keys()
                or field.keys() - _FIELD_REQUIRED - _FIELD_OPTIONAL):
            raise InvalidSettings("invalid_catalog_field")
        key, category, kind = field["key"], field["category"], field["kind"]
        if (not _key(key) or not _key(category) or category not in known
                or not label(field["title"], 160) or not isinstance(kind, str) or kind not in _FILTERS):
            raise InvalidSettings("invalid_catalog_field")
        if key in result:
            raise InvalidSettings("duplicate_catalog_field", field=key)
        handler = field.get("handler", "typed")
        if not isinstance(handler, str) or handler not in _HANDLERS:
            raise InvalidSettings("unknown_catalog_handler", field=key)
        unit, basis, multiple = field.get("unit"), field.get("basis"), field.get("multiple", kind == "enum_set")
        numeric = kind in ("integer", "decimal")
        if ((unit is not None and (not numeric or not _key(unit)))
                or (basis is not None and (not numeric or not _key(basis))) or multiple is not (kind == "enum_set")):
            raise InvalidSettings("invalid_catalog_measurement", field=key)
        minimum, maximum = field.get("minimum"), field.get("maximum")
        try:
            if not numeric and (minimum is not None or maximum is not None):
                raise ValueError
            minimum = _number(kind, minimum) if minimum is not None else None
            maximum = _number(kind, maximum) if maximum is not None else None
            if minimum is not None and maximum is not None and minimum > maximum:
                raise ValueError
        except ValueError:
            raise InvalidSettings("invalid_catalog_bounds", field=key) from None
        filters = field.get("filters", [])
        if (not isinstance(filters, list) or any(not isinstance(op, str) or op not in _FILTERS[kind] for op in filters)
                or len(set(filters)) != len(filters)):
            raise InvalidSettings("invalid_catalog_filters", field=key)
        matching_role = field.get("matching_role", "none")
        if matching_role not in ("none", "essential"):
            raise InvalidSettings("invalid_catalog_matching_role", field=key)
        raw_options = field.get("values", [])
        if not isinstance(raw_options, list) or bool(raw_options) != (kind in ("enum", "enum_set")):
            raise InvalidSettings("invalid_catalog_values", field=key)
        options = {}
        for option in raw_options:
            if (not isinstance(option, dict) or option.keys() not in ({"key", "title"}, {"key", "title", "labels"})
                    or not _key(option["key"]) or not label(option["title"], 160)):
                raise InvalidSettings("invalid_catalog_value", field=key)
            option_key = option["key"]
            if option_key in options:
                raise InvalidSettings("duplicate_catalog_value", field=key)
            options[option_key] = {"title": option["title"], "labels": _labels(option.get("labels", {}))}
        result[key] = {"category": category, "title": field["title"], "kind": kind, "unit": unit, "basis": basis,
                       "multiple": multiple, "minimum": minimum, "maximum": maximum, "filters": sorted(filters),
                       "matching_role": matching_role, "handler": handler, "values": options,
                       "labels": _labels(field.get("labels", {}))}
    return result


def _test_filter(field: dict, operation: str, operand: object, value) -> bool:
    kind = field["kind"]
    if operation == "range":
        if not isinstance(operand, dict) or not operand or operand.keys() - {"min", "max"}:
            raise ValueError
        minimum = _number(kind, operand["min"]) if "min" in operand else None
        maximum = _number(kind, operand["max"]) if "max" in operand else None
        if minimum is not None and maximum is not None and minimum > maximum:
            raise ValueError
        return value is not None and (minimum is None or minimum <= value) and (maximum is None or value <= maximum)
    if operation == "contains" and kind == "enum_set":
        if not isinstance(operand, str) or operand not in field["values"]:
            raise ValueError
        return value is not None and operand in value
    operand = (_number(kind, operand) if kind in ("integer", "decimal")
               else _HANDLERS[field["handler"]](field, operand))
    return value is not None and (operand in value if operation == "contains" else operand == value)


def example_results(examples: list, tree: tuple[Category, ...], descriptors: dict) -> list[dict]:
    parents = {node.key: node.parent for node in tree}
    results = []
    for index, example in enumerate(examples):
        if (not isinstance(example, dict) or example.keys() != {"category", "values", "filters", "matches"}
                or not _key(example["category"]) or example["category"] not in parents
                or not isinstance(example["values"], dict) or not isinstance(example["filters"], list)
                or type(example["matches"]) is not bool):
            raise InvalidSettings("invalid_catalog_example", field=str(index))
        ancestry = set()
        category = example["category"]
        while category is not None:
            ancestry.add(category)
            category = parents[category]
        values = {}
        try:
            for key, value in example["values"].items():
                field = descriptors.get(key)
                if field is None or field["category"] not in ancestry:
                    raise ValueError
                values[key] = _HANDLERS[field["handler"]](field, value)
        except ValueError:
            results.append({"index": index, "error": "invalid_catalog_example_value"})
            continue
        matches = True
        try:
            for criterion in example["filters"]:
                if (not isinstance(criterion, dict) or criterion.keys() != {"field", "operator", "value"}
                        or not _key(criterion["field"])):
                    raise ValueError
                field = descriptors.get(criterion["field"])
                if field is None or field["category"] not in ancestry or criterion["operator"] not in field["filters"]:
                    raise ValueError
                satisfied = _test_filter(field, criterion["operator"], criterion["value"], values.get(criterion["field"]))
                matches = matches and satisfied
        except ValueError:
            results.append({"index": index, "error": "invalid_catalog_example_filter"})
            continue
        results.append({"index": index, "matches": matches, "passed": matches is example["matches"]})
    return results
