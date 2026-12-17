"""Збережені цілі ціни: перевірка визначення й внутрішній API."""

import json
import re
from collections.abc import Iterable
from decimal import Decimal
from typing import TYPE_CHECKING
from uuid import UUID

from aiohttp import web

if TYPE_CHECKING:
    from .db import Database


MAX_TARGETS = 100
MAX_STORES = 6
MAX_ITEMS = 30
PRICE_TARGETS_KEY = "price_targets_enabled"
UNITS = frozenset(("kg", "l", "pcs"))
LIST_UNITS = UNITS | {"pack"}
_POSITIVE_INTEGER = re.compile(r"[1-9][0-9]{0,18}")
_CURRENCY = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,2})?")
_QUANTITY = re.compile(r"[0-9]{1,6}(?:\.[0-9]{1,3})?")
_STORE_PART = re.compile(r"[A-Za-z0-9_-]{1,128}")
_MAX_BIGINT = (1 << 63) - 1
_NO_CACHE = {"Cache-Control": "no-store"}


class InvalidPriceTarget(ValueError):
    def __init__(self, code: str, status: int = 400, **details) -> None:
        super().__init__(code)
        self.status = status
        self.details = details


def _positive_integer(value: object, code: str) -> int:
    if type(value) is not int or not 0 < value <= _MAX_BIGINT:
        raise InvalidPriceTarget(code)
    return value


def _decimal(value: object, pattern: re.Pattern, code: str) -> Decimal:
    if not isinstance(value, str) or not pattern.fullmatch(value) or not (number := Decimal(value)):
        raise InvalidPriceTarget(code)
    return number


def _unit(value: object, choices: frozenset[str]) -> str:
    if not isinstance(value, str) or value not in choices:
        raise InvalidPriceTarget("invalid_unit")
    return value


def _item(row: object, *, amount: bool) -> dict:
    fields = {"watch_id", "unit", "amount"} if amount else {"watch_id", "unit"}
    if not isinstance(row, dict) or row.keys() != fields:
        raise InvalidPriceTarget("invalid_item")
    result = {"watch_id": _positive_integer(row["watch_id"], "invalid_watch_id"),
              "unit": _unit(row["unit"], LIST_UNITS if amount else UNITS)}
    if amount:
        number = _decimal(row["amount"], _QUANTITY, "invalid_amount")
        if result["unit"] in {"pack", "pcs"} and number != number.to_integral_value():
            raise InvalidPriceTarget("invalid_amount")
        result["amount"] = format(number.normalize(), "f")
    return result


def store_keys(stores: Iterable[dict]) -> set[tuple[str, str]]:
    return {(store["chain"], store["store_id"]) for store in stores}


def target_items(definition: dict) -> Iterable[dict]:
    return (definition,) if definition["kind"] == "unit" else definition["items"]


def parse_target(data: object, *, replace: bool) -> tuple[dict, int | None]:
    fields = {"name", "enabled", "kind", "threshold_uah", "stores"}
    if replace:
        fields.add("revision")
    if not isinstance(data, dict) or data.get("kind") not in ("unit", "list"):
        raise InvalidPriceTarget("invalid_kind")
    kind = data["kind"]
    if data.keys() != fields | ({"watch_id", "unit"} if kind == "unit" else {"items"}):
        raise InvalidPriceTarget("invalid_fields")
    if not isinstance(name := data["name"], str) or not 1 <= len(name := name.strip()) <= 100 or not name.isprintable():
        raise InvalidPriceTarget("invalid_name")
    if type(enabled := data["enabled"]) is not bool:
        raise InvalidPriceTarget("invalid_enabled")
    threshold_cents = int(_decimal(data["threshold_uah"], _CURRENCY, "invalid_threshold") * 100)
    if not isinstance(stores := data["stores"], list) or not 1 <= len(stores) <= MAX_STORES:
        raise InvalidPriceTarget("invalid_store_count", limit=MAX_STORES)
    for store in stores:
        if (not isinstance(store, dict) or store.keys() != {"chain", "store_id"}
                or any(not isinstance(part, str) or not _STORE_PART.fullmatch(part) for part in store.values())):
            raise InvalidPriceTarget("invalid_store")
    if len(store_keys(stores)) != len(stores):
        raise InvalidPriceTarget("duplicate_store")
    definition = {"kind": kind, "stores": stores}
    if kind == "unit":
        definition.update(_item({key: data[key] for key in ("watch_id", "unit")}, amount=False))
    else:
        if not isinstance(items := data["items"], list) or not 1 <= len(items) <= MAX_ITEMS:
            raise InvalidPriceTarget("invalid_item_count", limit=MAX_ITEMS)
        parsed = [_item(item, amount=True) for item in items]
        if len({item["watch_id"] for item in parsed}) != len(parsed):
            raise InvalidPriceTarget("duplicate_watch")
        definition["items"] = parsed
    return {"name": name, "enabled": enabled, "threshold_cents": threshold_cents, "definition": definition}, (
        _positive_integer(data["revision"], "invalid_revision") if replace else None
    )


