"""Перетворення перевірених публічних пропозицій на факти D14–D16."""

from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, replace
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from unicodedata import normalize

from ..catalog.exact_offers import exact_offers
from ..catalog.runs import Runs
from ..clock import Clock
from ..db import Database
from ..discovery import Discovery
from ..local_cart import CART_UNITS, CartNeed, CartSku, CartSkuRequest
from ..normalize import package_family_title, package_multiplicity, package_size
from ..package_history import checked_gtin
from ..product_discounts import price_valid_until, store_locations
from ..product_search import ProductSearch
from ..providers.base import Offer, Store
from ..providers.eva import EvaProvider
from ..settings import InvalidSettings
from .basket import BasketNeed, BasketOffer, BasketOrder, BasketPrice, OrderKey, Shipment
from .checkout_input import BasketRequest, OnlineMatch, ProductRef
from .service import OnlineService, as_basket_offer


_CONVERT = {"g": ("kg", Decimal("0.001")), "ml": ("l", Decimal("0.001")), "kg": ("kg", Decimal(1)),
            "l": ("l", Decimal(1))}


def _gtin(raw: str | None) -> str | None:
    code = checked_gtin(raw)
    return code if code and code.strip("0") else None


def _label(value: str) -> str:
    return " ".join(normalize("NFKC", value).casefold().split()).strip(" ,;–—-()")


def _package(offer: Offer) -> tuple[Decimal | None, str | None]:
    return package_size(offer.title, offer.size_value, offer.size_unit)


def _package_consistent(offer: Offer) -> bool:
    declared = package_size("", offer.size_value, offer.size_unit)
    described = package_size(offer.title)
    return declared[0] is None or described[0] is None or declared == described


@dataclass(frozen=True, slots=True)
class Position:
    need: BasketNeed
    title: str
    ref: ProductRef | None
    unit: str
    original: CartNeed | CartSku | None


def positions(request: BasketRequest, lines: tuple[CartNeed | CartSku, ...], local: dict[ProductRef, Offer]
              ) -> tuple[list[Position], dict[str, str]]:
    if not request.matches.keys() <= {line.id for line in lines if isinstance(line, CartNeed)}:
        raise InvalidSettings("invalid_basket_match")
    if request.product is not None and request.product not in local:
        raise InvalidSettings("invalid_basket_product", status=404)
    if request.product is not None:
        offer = local[request.product]
        unit = CART_UNITS[offer.sale_kind]
        if unit != "kg" and request.quantity != request.quantity.to_integral_value():
            raise InvalidSettings("invalid_basket_quantity")
        return [Position(BasketNeed("product", request.quantity, "kg" if unit == "kg" else "piece"),
                         offer.title, request.product, unit, None)], {"product": "product"}

    output = []
    aliases = {}
    duplicate = {}
    for line in lines:
        if isinstance(line, CartSku):
            ref = ProductRef(line.chain, line.store_id, line.product_key)
            quantity = line.quantity
            unit = "kg" if line.unit == "kg" else "piece"
            title = line.title
            key = ref.location, line.kind, line.unit
        else:
            ref = request.matches.get(line.id)
            quantity = line.quantity
            unit = line.unit
            title = line.query.title
            if unit in _CONVERT:
                unit, factor = _CONVERT[unit]
                quantity *= factor
            elif unit == "pcs" and quantity == quantity.to_integral_value():
                unit = "piece"
            if ref is not None:
                offer = local.get(ref)
                if offer is None or not _package_consistent(offer):
                    raise InvalidSettings("invalid_basket_match", status=409)
                package = (None, None) if offer.weighted else _package(offer)
                if not line.query.matches(offer.title, package=package):
                    raise InvalidSettings("invalid_basket_match", status=409)
            # Не об'єднуємо різні вимоги лише за назвою: усі рядки окремо пройшли звірку SKU.
            key = (ref.location, line.kind, unit) if ref is not None else None
        if key is not None:
            if (index := duplicate.get(key)) is not None:
                prior = output[index]
                output[index] = replace(prior, need=replace(prior.need, quantity=prior.need.quantity + quantity))
                aliases[line.id] = prior.need.item_id
                continue
            duplicate[key] = len(output)
        output.append(Position(BasketNeed(line.id, quantity, unit), title, ref, line.unit, line))
        aliases[line.id] = line.id
    return output, aliases


