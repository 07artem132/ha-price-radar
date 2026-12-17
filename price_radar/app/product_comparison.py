"""Явне порівняння публічних пропозицій у вибраних магазинах."""

from collections.abc import Collection, Sequence
from datetime import datetime
from decimal import Decimal

from .clock import Clock
from .matching import ComparisonMatch, Matching
from .payloads import json_fields
from .product_discounts import price_valid_until
from .providers.base import Offer, Store


def _comparison_price(offer: Offer, now: datetime) -> Decimal | None:
    price = offer.unit_price
    if (offer.unit_price_unit and price is not None and price.is_finite() and price > 0
            and offer.price.is_finite() and offer.price > 0 and offer.stock in ("in_stock", "running_out")
            and offer.seen_at <= now < price_valid_until(offer)):
        return price
    return None


def _offer_fields(offer: Offer) -> dict:
    return json_fields({
        "title": offer.title, "price": offer.price, "size_value": offer.size_value, "size_unit": offer.size_unit,
        "unit_price": offer.unit_price, "unit_price_unit": offer.unit_price_unit, "stock": offer.stock,
        "seen_at": offer.seen_at, "price_scope": offer.price_scope,
    })


def comparison_payload(
    stores: Sequence[Store], matches: Sequence[ComparisonMatch], errors: Collection[str], now: datetime,
) -> dict:
    source = next((offer for offer, match in matches if match == "source"), None)
    source_price = _comparison_price(source, now) if source is not None else None
    unit = source.unit_price_unit if source is not None and source_price is not None else None
    by_store = {(offer.chain, offer.store_id): (offer, match) for offer, match in matches}
    rows = []
    winners = []
    lowest = None
    comparable_count = 0
    for store in stores:
        row = {"chain": store.chain, "store_id": store.store_id, "store_name": store.name,
               "status": "error" if store.chain in errors else "no_match", "match": None, "offer": None,
               "comparable": False, "cheapest": False}
        rows.append(row)
        if (matched := by_store.get((store.chain, store.store_id))) is None:
            continue
        offer, match = matched
        row.update(status="matched", match=match, offer=_offer_fields(offer))
        if unit is None or offer.unit_price_unit != unit:
            continue
        price = source_price if offer is source else _comparison_price(offer, now)
        if price is None:
            continue
        row["comparable"] = True
        comparable_count += 1
        if lowest is None or price < lowest:
            lowest = price
            winners.clear()
        if price == lowest:
            winners.append(row)
    if comparable_count > 1:
        for row in winners:
            row["cheapest"] = True
    return {"rows": rows}


async def compare_panel_product(
    matching: Matching, clock: Clock, stores: Sequence[Store], source: Store, product_key: str,
) -> dict:
    matches, errors = await matching.compare_stores(stores, source, product_key)
    return comparison_payload(stores, matches, errors, clock.now())
