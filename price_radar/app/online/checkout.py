"""Товари й локальний кошик використовують один розрахунок без оформлення замовлення."""

import json
from collections.abc import Callable
from dataclasses import astuple, replace
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from hashlib import sha256

from aiohttp import web

from ..clock import Clock
from ..db import Database
from ..discovery import Discovery
from ..local_cart import CartSku
from ..product_search import ProductSearch
from ..settings import PRODUCTS_ENABLED, InvalidSettings
from .basket import BasketLine, DeliveryRate, OrderKey, QuoteLine, basket_payload, compare_basket
from .checkout_evidence import local_basket, local_evidence, online_basket, positions
from .checkout_input import MAX_LINES, BasketRequest, ProductRef, invalid
from .service import OnlineService

BASKET_PATH = "/products/catalog/online/basket"
_NO_STORE = {"Cache-Control": "no-store"}


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate_key")
        result[key] = value
    return result


def _digest(value: object) -> str:
    return sha256(json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode()).hexdigest()


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _qty(value: Decimal) -> str:
    return format(value.normalize(), "f")


async def _enabled(database: Database, discovery: Discovery) -> None:
    settings, state = await database.settings_state()
    if not discovery.policy.resolve(PRODUCTS_ENABLED.key, state["values"], settings)["value"]:
        raise InvalidSettings("products_disabled", status=403)


