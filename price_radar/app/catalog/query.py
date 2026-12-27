"""Локальний catalog_query v1. Адаптери надають один read-only знімок, без мережі."""

import json
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, localcontext
from hashlib import sha256
from math import isfinite
from typing import Literal, Protocol, TypedDict

from ..clock import Clock
from ..settings import InvalidSettings
from .query_sql import page_sql
from .taxonomy import Category, category_descendants

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,16384}")
_NUMBER = re.compile(r"[+-]?[0-9]{1,30}(?:\.[0-9]{1,20})?")
_MODES = ("catalog", "search", "deals", "recommendations")
_ORDERS = ("default", "priorities")
_DEALS = ("all", "good", "fake")
_STOCK = ("in_stock", "out_of_stock", "unknown")
_CRITERIA = ("price", "composition", "public", "experience")
_OPERATORS = {
    "boolean": ("eq",), "integer": ("eq", "gte", "lte"), "decimal": ("eq", "gte", "lte"),
    "enum": ("eq",), "enum_set": ("contains", "eq"), "text": ("eq",),
}

Mode = Literal["catalog", "search", "deals", "recommendations"]
Order = Literal["default", "priorities"]
Deal = Literal["all", "good", "fake"]
Stock = Literal["in_stock", "out_of_stock", "unknown"]
FieldKind = Literal["boolean", "integer", "decimal", "enum", "enum_set", "text"]
Operator = Literal["eq", "gte", "lte", "contains"]
FilterValue = bool | int | float | str | tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AttributeFilter:
    key: str
    op: Operator
    value: FilterValue


@dataclass(frozen=True, slots=True)
class CatalogQuery:
    version: Literal[1] = 1
    mode: Mode = "catalog"
    text: str = ""
    chain: str | None = None
    category: str | None = None
    filters: tuple[AttributeFilter, ...] = ()
    stock: Stock | None = None
    deal: Deal = "all"
    order: Order | None = None  # None → збережений порядок довіреного профілю або default
    show_hidden: bool = False
    include_archive: bool = False
    page_size: int = 24
    cursor: str | None = None


@dataclass(frozen=True, slots=True)
class CatalogField:
    """Активний опис D8. Категорія зберігає межу застосовності ознаки."""

    category: str
    key: str
    title: str
    kind: FieldKind
    operators: tuple[Operator, ...]
    choices: Mapping[str, str] = field(default_factory=dict)
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    step: Decimal | None = None
    unit: str | None = None
    basis: str | None = None
    max_length: int = 160

    def describe(self) -> dict:
        return {
            "key": self.key, "title": self.title, "category": self.category, "type": self.kind,
            "operators": [op for op in self.operators if op in _OPERATORS[self.kind]],
            "choices": dict(self.choices), "minimum": _decimal(self.minimum), "maximum": _decimal(self.maximum),
            "step": _decimal(self.step), "unit": self.unit, "basis": self.basis,
            "max_length": self.max_length if self.kind == "text" else None,
        }


@dataclass(frozen=True, slots=True)
class CatalogRevisions:
    """Змінювати відповідну ревізію в транзакції з даними, не за MAX(час)."""

    generation: int | str
    offers: int | str
    availability: int | str
    watch: int | str
    registry: int | str
    public_reviews: int | str
    archive: int | str
    policy: int | str
    profile: int | str = 0
    personal: int | str = 0


class CatalogConnection(Protocol):
    async def fetchrow(self, query: str, *args: object) -> Mapping: ...


@dataclass(frozen=True, slots=True)
class CatalogReadContext:
    """Порт PostgreSQL: уся побудова цього контексту і catalog_query — в одній
    repeatable-read read-only транзакції. `owner` походить лише з перевіреної межі
    catalog-trust; для /api/catalog без підтвердження він None.
    candidate_sql — статична owner-проєкція з контрактом у query_sql.py.
    `locations` — семантичний вибір (chain, store_id), не включає координат.
    """

    conn: CatalogConnection
    candidate_sql: str
    revisions: CatalogRevisions
    locations: tuple[tuple[str, str], ...]
    categories: Sequence[Category]
    fields: Sequence[CatalogField] = ()
    owner: str | None = None
    hidden: tuple[str, ...] = ()
    weights: Mapping[str, int] = field(default_factory=dict)
    order: Order = "default"
    source_args: tuple[object, ...] = ()


class CatalogCorePage(TypedDict):
    version: Literal[1]
    observed_at: str
    valid_until: str | None
    filter_context: str
    filter_descriptions: list[dict]
    total: int
    offer_total: int
    items: list[dict]
    next_cursor: str | None


class CatalogPage(CatalogCorePage):
    enabled: bool
    categories: list[dict]
    stores: list[dict]


class PageKey(TypedDict):
    family_at: str
    family_key: str
    position: int
    variant_key: str


