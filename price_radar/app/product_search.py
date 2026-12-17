"""Явний пошук публічних пропозицій у вибраних магазинах."""

from datetime import UTC, timedelta

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .matching import Matching
from .media import is_provider_cdn
from .payloads import json_fields
from .providers.base import Offer
from .settings import PRODUCTS_ENABLED, InvalidSettings


async def _enabled(database: Database, discovery: Discovery) -> bool:
    settings, policy = await database.settings_state()
    return discovery.policy.resolve(PRODUCTS_ENABLED.key, policy["values"], settings)["value"]


def _offer_row(offer: Offer, store_name: str) -> dict:
    valid_until = offer.seen_at + timedelta(days=1)
    if offer.promotion_ends_at is not None:
        valid_until = min(valid_until, offer.promotion_ends_at)
    return json_fields({
        "chain": offer.chain, "store_id": offer.store_id, "store_name": store_name, "product_key": offer.product_key,
        "title": offer.title, "price": offer.price, "price_scope": offer.price_scope, "stock": offer.stock,
        "size_value": offer.size_value, "size_unit": offer.size_unit,
        "unit_price": offer.unit_price, "unit_price_unit": offer.unit_price_unit,
        "seen_at": offer.seen_at, "valid_until": valid_until, "_has_photo": is_provider_cdn(offer.image),
    })


async def search_products(database: Database, discovery: Discovery, matching: Matching, clock: Clock, body: object) -> dict:
    if not isinstance(body, dict) or body.keys() - {"query", "chains"}:
        raise InvalidSettings("invalid_search")
    raw_query = body.get("query")
    if not isinstance(raw_query, str) or not 1 <= len(query := raw_query.strip()) <= 150 or not query.isprintable():
        raise InvalidSettings("invalid_query", field="query")
    requested = None
    if "chains" in body:
        chains = body["chains"]
        if not isinstance(chains, list) or any(not isinstance(chain, str) or chain not in discovery.registry
                                               for chain in chains):
            raise InvalidSettings("invalid_chains", field="chains")
        requested = set(chains)

    def response(enabled: bool, *, offers: list | None = None, stores: list | None = None) -> dict:
        return {"enabled": enabled, "offers": offers if offers is not None else [],
                "stores": stores if stores is not None else [], "observed_at": clock.now().astimezone(UTC).isoformat()}

    selected = await discovery.selected_stores(refresh=False)
    if not await _enabled(database, discovery):
        return response(False)
    stores = selected if requested is None else [store for store in selected if store.chain in requested]
    incomplete: set[str] = set()
    offers, errors = await matching.search_stores(query, stores, incomplete=incomplete) if stores else ([], {})

    current = await discovery.selected_stores(refresh=False)
    if not await _enabled(database, discovery):
        return response(False)
    if [(store.chain, store.store_id) for store in current] != [(store.chain, store.store_id) for store in selected]:
        raise InvalidSettings("selection_changed", status=409)

    with_results = {(offer.chain, offer.store_id) for offer in offers}
    names = {(store.chain, store.store_id): store.name for store in stores}
    store_rows = []
    for (chain, store_id), name in names.items():
        row = {"chain": chain, "store_id": store_id, "name": name}
        if error := errors.get(chain):
            row.update(status="incomplete" if chain in incomplete else "error", error=error["kind"])
        else:
            row["status"] = "results" if (chain, store_id) in with_results else "empty"
        store_rows.append(row)
    return response(True, offers=[_offer_row(offer, names[offer.chain, offer.store_id]) for offer in offers],
                    stores=store_rows)
