"""Явний пошук і локальна переоцінка його публічних пропозицій."""

from collections import OrderedDict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from secrets import token_urlsafe

from .catalog.taxonomy import category_descendants, category_for
from .catalog_registry import active_catalog_tree
from .clock import Clock
from .db import Database
from .discovery import Discovery
from .local_cart import CartSearchEvidence, CartSkuRequest, SkuUnit
from .matching import Matching
from .product_discounts import (
    DiscountPolicy,
    Locations,
    normalized_category,
    offer_row,
    panel_discounts,
    panel_reviews,
    price_valid_until,
    store_locations,
    store_row,
)
from .product_groups import product_group_fields
from .product_priorities import read_priority_context
from .providers.base import Offer, Store
from .settings import PRODUCTS_ENABLED, InvalidSettings

_SNAPSHOT_LIMIT = 32
_SNAPSHOT_AGE = timedelta(hours=24)
_CART_UNIT: dict[str, SkuUnit] = {"piece": "piece", "packaged": "pack", "weighted": "kg"}


@dataclass(frozen=True, slots=True)
class _SearchSnapshot:
    expires_at: datetime
    selection: Locations
    offers: list[Offer]
    stores: list[dict]


class ProductSearch:
    def __init__(self, database: Database, discovery: Discovery, matching: Matching, clock: Clock) -> None:
        self._db = database
        self._discovery = discovery
        self._matching = matching
        self._clock = clock
        self._snapshots: OrderedDict[str, _SearchSnapshot] = OrderedDict()

    def _enabled(self, settings: dict, values: dict) -> bool:
        return self._discovery.policy.resolve(PRODUCTS_ENABLED.key, values, settings)["value"]

    def _now(self) -> datetime:
        return self._clock.now().astimezone(UTC)

    def _prune(self, now: datetime) -> None:
        while self._snapshots and next(iter(self._snapshots.values())).expires_at <= now:
            self._snapshots.popitem(last=False)

    def _disabled(self) -> dict:
        return {"enabled": False, "offers": [], "stores": [], "categories": [], "observed_at": self._now().isoformat()}

    async def search(self, body: dict, *, owner: str | None = None, show_hidden: bool = False) -> dict:
        if body.keys() - {"query", "chains"}:
            raise InvalidSettings("invalid_search")
        raw_query = body.get("query")
        if not isinstance(raw_query, str) or not 1 <= len(query := raw_query.strip()) <= 150 or not query.isprintable():
            raise InvalidSettings("invalid_query", field="query")
        requested = None
        if "chains" in body:
            chains = body["chains"]
            if not isinstance(chains, list) or any(not isinstance(chain, str) or chain not in self._discovery.registry
                                                   for chain in chains):
                raise InvalidSettings("invalid_chains", field="chains")
            requested = set(chains)

        settings, policy = await self._db.settings_state()
        if not self._enabled(settings, policy["values"]):
            return self._disabled()
        selected = await self._discovery.selected_stores(refresh=False)
        stores = selected if requested is None else [store for store in selected if store.chain in requested]
        incomplete: set[str] = set()
        offers, errors = await self._matching.search_stores(query, stores, incomplete=incomplete) if stores else ([], {})
        with_results = {(offer.chain, offer.store_id) for offer in offers}
        store_rows = []
        for store in stores:
            row = store_row(self._discovery, store)
            if error := errors.get(store.chain):
                row.update(status="incomplete" if store.chain in incomplete else "error", error=error["kind"])
            else:
                row["status"] = "results" if (store.chain, store.store_id) in with_results else "empty"
            store_rows.append(row)

        snapshot = _SearchSnapshot(self._now() + _SNAPSHOT_AGE, store_locations(self._discovery, selected),
                                   offers, store_rows)
        token = token_urlsafe(24)
        result = await self._render(snapshot, token, owner=owner, show_hidden=show_hidden)
        if result["enabled"]:
            self._prune(self._now())
            self._snapshots[token] = snapshot
            if len(self._snapshots) > _SNAPSHOT_LIMIT:
                self._snapshots.popitem(last=False)
        return result

    @staticmethod
    def _basket_matches(snapshot: _SearchSnapshot, item: CartSkuRequest):
        return (offer for offer in snapshot.offers
                if (offer.chain, offer.store_id, offer.product_key) == (item.chain, item.store_id, item.product_key))

    def basket_offer(self, item: CartSkuRequest, selection: Locations, now: datetime) -> Offer | None:
        """Точний SKU з явного пошуку; новіший суперечливий результат відкликає доказ."""
        self._prune(now)
        snapshot = self._snapshots.get(item.search_token) if item.search_token is not None else None
        if snapshot is None or snapshot.expires_at <= now or snapshot.selection != selection:
            return None
        matches = self._basket_matches(snapshot, item)
        offer = next(matches, None)
        if offer is None or next(matches, None) is not None:
            return None
        for current in reversed(self._snapshots.values()):
            if current is snapshot:
                break
            if current.selection != selection:
                continue
            matches = self._basket_matches(current, item)
            newer = next(matches, None)
            if newer is not None and newer.seen_at >= offer.seen_at:
                if next(matches, None) is not None:
                    return None
                offer = newer
                break
        if (offer.stock not in ("in_stock", "running_out") or offer.sale_kind not in _CART_UNIT
                or not offer.seen_at <= now < price_valid_until(offer)):
            return None
        return offer

    def cart_evidence(self, item: CartSkuRequest, selection: Locations, now: datetime) -> CartSearchEvidence | None:
        offer = self.basket_offer(item, selection, now)
        if offer is None:
            return None
        snapshot = self._snapshots[item.search_token]
        return CartSearchEvidence(offer.title, _CART_UNIT[offer.sale_kind], offer.seen_at,
                                  min(snapshot.expires_at, price_valid_until(offer)))

    def review_offer(
        self, token: str, selection: Locations, source: Store, key: str, group: str, now: datetime,
    ) -> Offer | None:
        self._prune(now)
        snapshot = self._snapshots.get(token)
        if snapshot is None or snapshot.selection != selection:
            return None

        def matching(snapshot: _SearchSnapshot):
            return (offer for offer in snapshot.offers
                    if (offer.chain, offer.store_id, offer.product_key) == (source.chain, source.store_id, key))

        def eligible(offer: Offer) -> bool:
            return (offer.stock in ("in_stock", "running_out") and offer.seen_at <= now < price_valid_until(offer)
                    and product_group_fields(offer)["group_key"] == group)

        matches = matching(snapshot)
        offer = next(matches, None)
        if offer is None or next(matches, None) is not None or not eligible(offer):
            return None
        # Новіший результат може замінити або відкликати поточний варіант цього SKU.
        for current in reversed(self._snapshots.values()):
            if current is snapshot:
                break
            if current.selection != selection:
                continue
            matches = matching(current)
            newer = next(matches, None)
            if newer is not None and newer.seen_at >= offer.seen_at:
                return newer if next(matches, None) is None and eligible(newer) else None
        return offer

    async def refresh(self, body: dict, *, owner: str | None = None, show_hidden: bool = False) -> dict:
        token = body.get("token")
        if body.keys() != {"token"} or not isinstance(token, str) or len(token) != 32:
            raise InvalidSettings("invalid_search_token")
        now = self._now()
        self._prune(now)
        snapshot = self._snapshots.get(token)
        if snapshot is None or snapshot.expires_at <= now:
            raise InvalidSettings("search_expired", status=404)
        return await self._render(snapshot, token, owner=owner, show_hidden=show_hidden)

    async def _visible_offers(self, offers: list[Offer], owner: str | None, show_hidden: bool) -> list[Offer]:
        if not offers or owner is None or show_hidden:
            return offers
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            roots = (await read_priority_context(conn, owner)).hidden
            if not roots:
                return offers
            categories, _ = await active_catalog_tree(conn)
            hidden = category_descendants(categories, roots)
            if not hidden:
                return offers
            # Позиція в «Акціях» може не мати категорії, підтвердженої для того ж SKU в каталозі.
            published = await conn.fetch("""
                SELECT DISTINCT s.product_key
                FROM catalog_snapshot s JOIN catalog_publications p USING (run_id)
                WHERE s.product_key = ANY($1::text[]) AND s.category_keys && $2::text[]
            """, list({offer.product_key for offer in offers}), sorted(hidden))
        blocked = {row["product_key"] for row in published}
        blocked.update(offer.product_key for offer in offers if category_for(offer.chain, offer.category) in hidden)
        return [offer for offer in offers if offer.product_key not in blocked] if blocked else offers

    async def _render(self, snapshot: _SearchSnapshot, token: str, *, owner: str | None, show_hidden: bool) -> dict:
        settings, policy = await self._db.settings_state()
        values = policy["values"]
        if not self._enabled(settings, values):
            return self._disabled()
        now = self._now()
        discount_policy = DiscountPolicy.read(self._discovery, settings, values, snapshot.selection)
        offers = await self._visible_offers(snapshot.offers, owner, show_hidden)
        discounts = await panel_discounts(self._db, self._discovery, snapshot.selection, offers,
                                          now, discount_policy, from_search=True)
        reviews = await panel_reviews(self._db, self._discovery, offers, now)
        current = await self._discovery.selected_stores(refresh=False)
        settings, policy = await self._db.settings_state()
        if not self._enabled(settings, policy["values"]):
            return self._disabled()
        if store_locations(self._discovery, current) != snapshot.selection:
            raise InvalidSettings("selection_changed", status=409)
        if snapshot.expires_at <= self._now():
            raise InvalidSettings("search_expired", status=404)
        names = {(row["chain"], row["store_id"]): row["name"] for row in snapshot.stores}
        stores = snapshot.stores
        if offers is not snapshot.offers:
            visible = {(offer.chain, offer.store_id) for offer in offers}
            stores = [dict(row, status="empty") if row["status"] == "results" and
                      (row["chain"], row["store_id"]) not in visible else row for row in stores]
        categories = {category for offer in offers if (category := normalized_category(offer.category))}
        return {"enabled": True, "offers": [offer_row(offer, names[offer.chain, offer.store_id],
                                                   discounts.get(offer.product_key), grouped=True, review=reviews.get(index))
                                          for index, offer in enumerate(offers)],
                "stores": stores, "categories": sorted(categories), "observed_at": now.isoformat(),
                "refresh_token": token}
