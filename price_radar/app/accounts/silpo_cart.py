"""Кошик самовивозу Сільпо: лише дозволені операції до оформлення."""

from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal
from math import isfinite
from urllib.parse import urlsplit

from ..clock import Clock
from .adapters import AccountFailure, CartMode, CartRejected
from .silpo_mcp import CART_BONUSES, CART_CREATE, CART_REMOVE, CART_SLOTS, CART_VIEW, SilpoMcp

_PICKUP = "SelfPickup"
_SLOT_FIELDS = frozenset({"branchId", "deliveryType"})
_CREATE_FIELDS = _SLOT_FIELDS | {"timeslot"}
_PRODUCT_FIELDS = frozenset({"cartId", "products"})
_REMOVE_FIELDS = frozenset({"cartId", "productIds"})
_BONUS_FIELDS = frozenset({"cartId", "amount"})


def _number(value: object) -> float:
    try:
        number = float(value) if not isinstance(value, bool) else -1
    except (TypeError, ValueError, OverflowError):
        raise AccountFailure("format_changed") from None
    if not isfinite(number) or number < 0:
        raise AccountFailure("format_changed")
    return number


def _object(value: object) -> dict:
    if not isinstance(value, dict):
        raise AccountFailure("format_changed")
    return value


def _id(value: object) -> str:
    if type(value) not in (int, str) or not str(value):
        raise AccountFailure("format_changed")
    return str(value)


def _checkout_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        url = urlsplit(value)
        host = url.hostname or ""
        if (url.scheme == "https" and (host == "silpo.ua" or host.endswith(".silpo.ua"))
                and url.username is None and url.port in (None, 443)):
            return value
    except ValueError:
        pass
    return None


def _slot_times(slot: object) -> tuple[datetime, datetime] | None:
    if not isinstance(slot, dict):
        return None
    try:
        start, end = (datetime.fromisoformat(slot[key]) for key in ("start", "end"))
        if start.tzinfo and end.tzinfo and start < end:
            return start, end
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _view(cart: dict | None) -> dict:
    if cart is None:
        return {"items": [], "total": 0, "applied_bonuses": 0, "store_id": None, "delivery_type": None,
                "checkout_url": None}
    products = cart.get("products")
    if not isinstance(products, list):
        raise AccountFailure("format_changed")
    items = []
    for product in products:
        product = _object(product)
        sku = _id(product.get("productId"))
        title = product.get("name")
        items.append({"product_id": sku, "title": title if isinstance(title, str) else sku,
                      "quantity": _number(product.get("quantity")), "price": _number(product.get("price"))})
    calculation = _object(cart.get("calculation"))
    result = {"items": items, "total": _number(calculation.get("totalAfterDiscounts")),
              "applied_bonuses": _number(calculation.get("appliedBonuses", 0)),
              "store_id": _id(cart["branchId"]) if cart.get("branchId") is not None else None,
              "delivery_type": cart.get("deliveryType") if isinstance(cart.get("deliveryType"), str) else None,
              "checkout_url": _checkout_url(cart.get("checkoutWebLink"))}
    if (minimum := calculation.get("minimumOrderAmount")) is not None:
        result["minimum_order"] = _number(minimum)
    return result


