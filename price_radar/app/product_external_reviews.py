"""Перевірка GTIN конкретної пропозиції перед явним запитом рейтингу."""

import re
from dataclasses import replace

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .listex import Listex, ListexUnavailable
from .package_history import checked_gtin
from .payloads import json_fields
from .product_discounts import Locations, local_offer, price_valid_until
from .product_groups import product_group_fields
from .product_search import ProductSearch
from .providers.base import Offer, Store
from .settings import InvalidSettings

_REVIEW_GROUP = re.compile(r"(?:gtin|product|sku):[a-f0-9]{64}")
_SEARCH_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")


def review_variant(data: dict) -> tuple[str, str | None]:
    group = data.get("group_key")
    token = data.get("search_token")
    if (not isinstance(group, str) or _REVIEW_GROUP.fullmatch(group) is None
            or ("search_token" in data and (not isinstance(token, str) or _SEARCH_TOKEN.fullmatch(token) is None))):
        raise InvalidSettings("invalid_product")
    return group, token


def _review_gtin(ean: str | None) -> str | None:
    if ean is None or not (len(ean) == 13 or (len(ean) == 14 and ean.startswith("0"))):
        return None
    code = checked_gtin(ean)
    return code if code and code.strip("0") else None


async def _matching_code(database: Database, offer: Offer, group: str) -> str | None:
    if not group.startswith("gtin:") or (candidate := _review_gtin(offer.ean)) is None:
        return None
    stored = await database.search_review_metadata(offer)
    if (stored is not None and _review_gtin(stored["ean"]) == candidate
            and product_group_fields(replace(offer, **stored))["group_key"] == group):
        return candidate
    return None


async def comparison_review(
    database: Database, discovery: Discovery, clock: Clock, listex: Listex, offers: list[Offer], key: str,
) -> dict:
    """Явна перевірка лише вихідного товару, не подібних позицій інших мереж."""
    result = {"for_product_key": key, "status": "unverified"}
    offer = next((row for row in offers if row.product_key == key), None)
    if offer is None or offer.stock not in ("in_stock", "running_out") or offer.price <= 0:
        return result
    group = product_group_fields(offer)["group_key"]
    if not group:
        return result

    async def current_code() -> str | None:
        stores = await discovery.selected_stores()
        if not any((s.chain, s.store_id) == (offer.chain, offer.store_id) for s in stores):
            return None
        if not offer.seen_at <= clock.now() < price_valid_until(offer):
            return None
        return await _matching_code(database, offer, group)

    if not (code := await current_code()):
        return result
    try:
        aggregate = await listex.lookup(code)
    except ListexUnavailable:
        return {**result, "status": "unavailable"}
    if await current_code() != code:
        return {**result, "status": "changed"}
    if aggregate is None:
        return {**result, "status": "no_rating"}
    return {**result, "status": "found", "review": json_fields({
        "source": "Listex", "observed_at": clock.now(), "mean": aggregate.mean, "count": aggregate.count, "scale": 5,
    })}


async def verified_review_gtin(
    database: Database, clock: Clock, search: ProductSearch | None, selection: Locations, source: Store,
    key: str, group: str, token: str | None,
) -> str:
    now = clock.now()
    code = None
    if group.startswith("gtin:"):
        if token is None:
            location = next(location for location in selection if location[:2] == (source.chain, source.store_id))
            rows = await database.panel_watch_offers((location,), now, (key,))
            if rows:
                offer = local_offer(rows[0])
                if product_group_fields(offer)["group_key"] == group:
                    code = _review_gtin(offer.ean)
        elif search is not None:
            offer = search.review_offer(token, selection, source, key, group, now)
            if offer is not None:
                code = await _matching_code(database, offer, group)
    if code is None:
        raise InvalidSettings("invalid_product", status=404)
    return code