def _item_scope(definition: dict) -> set[tuple]:
    return {(item["watch_id"], item["unit"], item.get("amount")) for item in target_items(definition)}


def comparable(previous, current) -> bool:
    old, new = previous["definition"], current["definition"]
    return (previous["enabled"] == current["enabled"] and previous["threshold_cents"] == current["threshold_cents"]
            and old["kind"] == new["kind"] and store_keys(old["stores"]) == store_keys(new["stores"])
            and _item_scope(old) == _item_scope(new))


def target_issues(definition: dict, watches: dict[int, str | None], stores: set[tuple[str, str]]) -> Iterable[dict]:
    for item in target_items(definition):
        watch_id = item["watch_id"]
        if watch_id not in watches:
            yield {"code": "watch_unavailable", "watch_id": watch_id}
        elif watches[watch_id] is not None and item["unit"] not in ("pack", watches[watch_id]):
            yield {"code": "incompatible_unit", "watch_id": watch_id}
    for store in definition["stores"]:
        if (store["chain"], store["store_id"]) not in stores:
            yield {"code": "store_unavailable", **store}


def target_payload(row, watches: dict[int, str | None], stores: set[tuple[str, str]]) -> dict:
    whole, cents = divmod(row["threshold_cents"], 100)
    return {"id": str(row["id"]), "revision": row["revision"], "epoch": row["epoch"], "name": row["name"],
            "enabled": row["enabled"], "threshold_uah": f"{whole}.{cents:02}", **row["definition"],
            "issue": next(target_issues(row["definition"], watches, stores), {"code": "insufficient_coverage"})}


def _unique_object(pairs: list[tuple[str, object]]) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise InvalidPriceTarget("duplicate_field")
    return result


def _reply(payload, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status, headers=_NO_CACHE)


class PriceTargetsApi:
    def __init__(self, database: "Database") -> None:
        self._database = database

    async def get(self, request: web.Request) -> web.Response:
        if not request.query:
            return _reply(await self._database.price_targets())
        if list(request.query.items()) != [("projection", "candidates")]:
            return _reply({"error": "invalid_projection"}, 400)
        return _reply(await self._database.price_targets(candidates=True))

    async def mutate(self, request: web.Request) -> web.Response:
        method = request.method
        try:
            target_id = None
            if "id" in request.match_info:
                try:
                    target_id = UUID(request.match_info["id"])
                except ValueError as exc:
                    raise InvalidPriceTarget("not_found", 404) from exc
            if method == "DELETE":
                values = request.query.getall("revision", [])
                if (len(values) != 1 or not _POSITIVE_INTEGER.fullmatch(values[0])
                        or int(values[0]) > _MAX_BIGINT or set(request.query) != {"revision"}):
                    raise InvalidPriceTarget("invalid_revision")
                await self._database.mutate_price_target(target_id, int(values[0]), None)
                return web.Response(status=204, headers=_NO_CACHE)
            try:
                data = await request.json(loads=lambda body: json.loads(body, object_pairs_hook=_unique_object))
            except (json.JSONDecodeError, UnicodeError, RecursionError) as exc:
                raise InvalidPriceTarget("invalid_json") from exc
            definition, revision = parse_target(data, replace=method == "PUT")
            result = await self._database.mutate_price_target(target_id, revision, definition)
        except InvalidPriceTarget as exc:
            return _reply({"error": str(exc), **exc.details}, exc.status)
        return _reply(result, 201 if method == "POST" else 200)
