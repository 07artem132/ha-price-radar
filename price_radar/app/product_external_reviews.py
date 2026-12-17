"""Перевірка GTIN конкретної пропозиції перед явним запитом рейтингу."""

import re
from dataclasses import replace

from .clock import Clock
from .db import Database
from .package_history import checked_gtin
from .product_discounts import Locations, local_offer
from .product_groups import product_group_fields
from .product_search import ProductSearch
from .providers.base import Store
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
            if offer is not None and (candidate := _review_gtin(offer.ean)) is not None:
                stored = await database.search_review_metadata(offer)
                if (stored is not None and _review_gtin(stored["ean"]) == candidate
                        and product_group_fields(replace(offer, **stored))["group_key"] == group):
                    code = candidate
    if code is None:
        raise InvalidSettings("invalid_product", status=404)
    return code
