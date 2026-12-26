"""Вхідні дані порівняння; приватні поля живуть тільки протягом запиту."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal

from ..settings import InvalidSettings
from .basket import CheckoutContext, ManualDelivery

MAX_LINES = 64
_AMOUNT = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_INSTANT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)")
_MANUAL = re.compile(r"v1\.[a-f0-9]{64}")
_QUOTE = re.compile(r"quote\.v1\.[a-f0-9]{64}")
_PLACE = re.compile(r"[^\W\d_]+(?:[ '\u2019\u02bc-][^\W\d_]+)*", re.UNICODE)
_ADDRESS = re.compile(r"(?:^| )(?:вул(?:иця)?|провулок|проспект|буд(?:инок)?|кв(?:артира)?"
                      r"|street|avenue|apartment|apt)(?: |$)", re.I)


def invalid() -> InvalidSettings:
    return InvalidSettings("invalid_online_basket")


def text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit or not value.isprintable() or not value.strip():
        raise invalid()
    return value


def amount(value: object) -> Decimal:
    if not isinstance(value, str) or len(value) > 64 or not _AMOUNT.fullmatch(value) or not (result := Decimal(value)):
        raise invalid()
    return result


def cents(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 10**12:
        raise invalid()
    return value


def instant(value: object) -> datetime:
    if isinstance(value, str) and _INSTANT.fullmatch(value):
        try:
            return datetime.fromisoformat(value).astimezone(UTC)
        except ValueError:
            pass
    raise invalid()


def optional_instant(value: object) -> datetime | None:
    return None if value is None else instant(value)


def _array(value: object) -> list:
    if not isinstance(value, list) or len(value) > MAX_LINES:
        raise invalid()
    return value


def _record(value: object, keys: set[str], extra: set[str] | frozenset[str] = frozenset()) -> dict:
    if not isinstance(value, dict) or not keys <= value.keys() <= keys | extra:
        raise invalid()
    return value


@dataclass(frozen=True, slots=True)
class ProductRef:
    chain: str
    store_id: str
    key: str
    token: str | None = None

    @property
    def location(self) -> tuple[str, str, str]:
        return self.chain, self.store_id, self.key

    @classmethod
    def parse(cls, value: object) -> "ProductRef":
        data = _record(value, {"chain", "store_id", "product_key"}, {"search_token"})
        chain, store, key = (text(data[name], 256) for name in ("chain", "store_id", "product_key"))
        token = data.get("search_token")
        if (not key.startswith(chain + ":") or len(key) == len(chain) + 1
                or ("search_token" in data and (not isinstance(token, str) or not _TOKEN.fullmatch(token)))):
            raise invalid()
        return cls(chain, store, key, token)


@dataclass(frozen=True, slots=True)
class OnlineMatch:
    item: str
    key: str
    observed_at: datetime
    stock: Decimal | None = None
    valid_until: datetime | None = None

    @classmethod
    def parse(cls, value: object) -> "OnlineMatch":
        facts = {"stock_qty", "new", "complete", "valid_until"}
        data = _record(value, {"item_id", "product_key", "observed_at"}, facts)
        args = text(data["item_id"], 36), text(data["product_key"], 2700), instant(data["observed_at"])
        if not data.keys() & facts:
            return cls(*args)
        if not facts <= data.keys() or data["new"] is not True or data["complete"] is not True:
            raise invalid()
        return cls(*args, amount(data["stock_qty"]), instant(data["valid_until"]))


@dataclass(frozen=True, slots=True)
class CheckoutQuote:
    binding: str
    fee_cents: int
    delivery_cents: int | None
    receives_at: datetime | None
    valid_until: datetime

    @classmethod
    def parse(cls, value: object) -> "CheckoutQuote":
        data = _record(value, {"binding", "fee_cents", "delivery_cents", "receives_at", "valid_until"})
        binding = text(data["binding"], 73)
        if not _QUOTE.fullmatch(binding):
            raise invalid()
        delivery = data["delivery_cents"]
        return cls(binding, cents(data["fee_cents"]), None if delivery is None else cents(delivery),
                   optional_instant(data["receives_at"]), instant(data["valid_until"]))


@dataclass(frozen=True, slots=True)
class BasketRequest:
    revision: int | None
    product: ProductRef | None
    quantity: Decimal | None
    checkout: CheckoutContext | None
    receive_by: datetime | None
    manual: ManualDelivery | None
    matches: dict[str, ProductRef]
    online_matches: dict[tuple[str, str], OnlineMatch]
    quotes: dict[str, CheckoutQuote]

    @classmethod
    def parse(cls, data: dict) -> "BasketRequest":
        cart_mode = "cart_revision" in data
        base = {"cart_revision"} if cart_mode else {"product", "quantity"}
        _record(data, base | {"checkout", "receive_by"},
                {"manual_delivery", "online_matches", "checkout_quotes"} | ({"matches"} if cart_mode else set()))
        revision = data.get("cart_revision")
        if cart_mode and (type(revision) is not int or not 0 <= revision < 2**63):
            raise invalid()
        checkout = manual = None
        if data["checkout"] is not None:
            context = _record(data["checkout"], {"destination", "method", "payment"})
            method, payment = context["method"], context["payment"]
            place = " ".join(text(context["destination"], 100).split())
            if (method not in ("branch", "locker", "courier", "pickup") or payment not in ("prepaid", "cod")
                    or not _PLACE.fullmatch(place) or _ADDRESS.search(place)):
                raise invalid()
            checkout = CheckoutContext(place, method, payment)
        if "manual_delivery" in data:
            fields = _record(data["manual_delivery"], {"binding", "cents", "valid_until"})
            binding = text(fields["binding"], 67)
            if checkout is None or not _MANUAL.fullmatch(binding):
                raise invalid()
            manual = ManualDelivery(binding, cents(fields["cents"]), instant(fields["valid_until"]))
        matches = {}
        for raw in _array(data.get("matches", [])):
            match = _record(raw, {"item_id", "product"})
            item = text(match["item_id"], 36)
            if item in matches:
                raise invalid()
            matches[item] = ProductRef.parse(match["product"])
        online = {}
        for raw in _array(data.get("online_matches", [])):
            decision = OnlineMatch.parse(raw)
            key = decision.item, decision.key
            if key in online:
                raise invalid()
            online[key] = decision
        quotes = {}
        for raw in _array(data.get("checkout_quotes", [])):
            quote = CheckoutQuote.parse(raw)
            if checkout is None or quote.binding in quotes:
                raise invalid()
            quotes[quote.binding] = quote
        return cls(revision, None if cart_mode else ProductRef.parse(data["product"]),
                   None if cart_mode else amount(data["quantity"]), checkout, optional_instant(data["receive_by"]),
                   manual, matches, online, quotes)
