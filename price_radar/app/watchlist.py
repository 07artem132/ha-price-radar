"""Спільні операції стеження для Home Assistant і панелі."""

from datetime import UTC

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .needs import NeedQuery
from .product_discounts import local_offer, offer_row, store_locations
from .settings import InvalidSettings


class Watchlist:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock) -> None:
        self._db = database
        self._discovery = discovery
        self._clock = clock

    async def read(self) -> list[dict]:
        return await self._db.watchlist(await self._discovery.enabled_chains())

    async def add(self, data: dict) -> dict:
        kind = data.get("kind", "product")
        if kind == "need" and isinstance(query := data.get("query"), str):
            need = NeedQuery(query)
            if need.normalized:
                return await self._db.add_need_watch(need.title, need.normalized, self._clock.now())
        elif kind == "product" and isinstance(key := data.get("product_key"), str) and key:
            watch = await self._db.add_product_watch(key, self._clock.now())
            if watch is not None:
                return watch
            raise InvalidSettings("product_not_found", status=404)
        raise InvalidSettings("invalid_watch")

    async def reject(self, watch_id: int, key: str) -> None:
        if not await self._db.reject_watch_match(watch_id, key, self._clock.now()):
            raise InvalidSettings("candidate_not_found", status=404)

    async def dismiss(self, watch_id: int) -> None:
        if not await self._db.dismiss_watch(watch_id):
            raise InvalidSettings("watch_not_found", status=404)

    async def read_panel(self) -> dict:
        watches = await self.read()
        now = self._clock.now().astimezone(UTC)
        public = []
        selected = await self._discovery.selected_stores() if watches else ()
        offers = {}
        if selected:
            keys = {watch["product_key"] for watch in watches if watch["product_key"] is not None}
            # Потреба бере лише ідентичність звичайного результату скану, не його ціну чи звичний відповідник.
            keys.update(watch["best"]["product_key"] for watch in watches
                        if watch["kind"] == "need" and watch["best"] is not None)
            if keys:
                for row in await self._db.panel_watch_offers(store_locations(self._discovery, selected), now, keys):
                    offer = local_offer(row)
                    payload = offer_row(offer, row["store_name"], None)
                    payload.pop("_has_photo")
                    offers[offer.product_key] = payload
        for watch in watches:
            key = watch["product_key"]
            if watch["kind"] == "need":
                best = watch["best"]
                offer = offers.get(best["product_key"]) if best is not None else None
                if offer is not None and offer["store_id"] != best["store_id"]:
                    offer = None
                alternatives = watch["candidates"]
            else:
                offer = offers.get(key)
                alternatives = watch["matches"]
            public.append({
                "id": watch["id"], "kind": watch["kind"], "title": watch["title"], "product_key": key,
                "sources": watch["sources"], "offer": offer,
                "alternatives": [{"product_key": row["product_key"], "title": row["title"]} for row in alternatives],
            })
        return {"watches": public, "observed_at": now.isoformat()}
