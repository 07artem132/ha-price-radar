"""Локальна сторінка відомих пропозицій, без запуску збору."""

import json
import re
from base64 import urlsafe_b64decode, urlsafe_b64encode
from collections.abc import Mapping
from datetime import UTC, datetime
from hashlib import sha256
from itertools import islice

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .product_discounts import (
    DiscountPolicy, local_offer, offer_row, panel_discounts, panel_reviews, store_locations, store_row,
)
from .settings import HISTORY_RETENTION, PRODUCTS_ENABLED, InvalidSettings

_PAGE_SIZE = 24
_DEAL_BUDGET = _PAGE_SIZE * 2
_DEALS = {"all": frozenset(), "good": {"good", "great"}, "fake": {"fake"}}
_CURSOR = re.compile(r"[A-Za-z0-9_-]{1,1024}")


def _decode_cursor(cursor: str, selection: str) -> tuple[datetime, str, str, str]:
    try:
        if not _CURSOR.fullmatch(cursor):
            raise ValueError
        fields = json.loads(urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if not isinstance(fields, list):
            raise ValueError
        context, seen_at, chain, store_id, product_key = fields
        if not all(isinstance(item, str) and item and item.isprintable()
                   for item in (context, seen_at, chain, store_id, product_key)):
            raise ValueError
        timestamp = datetime.fromisoformat(seen_at)
        if timestamp.utcoffset() != UTC.utcoffset(None):
            raise ValueError
    except (TypeError, ValueError, RecursionError):
        raise InvalidSettings("invalid_cursor") from None
    if context != selection:
        raise InvalidSettings("selection_changed", status=409)
    return timestamp, chain, store_id, product_key


def _encode_cursor(selection: str, row) -> str:
    fields = selection, row["seen_at"].isoformat(), row["chain"], row["store_id"], row["product_key"]
    return urlsafe_b64encode(json.dumps(fields, separators=(",", ":"), ensure_ascii=False).encode()).decode().rstrip("=")


async def saved_products(database: Database, discovery: Discovery, clock: Clock) -> dict:
    selected = await discovery.selected_stores(refresh=False)
    now = clock.now().astimezone(UTC)
    rows = await database.product_bookmarks(store_locations(discovery, selected), now)
    names = {(store.chain, store.store_id): store.name for store in selected}
    bookmarks = []
    for row in rows:
        offers = []
        if row["store_id"] is not None:
            offer = local_offer(row)
            public = offer_row(offer, names[offer.chain, offer.store_id], None)
            public.pop("_has_photo")
            public["card_version"] = row["card_version"]
            public["package_version"] = row["package_version"]
            offers.append(public)
        bookmarks.append({
            "product_key": row["bookmark_key"], "title": row["bookmark_title"],
            "saved_at": row["saved_at"].isoformat(), "offers": offers,
        })
    return {"observed_at": now.isoformat(), "bookmarks": bookmarks}


async def read_catalog(database: Database, discovery: Discovery, clock: Clock, query: Mapping[str, str]) -> dict:
    return await known_products(database, discovery, clock, query.get("cursor"), chain=query.get("chain"),
                                category=query.get("category"), deal=query.get("deal", "all"))


async def known_products(
    database: Database, discovery: Discovery, clock: Clock, cursor: str | None,
    *, chain: str | None = None, category: str | None = None, deal: str = "all",
) -> dict:
    settings, policy = await database.settings_state()
    if not discovery.policy.resolve(PRODUCTS_ENABLED.key, policy["values"], settings)["value"]:
        return {"enabled": False}

    if (chain is not None and chain not in discovery.registry or deal not in _DEALS
            or category is not None and (not 1 <= len(category) <= 1024 or not category.isprintable())):
        raise InvalidSettings("invalid_product_filter")

    selected = await discovery.selected_stores(refresh=False)
    locations = store_locations(discovery, selected)
    discount_policy = DiscountPolicy.read(discovery, settings, policy["values"], locations)
    # Зміна порогів може змінити межі сторінок, а зміна доказів — дані вже відкритих рядків.
    retention = discovery.policy.resolve(HISTORY_RETENTION.key, policy["values"], settings)["value"]
    context = (locations, chain, category, deal, discount_policy.thresholds, discount_policy.evidence, retention)
    selection = sha256(json.dumps(context, separators=(",", ":")).encode()).hexdigest()
    after = _decode_cursor(cursor, selection) if cursor is not None else None
    now = clock.now().astimezone(UTC)
    categories = await database.known_product_categories(locations, now) if locations else []
    scoped = locations if chain is None else [location for location in locations if location[0] == chain]
    verdicts = _DEALS[deal]
    budget = _DEAL_BUDGET if verdicts else _PAGE_SIZE
    rows = await database.known_product_offers(scoped, now, after, budget + 1, category=category) if scoped else []
    batch = [local_offer(row) for row in islice(rows, budget)]
    discounts = await panel_discounts(database, discovery, locations, batch, now, discount_policy)
    reviews = await panel_reviews(database, discovery, batch, now)

    diagnostics = discovery.errors
    stores = []
    names = {}
    for store in selected:
        row = store_row(discovery, store)
        if error := diagnostics.get(store.chain):
            row["error"] = error["kind"]
        stores.append(row)
        names[store.chain, store.store_id] = store.name
    offers = []
    next_cursor = None
    enrichment = discovery.policy.resolve("catalog_enrichment_enabled", policy["values"], settings)["value"]
    for index, offer in enumerate(batch):
        discount = discounts.get(offer.product_key)
        if not verdicts or discount is not None and discount["verdict"] in verdicts:
            payload = offer_row(offer, names[offer.chain, offer.store_id], discount, grouped=True, review=reviews.get(index))
            payload["card_version"] = rows[index]["card_version"]
            payload["package_version"] = rows[index]["package_version"]
            if enrichment:
                payload["catalog_enrichment"] = True
            offers.append(payload)
        if len(offers) == _PAGE_SIZE or index + 1 == len(batch):
            if index + 1 < len(rows):
                next_cursor = _encode_cursor(selection, rows[index])
            break
    return {
        "enabled": True,
        "offers": offers,
        "stores": stores,
        "categories": sorted(category for category in categories if category is not None),
        "coverage": "known" if categories else "no_offers" if stores else "no_stores",
        "next_cursor": next_cursor,
        "filter_context": selection,
        "observed_at": now.isoformat(),
    }