async def _compare(request: BasketRequest, database: Database, discovery: Discovery, clock: Clock,
                   service: OnlineService, search: ProductSearch | None) -> dict:
    await _enabled(database, discovery)
    lines = ()
    if request.revision is not None:
        cart = await database.local_cart_snapshot()
        if request.revision != cart.cart_revision:
            raise InvalidSettings("stale_cart_revision", status=409)
        lines = cart.lines
        if len(lines) > MAX_LINES:
            raise InvalidSettings("basket_size_limit")
    stores = await discovery.selected_stores(refresh=False)
    refs = set(request.matches.values())
    refs.update(ProductRef(line.chain, line.store_id, line.product_key) for line in lines if isinstance(line, CartSku))
    if request.product is not None:
        if not any((store.chain, store.store_id) == request.product.location[:2] for store in stores):
            raise InvalidSettings("selection_changed", status=409)
        refs.add(request.product)
    now = clock.now().astimezone(UTC)
    identities, local = await local_evidence(database, discovery, search, stores, refs, now, clock)
    selected, aliases = positions(request, lines, identities)
    needs = [position.need for position in selected]
    items = ({line.id: line.title if isinstance(line, CartSku) else line.query.title for line in lines}
             if request.product is None else {"product": selected[0].title})
    # Ревізія кошика, філії та явний вибір SKU входять до прив'язки, а не до історії.
    revision = _digest((request.revision, sorted((store.chain, store.store_id) for store in stores),
                        [(position.need.item_id, position.ref.location if position.ref else None)
                         for position in selected]))
    offers, orders = local_basket(selected, local, stores, discovery, revision)
    online, online_orders, observations = await online_basket(service, request, selected, aliases, identities, revision, now)
    offers.extend(online)
    orders.update(online_orders)
    ends = {(offer.order, offer.offer_id): offer.valid_until for offer in offers}
    valid = min(ends.values(), default=None)
    evidence = {}
    seen_quotes = set()
    if request.checkout is not None:
        context = _digest((revision, astuple(request.checkout), _iso(request.receive_by),
                           [(need.item_id, _qty(need.quantity), need.unit) for need in needs]))

    def candidate(key: OrderKey, group: tuple[BasketLine, ...]) -> None:
        if len(evidence) >= MAX_LINES:
            return
        line, = group  # лише одне оголошення на відправлення без підтвердження об'єднання
        identity = key, line.quantity
        if identity in seen_quotes:
            return
        seen_quotes.add(identity)
        until = ends[key, line.offer_id]
        binding = "quote.v1." + _digest((context, astuple(key), line.revision, line.item_id, _qty(line.quantity),
                                          line.unit, _qty(line.sale_quantity), _qty(line.pack_size),
                                          line.item_cents, _iso(until)))
        evidence[binding] = (line, until)

    try:
        result = compare_basket(needs, offers, orders.values(), now=now, checkout=request.checkout,
                                receive_by=request.receive_by,
                                quote_candidate=candidate if request.checkout is not None else None)
        if request.quotes:
            rates = {}
            for binding, quote in request.quotes.items():
                if binding not in evidence:
                    raise InvalidSettings("stale_checkout_quote", status=409)
                line, until = evidence[binding]
                if (not now < quote.valid_until <= until
                        or (quote.receives_at is not None and quote.receives_at < now)):
                    raise InvalidSettings("stale_checkout_quote", status=409)
                ends_at = min(quote.valid_until, quote.receives_at) if quote.receives_at is not None else quote.valid_until
                if ends_at <= now:
                    raise InvalidSettings("stale_checkout_quote", status=409)
                rates.setdefault(line.order, []).append(DeliveryRate(
                    checkout=request.checkout, source="user_confirmed", checked_at=now, valid_until=ends_at,
                    cents=quote.delivery_cents, quoted_fee_cents=quote.fee_cents, quoted_receives_at=quote.receives_at,
                    quoted_lines=(QuoteLine(line.offer_id, line.quantity, line.shipment_id, line.revision),)))
                valid = min(valid, ends_at)
            for key, values in rates.items():
                order = orders[key]
                orders[key] = replace(order, shipments=(replace(order.shipments[0], rates=tuple(values)),))
        if request.quotes or request.manual is not None or (evidence and request.receive_by is not None):
            manual = request.manual if valid is not None and request.manual is not None and (
                now < request.manual.valid_until <= valid) else None
            result = compare_basket(needs, offers, orders.values(), now=now, checkout=request.checkout,
                                    receive_by=request.receive_by, manual_delivery=manual)
    except InvalidSettings:
        raise
    except ValueError as exc:
        raise InvalidSettings(str(exc)) from exc

    await _enabled(database, discovery)
    if stores != await discovery.selected_stores(refresh=False):
        raise InvalidSettings("selection_changed", status=409)
    if request.revision is not None and await database.local_cart_revision() != request.revision:
        raise InvalidSettings("stale_cart_revision", status=409)
    effective_until = min(valid, request.manual.valid_until) if result.manual_applied else valid
    if effective_until is not None and clock.now() >= effective_until:
        raise InvalidSettings("stale_basket_evidence", status=409)

    # Спершу показуємо умови саме для замовленої кількості, а не для
    # першої часткової комбінації, яку перебрав розрахунок змішаного кошика.
    requested = {need.item_id: need.quantity for need in needs}
    quotes = []
    for binding, (line, until) in sorted(evidence.items(), key=lambda row: (
        row[1][0].quantity != requested[row[1][0].item_id], row[1][0].quantity,
    )):
        observed = observations[line.offer_id]
        quotes.append({"binding": binding, "source": line.order.source, "seller_id": line.order.seller_id,
                       "offer_id": line.offer_id, "item_id": line.item_id, "quantity": _qty(line.quantity),
                       "sale_quantity": _qty(line.sale_quantity), "unit": line.unit, "title": observed["title"],
                       "url": observed["url"], "item_cents": line.item_cents, "valid_until": _iso(until)})
    display = basket_payload(result)
    manual_until = valid if any(option and option["manual_binding"] for mode in display["modes"]
                                for option in (mode["best"], mode["unpriced"], mode["manual"], *mode["alternatives"])) else None
    return {"comparison": display, "items": items, "manual_valid_until": _iso(manual_until),
            "valid_until": _iso(effective_until), "checked_at": _iso(now), "checkout_quotes": quotes}


def add_basket_route(app: web.Application, database: Database, discovery: Discovery, clock: Clock, online: OnlineService,
                     *, check_ingress: Callable[[web.Request], None], product_search: ProductSearch | None = None) -> None:
    async def basket(request: web.Request) -> web.Response:
        check_ingress(request)
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(headers=_NO_STORE)
        if request.query:
            return web.json_response({"error": "invalid_online_basket"}, status=400, headers=_NO_STORE)
        try:
            try:
                body = await request.json(loads=lambda value: json.loads(value, object_pairs_hook=_unique))
            except (ValueError, RecursionError, LookupError) as exc:
                raise invalid() from exc
            if not isinstance(body, dict):
                raise invalid()
            # Локальна чернетка підтримує до 64 цифр; додаємо запас для точного перерахунку
            # фасувань, підсумовування та округлення копійок наприкінці.
            with localcontext(prec=160):
                result = await _compare(BasketRequest.parse(body), database, discovery, clock, online, product_search)
        except InvalidSettings as exc:
            return web.json_response({"error": str(exc)}, status=exc.status, headers=_NO_STORE)
        return web.json_response(result, headers=_NO_STORE)

    app.router.add_post(BASKET_PATH, basket)