def _dump(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _decimal(value: Decimal | None) -> str | None:
    if value is None:
        return None
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _printable(value: object, maximum: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= maximum and value.isprintable()


def parse_query(data: Mapping) -> CatalogQuery:
    """Розбирає публічні параметри. owner, ваги, SQL і ревізії не є параметрами."""
    if data.keys() - CatalogQuery.__dataclass_fields__.keys():
        raise InvalidSettings("unknown_catalog_parameter")
    raw = dict(data)
    filters = raw.pop("filters", [])
    if not isinstance(filters, list) or len(filters) > 32:
        raise InvalidSettings("invalid_catalog_filter", field="filters")
    entries = []
    for item in filters:
        if not isinstance(item, dict) or item.keys() != {"key", "op", "value"}:
            raise InvalidSettings("invalid_catalog_filter", field="filters")
        value = item["value"]
        if isinstance(value, list):
            if not 0 < len(value) <= 64 or any(not _printable(part, 64) for part in value):
                raise InvalidSettings("invalid_catalog_filter", field="filters")
            value = tuple(sorted(set(value)))
        entries.append(AttributeFilter(item["key"], item["op"], value))
    query = CatalogQuery(**raw, filters=tuple(entries))
    _validate_query(query)
    return query


def _validate_query(query: CatalogQuery) -> None:
    if type(query.version) is not int or query.version != 1:
        raise InvalidSettings("unsupported_catalog_version")
    if (query.mode not in _MODES or query.deal not in _DEALS or query.stock not in (*_STOCK, None)
            or query.order not in (*_ORDERS, None) or type(query.show_hidden) is not bool
            or type(query.include_archive) is not bool or type(query.page_size) is not int
            or not 1 <= query.page_size <= 100 or not isinstance(query.text, str)
            or query.text != "" and not _printable(query.text, 256)
            or any(key is not None and (not isinstance(key, str) or not _KEY.fullmatch(key))
                   for key in (query.chain, query.category))):
        raise InvalidSettings("invalid_catalog_query")
    if query.cursor is not None and (not isinstance(query.cursor, str) or not _CURSOR.fullmatch(query.cursor)):
        raise InvalidSettings("invalid_cursor")
    if len(query.filters) > 32:
        raise InvalidSettings("invalid_catalog_filter", field="filters")
    seen = set()
    for item in query.filters:
        if (not isinstance(item.key, str) or not _KEY.fullmatch(item.key)
                or item.op not in ("eq", "gte", "lte", "contains") or (item.key, item.op) in seen):
            raise InvalidSettings("invalid_catalog_filter", field="filters")
        value = item.value
        if type(value) is tuple:
            valid = 0 < len(value) <= 64 and all(_printable(part, 64) for part in value)
        elif type(value) is float:
            valid = isfinite(value)
        elif type(value) is int:
            valid = -10**30 < value < 10**30
        else:
            valid = type(value) is bool or _printable(value, 1024)
        if not valid:
            raise InvalidSettings("invalid_catalog_filter", field=item.key)
        seen.add((item.key, item.op))


def _filter_value(item: AttributeFilter, description: CatalogField) -> object:
    value, kind = item.value, description.kind
    if item.op not in description.operators or item.op not in _OPERATORS[kind]:
        raise InvalidSettings("invalid_catalog_operator", field=item.key)
    if kind == "boolean" and type(value) is bool:
        return value
    if kind == "enum" and isinstance(value, str) and value in description.choices:
        return value
    if kind == "enum_set" and isinstance(value, tuple) and all(part in description.choices for part in value):
        return sorted(set(value))
    if kind == "text" and _printable(value, description.max_length):
        return value
    if kind in ("integer", "decimal") and type(value) is not bool:
        try:
            if type(value) is float:
                number = Decimal(str(value))
                number = number if _NUMBER.fullmatch(format(number, "f")) else None
            elif type(value) in (str, int) and _NUMBER.fullmatch(str(value)):
                number = Decimal(value)
            else:
                number = None
            with localcontext() as context:
                context.prec = 52  # 30 цілих + 20 дробових цифр і запас для різниці.
                if (number is not None and (kind != "integer" or number == number.to_integral_value())
                        and (description.minimum is None or number >= description.minimum)
                        and (description.maximum is None or number <= description.maximum)
                        and (description.step is None or (number - (description.minimum or 0)) % description.step == 0)):
                    return _decimal(Decimal(0) if not number else number)
        except InvalidOperation:
            pass
    raise InvalidSettings("invalid_catalog_filter_value", field=item.key)


def validate_filters(query: CatalogQuery, snapshot: CatalogReadContext) -> tuple[list[dict], list[dict]]:
    parents = {category.key: category.parent for category in snapshot.categories}
    category = query.category
    ancestry = set()
    if category is not None and category not in parents:
        raise InvalidSettings("unknown_catalog_category", field="category")
    while category is not None and category not in ancestry:
        ancestry.add(category)
        category = parents[category]
    descriptions = {item.key: item for item in snapshot.fields if item.category in ancestry and item.operators}
    filters = []
    for item in sorted(query.filters, key=lambda entry: (entry.key, entry.op)):
        description = descriptions.get(item.key)
        if description is None:
            raise InvalidSettings("unknown_catalog_filter", field=item.key)
        filters.append({"key": item.key, "op": item.op, "type": description.kind,
                        "value": _filter_value(item, description)})
    return filters, [item.describe() for _, item in sorted(descriptions.items())]


def _requested_context(query: CatalogQuery, snapshot: CatalogReadContext) -> str:
    revisions = snapshot.revisions
    personal = snapshot.owner is not None
    body = (
        "catalog_query", query.version, query.mode, query.text.strip(), query.chain, query.category,
        sorted((item.key, item.op, sorted(set(item.value)) if isinstance(item.value, tuple) else item.value)
               for item in query.filters),
        query.stock, query.deal, query.order, query.show_hidden, query.include_archive, query.page_size,
        sorted(set(snapshot.locations)), revisions.generation, revisions.offers, revisions.availability,
        revisions.watch, revisions.registry, revisions.public_reviews, revisions.archive, revisions.policy,
        (snapshot.owner, revisions.profile, revisions.personal) if personal else None,
    )
    return sha256(_dump(body).encode()).hexdigest()


def _timestamp(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    if value.utcoffset() is None:
        raise ValueError
    return value.astimezone(UTC)


def _decode(token: str, context: str, now: datetime) -> tuple:
    try:
        version, saved_context, deadline, family_at, family_key, position, variant_key = json.loads(
            urlsafe_b64decode(token + "=" * (-len(token) % 4)))
        if (type(version) is not int or version != 1 or not isinstance(saved_context, str)
                or not _printable(family_key, 1024) or not _printable(variant_key, 1024)
                or type(position) is not int or not 0 < position < 2**63):
            raise ValueError
        deadline = _timestamp(deadline) if deadline is not None else None
        family_at = _timestamp(family_at)
    except (TypeError, ValueError, RecursionError, OverflowError):
        raise InvalidSettings("invalid_cursor") from None
    if saved_context != context or deadline is not None and now >= deadline:
        raise InvalidSettings("selection_changed", status=409)
    return family_at, family_key, position, variant_key


def _encode(context: str, deadline: str | None, key: PageKey) -> str:
    return urlsafe_b64encode(_dump((1, context, deadline, key["family_at"], key["family_key"],
                                   key["position"], key["variant_key"])).encode()).decode().rstrip("=")


async def catalog_query(
    query: CatalogQuery, snapshot: CatalogReadContext, clock: Clock, *, now: datetime | None = None,
) -> CatalogCorePage:
    """Одна обмежена відповідь. Жодного фільтра, дедупу чи ранжування після LIMIT."""
    _validate_query(query)
    now = (clock.now() if now is None else now).astimezone(UTC)
    context = _requested_context(query, snapshot)
    after = _decode(query.cursor, context, now) if query.cursor else (None, None, None, None)
    filters, descriptions = validate_filters(query, snapshot)
    params = {
        "locations": sorted(set(snapshot.locations)), "mode": query.mode, "text": query.text.strip(),
        "chain": query.chain, "category": sorted(category_descendants(snapshot.categories, (query.category,)))
        if query.category else None, "filters": filters, "stock": query.stock, "deal": query.deal,
        "include_archive": query.include_archive, "page_size": query.page_size,
        "hidden": sorted(category_descendants(snapshot.categories, snapshot.hidden))
        if snapshot.owner is not None and not query.show_hidden else [],
        "weights": {name: snapshot.weights.get(name, 0) if snapshot.weights else 25 for name in _CRITERIA}
        if (snapshot.owner is not None and (query.order or snapshot.order) == "priorities") else {},
    }
    sql = page_sql(snapshot.candidate_sql, priorities=any(params["weights"].values()))
    row = await snapshot.conn.fetchrow(sql, now, _dump(params), *after, snapshot.owner, *snapshot.source_args)
    items = row["items"]
    if isinstance(items, str):
        items = json.loads(items)
    deadline = row["valid_until"]
    valid_until = deadline.astimezone(UTC).isoformat() if deadline is not None else None
    next_cursor = _encode(context, valid_until, items[-1]["page_key"]) if row["more"] else None
    for item in items:
        del item["page_key"]
    return {"version": 1, "observed_at": now.isoformat(), "valid_until": valid_until, "filter_context": context,
            "filter_descriptions": descriptions, "total": row["total"], "offer_total": row["offer_total"], "items": items, "next_cursor": next_cursor}