async def local_evidence(database: Database, discovery: Discovery, search: ProductSearch | None, stores: list[Store],
                         refs: Collection[ProductRef], now: datetime, clock: Clock
                         ) -> tuple[dict[ProductRef, Offer], dict[ProductRef, tuple[Offer, datetime]]]:
    if not refs or not stores:
        return {}, {}
    locations = store_locations(discovery, stores)
    scopes = {(chain, store): scope for chain, store, scope in locations}
    requested = {(*ref.location, scopes[ref.chain, ref.store_id]) for ref in refs
                 if (ref.chain, ref.store_id) in scopes}
    if not requested:
        return {}, {}
    async with database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        cached = await exact_offers(conn, Runs(database, discovery.policy, clock), now, requested)
    identities = {}
    prices = {}
    for ref in refs:
        if (ref.chain, ref.store_id) not in scopes:
            continue
        fact = cached.get(ref.location)
        known = fact.offer if fact else None
        until = fact.valid_until if fact else None
        offer = known if until is not None else None
        if ref.token is not None:
            live = None if search is None else search.basket_offer(
                CartSkuRequest(ref.chain, ref.store_id, ref.key, Decimal(1), "piece", ref.token), locations, now)
            if live is None or fact is None or not fact.accepts_search(live.seen_at):
                continue
            metadata = await database.search_review_metadata(live)
            if (metadata is None or metadata["ean"] != live.ean
                    or (known is not None and known.seen_at >= live.seen_at and offer is None)):
                continue
            if offer is None or live.seen_at > offer.seen_at:
                if (metadata["title"] != live.title or package_size("", metadata["size_value"], metadata["size_unit"])
                        != package_size("", live.size_value, live.size_unit)):
                    continue
                offer = live
                until = price_valid_until(live)
        identity = offer or known
        if identity is not None and identity.sale_kind in CART_UNITS:
            identities[ref] = identity
        if offer is not None and offer.sale_kind in CART_UNITS and until is not None and until > now:
            prices[ref] = offer, until
    return identities, prices


def _local_price(position: Position, offer: Offer) -> tuple[BasketPrice, Decimal | None, bool] | None:
    sale_unit = CART_UNITS[offer.sale_kind]
    need = position.need
    stock = offer.stock_qty
    if stock is None and sale_unit != "kg" and offer.stock in ("in_stock", "running_out"):
        stock = Decimal(1)  # Сам статус доводить наявність однієї дискретної одиниці, не кількість понад одну.
    if not isinstance(position.original, CartNeed):
        if position.unit != sale_unit:
            return None
        return BasketPrice(price=offer.price, unit=need.unit), stock, sale_unit == "kg"
    if sale_unit == "kg":
        return (BasketPrice(price=offer.price, unit="kg"), stock, True) if need.unit == "kg" else None
    size, unit = _package(offer)
    if need.unit == "piece":
        count = offer.pack_count if offer.pack_count is not None else int(size) if unit == "pcs" and size % 1 == 0 else None
        if sale_unit == "pack" and count is None:
            return None
        pack = Decimal(count or 1)
    elif (need.unit, unit) in (("kg", "g"), ("l", "ml")) and _package_consistent(offer):
        pack = size.scaleb(-3)
    else:
        return None
    return (BasketPrice(price=offer.price, unit=need.unit, pack_size=pack),
            None if stock is None else stock * pack, False)


def _cents(value: Decimal) -> int:
    return int(value.scaleb(2).to_integral_value(rounding=ROUND_HALF_UP))


def local_basket(positions: list[Position], facts: dict[ProductRef, tuple[Offer, datetime]], stores: list[Store],
                 discovery: Discovery, revision: str) -> tuple[list[BasketOffer], dict[OrderKey, BasketOrder]]:
    by_store = {(store.chain, store.store_id): store for store in stores}
    offers = []
    terms = defaultdict(set)
    orders = {}
    used = set()
    for position in positions:
        fact = facts.get(position.ref)
        if fact is None or not (terms_for_line := _local_price(position, fact[0])):
            continue
        offer, valid_until = fact
        price, stock, weighted = terms_for_line
        if (offer.price <= 0 or stock is None or stock <= 0 or (price.unit == "piece" and stock != stock.to_integral_value())):
            continue
        key = OrderKey(offer.chain, offer.chain, offer.store_id)
        identity = key, offer.product_key
        if identity in used:
            continue  # не дублювати фізичний залишок для двох різних підтверджених потреб
        used.add(identity)
        store = by_store[offer.chain, offer.store_id]
        provider = discovery.registry[store.chain].provider
        shelf = store.pickup_mode == "shelf"
        terms[key].add(provider.cached_pickup_terms(store, offer.product_id) if
                       not shelf and isinstance(provider, EvaProvider) else None)
        orders[key] = BasketOrder(key=key, channel="local", immediate=shelf, fee_cents=0,
                                  pickup_cents=0 if shelf else None)
        offers.append(BasketOffer(item_id=position.need.item_id, order=key, offer_id=offer.product_key, price=price,
                                  stock=stock, weighted=weighted, fee_cents=0, checked_at=offer.seen_at,
                                  valid_until=valid_until, revision=f"{revision}:{offer.seen_at.isoformat()}"))
    for key, choices in terms.items():
        if len(choices) == 1 and (pickup := next(iter(choices))) is not None:
            orders[key] = replace(orders[key], pickup_cents=_cents(pickup.fee), free_pickup_from_cents=(
                None if pickup.free_from is None else _cents(pickup.free_from)))
    return offers, orders


