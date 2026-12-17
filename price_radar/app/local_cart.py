"""Локальна чернетка закупівлі: точні кількості без ціни чи зовнішніх дій."""

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, ClassVar, Literal
from uuid import UUID, uuid4

from .needs import NeedQuery
from .recipe_measures import UNIT_ALIASES
from .settings import InvalidSettings

if TYPE_CHECKING:
    from .db import Database
    from .discovery import Discovery
    from .product_search import ProductSearch

SkuUnit = Literal["piece", "pack", "kg"]
_NEED_UNITS = frozenset(UNIT_ALIASES.values())
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")


@dataclass(frozen=True, slots=True)
class CartNeed:
    id: str
    query: NeedQuery
    quantity: Decimal
    unit: str
    kind: ClassVar[Literal["need"]] = "need"


@dataclass(frozen=True, slots=True)
class CartSku:
    id: str
    chain: str
    store_id: str
    product_key: str
    title: str
    quantity: Decimal
    unit: SkuUnit
    kind: ClassVar[Literal["sku"]] = "sku"


@dataclass(frozen=True, slots=True)
class CartSnapshot:
    cart_revision: int
    lines: tuple[CartNeed | CartSku, ...]


@dataclass(frozen=True, slots=True)
class CartSkuRequest:
    chain: str
    store_id: str
    product_key: str
    quantity: Decimal
    unit: SkuUnit
    search_token: str | None


@dataclass(frozen=True, slots=True)
class CartSearchEvidence:
    title: str
    unit: SkuUnit
    seen_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class CartEdit:
    line_id: UUID
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class CartMutation:
    id: UUID
    revision: int
    change: CartNeed | CartSkuRequest | CartEdit | UUID
    fingerprint: bytes


def _uuid(value: object) -> UUID:
    if isinstance(value, str) and len(value) == 36:
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if str(parsed) == value:
                return parsed
    raise InvalidSettings("invalid_cart_mutation")


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not 1 <= len(value) <= limit or not value.isprintable() or not value.strip():
        raise InvalidSettings("invalid_cart_mutation")
    return value


def _quantity(value: object) -> Decimal:
    if not isinstance(value, str) or len(value) > 64 or not _DECIMAL.fullmatch(value):
        raise InvalidSettings("invalid_cart_quantity")
    amount = Decimal(value)
    if amount <= 0:
        raise InvalidSettings("invalid_cart_quantity")
    return amount


def require_cart_quantity(quantity: Decimal, unit: str) -> None:
    if unit in ("piece", "pack") and quantity != quantity.to_integral_value():
        raise InvalidSettings("invalid_cart_quantity")


def _parse(body: dict) -> CartMutation:
    common = {"mutation_id", "expected_revision", "action"}
    identifier = _uuid(body.get("mutation_id"))
    revision = body.get("expected_revision")
    if type(revision) is not int or not 0 <= revision < 2**63:
        raise InvalidSettings("invalid_cart_mutation")
    action = body.get("action")
    change: CartNeed | CartSkuRequest | CartEdit | UUID
    if action == "add" and body.get("kind") == "need" and body.keys() == common | {"kind", "query", "quantity", "unit"}:
        query = NeedQuery(_text(body["query"], 150))
        unit = body["unit"]
        if not query.normalized or not isinstance(unit, str) or unit not in _NEED_UNITS:
            raise InvalidSettings("invalid_cart_need")
        change = CartNeed(str(uuid4()), query, _quantity(body["quantity"]), unit)
    elif action == "add" and body.get("kind") == "sku":
        expected = common | {"kind", "chain", "store_id", "product_key", "quantity", "unit"}
        if body.keys() != expected and body.keys() != expected | {"search_token"}:
            raise InvalidSettings("invalid_cart_mutation")
        token = _text(body["search_token"], 32) if "search_token" in body else None
        chain, store_id, product_key = (_text(body[key], 256) for key in ("chain", "store_id", "product_key"))
        prefix = f"{chain}:"
        if not product_key.startswith(prefix) or len(product_key) == len(prefix):
            raise InvalidSettings("invalid_cart_product")
        unit = body["unit"]
        if unit not in ("piece", "pack", "kg"):
            raise InvalidSettings("invalid_cart_product")
        change = CartSkuRequest(chain, store_id, product_key, _quantity(body["quantity"]), unit, token)
    elif action == "update" and body.keys() == common | {"line_id", "quantity"}:
        change = CartEdit(_uuid(body["line_id"]), _quantity(body["quantity"]))
    elif action == "remove" and body.keys() == common | {"line_id"}:
        change = _uuid(body["line_id"])
    else:
        raise InvalidSettings("invalid_cart_mutation")
    fingerprint = hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).digest()
    return CartMutation(identifier, revision, change, fingerprint)


def _amount_text(quantity: Decimal) -> str:
    text = format(quantity, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


class LocalCart:
    def __init__(self, database: "Database", discovery: "Discovery", search: "ProductSearch | None") -> None:
        self._db = database
        self._policy = discovery.policy
        self._scopes = {chain: provider.price_scope for chain, provider in discovery.registry.items()}
        self._search = search.cart_evidence if search is not None else None

    async def respond(self, body: dict | None) -> tuple[dict, int]:
        mutation = _parse(body) if body is not None else None
        snapshot, available, status = await self._db.local_cart_view(self._policy, self._scopes, mutation, self._search)
        lines = []
        for line in snapshot.lines:
            row = {"id": line.id, "kind": line.kind, "quantity": _amount_text(line.quantity), "unit": line.unit}
            if isinstance(line, CartNeed):
                row.update(query=line.query.title, title=line.query.title)
            else:
                row.update(chain=line.chain, store_id=line.store_id, product_key=line.product_key,
                           title=line.title, available=line.id in available)
            lines.append(row)
        return {"cart_revision": snapshot.cart_revision, "lines": lines}, status