class SilpoCart:
    def __init__(self, mcp: SilpoMcp, clock: Clock, balance: Callable[[], Awaitable[dict]]) -> None:
        self._mcp = mcp
        self._clock = clock
        self._balance = balance

    async def _cart(self) -> dict | None:
        cart = await self._mcp.call_tool(CART_VIEW, {})
        return None if cart is None else _object(cart)

    async def cart_view(self) -> dict:
        return _view(await self._cart())

    async def _nearest_slot(self, pickup: dict) -> dict:
        result = _object(await self._mcp.call_tool(CART_SLOTS, pickup, required=_SLOT_FIELDS))
        if not isinstance(slots := result.get("slots"), list):
            raise AccountFailure("format_changed")
        now = self._clock.now()
        nearest = None
        for slot in slots:
            if ((times := _slot_times(slot)) is not None and slot.get("available") is True
                    and times[1] > now and (nearest is None or times < nearest)):
                nearest = times
        if nearest is None:
            raise CartRejected(409, "no_pickup_slots")
        return {"start": nearest[0].isoformat(), "end": nearest[1].isoformat()}

    async def cart_prepare(
        self, store: str, items: Sequence[dict], mode: CartMode | None, *,
        before_write: Callable[[], Awaitable[None]] | None = None, retry_session: bool = True,
    ) -> dict:
        requested: dict[str, Decimal] = {}
        for item in items:
            sku = item["product_key"].partition(":")[2]
            requested[sku] = requested.get(sku, 0) + Decimal(str(item["packs"]))
        cart = await self._cart()
        view = _view(cart)
        existing = {item["product_id"]: Decimal(str(item["quantity"])) for item in view["items"]}
        if existing and mode is None:
            raise CartRejected(409, "cart_not_empty", items=view["items"])

        slot = _slot_times(cart.get("timeslot")) if cart else None
        same_pickup = (view["store_id"] == store and view["delivery_type"] == _PICKUP and slot is not None
                       and slot[1] > self._clock.now())
        tools = await self._mcp.cart_product_tools()
        required_tools = dict.fromkeys(tools, _PRODUCT_FIELDS)
        if not same_pickup:
            required_tools[CART_CREATE] = _CREATE_FIELDS
            required_tools[CART_SLOTS] = _SLOT_FIELDS
        if existing and mode == "replace":
            required_tools[CART_REMOVE] = _REMOVE_FIELDS
        await self._mcp.check_cart_tools(required_tools)

        baseline = existing if mode == "merge" else {}
        if not same_pickup:
            pickup = {"branchId": store, "deliveryType": _PICKUP}
            timeslot = await self._nearest_slot(pickup)
            cart = _object(await self._mcp.call_tool(
                CART_CREATE, {**pickup, "timeslot": timeslot}, required=_CREATE_FIELDS,
                before_call=before_write, retry_session=retry_session,
            ))
            view = _view(cart)
            if view["store_id"] != store or view["delivery_type"] != _PICKUP:
                raise AccountFailure("format_changed")
        cart_id = _id(cart.get("id"))
        current = {item["product_id"]: Decimal(str(item["quantity"])) for item in view["items"]}
        if current and mode == "replace":
            await self._mcp.call_tool(
                CART_REMOVE, {"cartId": cart_id, "productIds": list(current)}, required=_REMOVE_FIELDS,
                before_call=before_write, retry_session=retry_session,
            )
            current.clear()

        # Якщо мережа створила новий кошик для іншого магазину, переносимо й старі позиції.
        desired = {sku: quantity for sku, quantity in baseline.items() if current.get(sku) != quantity}
        desired.update((sku, quantity + baseline.get(sku, 0)) for sku, quantity in requested.items())
        changes = [
            {"productId": sku, "quantity": int(quantity) if quantity == quantity.to_integral_value() else float(quantity)}
            for sku, quantity in desired.items()
        ]
        batches = ((tools[0], changes),) if len(tools) == 1 else (
            (tools[0], [item for item in changes if item["productId"] not in current]),
            (tools[1], [item for item in changes if item["productId"] in current]),
        )
        reasons = {}
        for tool, products in batches:
            if not products:
                continue
            cart = _object(await self._mcp.call_tool(
                tool, {"cartId": cart_id, "products": products}, required=_PRODUCT_FIELDS,
                before_call=before_write, retry_session=retry_session,
            ))
            validations = cart.get("validations", [])
            if not isinstance(validations, list):
                raise AccountFailure("format_changed")
            for row in validations:
                if (isinstance(row, dict) and type(row.get("productId")) in (int, str)
                        and isinstance(row.get("reason"), str)):
                    reasons[str(row["productId"])] = row["reason"]
        view = _view(cart)
        final = {item["product_id"]: item for item in view["items"]}
        added, unavailable = [], []
        for change in changes:
            sku, quantity = change["productId"], Decimal(str(change["quantity"]))
            row = final.get(sku)
            actual = Decimal(str(row["quantity"])) if row else 0
            if sku in requested and (delta := actual - baseline.get(sku, 0)) > 0:
                added.append({**row, "quantity": float(min(delta, requested[sku]))})
            if actual < quantity:
                unavailable.append({"product_id": sku, "reason": reasons.get(sku, "Недоступна потрібна кількість")})
        return {**view, "added": added, "unavailable": unavailable}

    async def cart_apply_bonuses(self, amount: Decimal) -> dict:
        if not await self._mcp.supports_cart_bonuses(_BONUS_FIELDS):
            raise CartRejected(501, "unsupported")
        cart = await self._cart()
        if cart is None:
            raise CartRejected(409, "no_cart")
        if amount:
            balance = Decimal(str((await self._balance())["amount"]))
            maximum = _object(cart.get("calculation")).get("maxBonusAmount")
            if amount > balance or maximum is not None and amount > Decimal(str(_number(maximum))):
                raise CartRejected(400, "bonus_limit")
        result = _view(_object(await self._mcp.call_tool(
            CART_BONUSES, {"cartId": _id(cart.get("id")), "amount": float(amount)}, required=_BONUS_FIELDS,
        )))
        if Decimal(str(result["applied_bonuses"])) != amount:
            raise CartRejected(400, "bonus_limit")
        return result