def _matches(position: Position, local: Offer | None, row: dict, explicit: bool) -> bool:
    if row["condition"] == "used" or row["complete"] is False:
        return False
    if local is None:
        return bool(explicit and isinstance(position.original, CartNeed) and position.original.query.matches(row["title"]))
    code, other = _gtin(local.ean), _gtin(row["gtin"])
    if code and other and code != other or not _package_consistent(local):
        return False
    if not explicit and (not code or code != other):
        return False
    local_size, online_size = _package(local), package_size(row["title"])
    if local_size[0] is not None and online_size[0] is not None and local_size != online_size:
        return False
    left_count = local.pack_count or package_multiplicity(local.title)
    right_count = row["package_count"] or package_multiplicity(row["title"])
    if (left_count or 1) != (right_count or 1) and (not explicit or left_count is not None and right_count is not None):
        return False
    if explicit:
        return True  # точні row/revision і явна перевірка користувачем, не здогад за назвою
    if local_size != online_size:
        return False
    left = package_family_title(local.title, *local_size) if local_size[0] is not None else local.title
    right = package_family_title(row["title"], *online_size) if online_size[0] is not None else row["title"]
    return _label(left) == _label(right)


def _row_offer(row: dict, position: Position, decision: OnlineMatch | None, revision: str, now: datetime
               ) -> BasketOffer | None:
    key = OrderKey(row["source"], row["seller_id"], row["product_key"])
    offer = as_basket_offer(row, item_id=position.need.item_id, order=key, confirmed_match=True, shipment_id="1")
    if offer is None:
        return None
    expires = offer.valid_until
    if decision is not None:
        if decision.observed_at != offer.checked_at or (decision.valid_until is not None
                and not now < decision.valid_until <= expires):
            raise InvalidSettings("stale_online_match", status=409)
        if decision.stock is not None:
            offer = replace(offer, new=True, complete=True, stock=(decision.stock if offer.stock is None else
                            min(decision.stock, offer.stock)), valid_until=decision.valid_until)
    if offer.stock is None or offer.stock <= 0 or not offer.new or not offer.complete:
        return None
    price = offer.price
    need, stock = position.need, offer.stock
    unit = price.unit if isinstance(price, BasketPrice) else price[0].unit
    factor = Decimal(1)
    if unit == "piece":
        size, size_unit = package_size(row["title"])
        if need.unit == "piece" and isinstance(position.original, CartNeed):
            factor = Decimal(row["package_count"] or (int(size) if size_unit == "pcs" and size % 1 == 0 else 1))
        elif need.unit in ("kg", "l") and (need.unit, size_unit) in (("kg", "g"), ("l", "ml")):
            factor = size.scaleb(-3)
        elif need.unit != "piece":
            return None
    elif unit != need.unit:
        return None
    if factor != 1 or need.unit != unit:
        def convert(term):
            return replace(term, unit=need.unit, pack_size=term.pack_size * factor,
                           minimum=None if term.minimum is None else term.minimum * factor,
                           maximum=None if term.maximum is None else term.maximum * factor,
                           step=None if term.step is None else term.step * factor)
        price = convert(price) if isinstance(price, BasketPrice) else tuple(map(convert, price))
        stock *= factor
    if need.unit == "piece" and stock != stock.to_integral_value():
        raise InvalidSettings("invalid_basket_quantity")
    return replace(offer, price=price, stock=stock, fee_cents=0,
                   revision=f"{revision}:{offer.revision}:{stock.normalize()}:{offer.valid_until.isoformat()}")


async def online_basket(service: OnlineService, request: BasketRequest, positions: list[Position], aliases: dict[str, str],
                        local: dict[ProductRef, Offer], revision: str, now: datetime
                        ) -> tuple[list[BasketOffer], dict[OrderKey, BasketOrder], dict[str, dict]]:
    decisions = {}
    for (item, key), decision in request.online_matches.items():
        if item not in aliases or (aliases[item], key) in decisions:
            raise InvalidSettings("invalid_basket_match")
        decisions[aliases[item], key] = decision
    gtins = set()
    for offer in local.values():
        if code := _gtin(offer.ean):
            gtins.add(code)
            if offer.ean != code:
                gtins.add(offer.ean)
    keys = {key for _, key in decisions}
    rows = await service.fresh_offers(gtins=gtins, product_keys=keys)
    public = {row["product_key"]: row for row in rows}
    if not keys <= public.keys():
        raise InvalidSettings("stale_online_match", status=409)
    orders = {}
    offers = []
    for row in rows:
        candidates = []
        explicit_offers = []
        for position in positions:
            decision = decisions.get((position.need.item_id, row["product_key"]))
            if not _matches(position, local.get(position.ref), row, explicit=decision is not None):
                if decision is not None:
                    raise InvalidSettings("invalid_basket_match", status=409)
                continue
            if offer := _row_offer(row, position, decision, revision, now):
                (explicit_offers if decision is not None else candidates).append(offer)
        if len(explicit_offers) > 1:
            raise InvalidSettings("ambiguous_basket_match", status=409)
        matched = explicit_offers or candidates
        if len(matched) != 1:
            continue
        offer = matched[0]
        offers.append(offer)
        # Різні оголошення не об'єднують навіть за однаковим seller_id без доказу спільного відправлення.
        orders[offer.order] = BasketOrder(key=offer.order, channel="online", fee_cents=0, shipments=(Shipment(id="1"),))
    return offers, orders, public
