import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import UUID, uuid4

from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE

from test_price_collection import Catalogue, METRO, OTHER, request, wait_for_scan
from test_product_bookmarks import unrelated_data
from test_product_panel import PREFIX, ingress, ready
from test_product_panel_search import set_enabled
from test_providers import replay_json
from test_store_discovery import drive

PATH = "/products/cart"


def mutation(revision, action, **fields):
    return {"mutation_id": str(uuid4()), "expected_revision": revision, "action": action, **fields}


async def cart(panel, body=None, *, status=200, headers=PREFIX):
    request = panel.get(PATH, headers=headers) if body is None else panel.post(PATH, headers=headers, json=body)
    async with request as response:
        assert response.status == status, await response.text()
        assert response.headers.get("Cache-Control") == "no-store"
        if status in (200, 409):
            return await response.json()


async def test_exact_cart_draft_survives_restart_and_rejects_lost_updates(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()

    async def start():
        api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
        await ready(api)
        return api

    api = await start()
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    db = api.app[DATABASE]
    now = clock.now()
    offer = Offer("metro", METRO, "store", "cart-sku", "Тестова крупа", Decimal("22.50"),
                  "https://example.invalid/synthetic", "in_stock", now, sale_kind="packaged",
                  promotion_ends_at=now + timedelta(minutes=5))
    await db.record_observation(offer, now)
    await db.record_observation(replace(offer, store_id=OTHER), now)
    sku = dict(kind="sku", chain="metro", store_id=METRO, product_key=offer.product_key, quantity="2", unit="pack")
    add_sku = mutation(0, "add", **sku)
    add_need = mutation(1, "add", kind="need", query="пшеничне борошно", quantity="350", unit="g")
    async with ingress(api, clock, tmp_path) as panel:
        baseline = catalog.transport.requests.copy()
        assert await cart(panel) == {"cart_revision": 0, "lines": []}
        await cart(panel, mutation(0, "add", **{**sku, "store_id": OTHER}), status=400)
        await cart(panel, mutation(0, "add", **{**sku, "quantity": "1.5"}), status=400)
        clock.advance(timedelta(seconds=1))
        await db.record_observation(replace(offer, seen_at=clock.now(), sale_kind="weighted"), clock.now())
        before = await unrelated_data(db)
        await cart(panel, add_sku, status=400)
        assert await cart(panel) == {"cart_revision": 0, "lines": []}
        assert await unrelated_data(db) == before
        clock.advance(timedelta(seconds=1))
        await db.record_observation(replace(offer, seen_at=clock.now()), clock.now())
        before = await unrelated_data(db)
        for invalid in (0, "0", "NaN", "1e3", "-1"):
            await cart(panel, {**add_need, "expected_revision": 0, "quantity": invalid}, status=400)
        first, duplicate = await asyncio.gather(cart(panel, add_sku), cart(panel, add_sku))
        assert first == duplicate
        row, = first["lines"]
        assert str(UUID(row["id"])) == row["id"]
        assert first == {"cart_revision": 1, "lines": [{**sku, "id": row["id"], "title": offer.title,
                                                         "unit": "pack", "available": True}]}
        both = await cart(panel, add_need)
        need = both["lines"][1]
        assert both == {"cart_revision": 2, "lines": [row, {"id": need["id"], "kind": "need",
                       "query": "пшеничне борошно", "title": "пшеничне борошно", "quantity": "350", "unit": "g"}]}
        assert await cart(panel, add_sku) == both
        await cart(panel, {**add_sku, "quantity": "3"}, status=400)
        assert await cart(panel, mutation(1, "remove", line_id=row["id"]), status=409) == both
        snapshot = await db.local_cart_snapshot()
        assert snapshot.cart_revision == 2
        selected, ordinary = snapshot.lines
        assert (selected.id, selected.store_id, selected.quantity, selected.unit) == (row["id"], METRO, Decimal(2), "pack")
        assert (ordinary.id, ordinary.query.title, ordinary.quantity, ordinary.unit) == (
            need["id"], need["title"], Decimal(350), "g")
        assert await unrelated_data(db) == before
        assert catalog.transport.requests == baseline

        clock.advance(timedelta(seconds=1))
        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        stale = {"cart_revision": 2, "lines": [{**row, "available": False}, need]}
        assert await cart(panel) == stale
        clock.advance(timedelta(seconds=1))
        await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
        assert await cart(panel) == both
        clock.advance(offer.promotion_ends_at - clock.now())
        assert await cart(panel) == stale
    await api.close()

    restarted = await start()
    async with ingress(restarted, clock, tmp_path) as panel:
        assert await cart(panel) == stale
        assert await cart(panel, add_sku) == stale

        async def edit_quantity():
            async with panel.post(PATH, headers=PREFIX, json=mutation(2, "update", line_id=row["id"], quantity="3")) as response:
                assert response.headers["Cache-Control"] == "no-store"
                return response.status, await response.json()

        first, second = await asyncio.gather(edit_quantity(), edit_quantity())
        assert {first[0], second[0]} == {200, 409}
        assert first[1] == second[1] == {"cart_revision": 3, "lines": [{**row, "available": False, "quantity": "3"}, need]}
        assert await cart(panel, mutation(3, "remove", line_id=row["id"])) == {"cart_revision": 4, "lines": [need]}


async def test_branch_refusal_invalidates_search_only_cart_evidence(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    catalog.responses[catalog.search_route(METRO)] = replay_json(200, {"results": [
        {**catalog.product, "unit": "kg", "in_stock": True, "available_for_cart": True},
    ]})
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    async with ingress(api, clock, tmp_path) as panel:
        result = await drive(clock, request(panel, "POST", "/products/search", headers=PREFIX, json={"query": "гречка"}))
        sku = dict(kind="sku", chain="metro", store_id=METRO, product_key=f"metro:{catalog.ean}",
                   unit="kg", quantity="1.5", search_token=result["refresh_token"])
        before = list(catalog.transport.requests)
        first = await cart(panel, mutation(0, "add", **sku))
        row, = first["lines"]
        assert row["available"]
        clock.advance(timedelta(seconds=1))
        await api.app[DATABASE].mark_not_found(sku["product_key"], METRO, clock.now())
        await cart(panel, mutation(1, "add", **sku), status=400)
        assert await cart(panel) == {"cart_revision": 1, "lines": [{**row, "available": False}]}
        assert catalog.transport.requests == before


async def test_live_search_token_proves_exact_weighted_sku_and_stales_without_writes(
    open_client, postgres_dsn, clock, tmp_path,
):
    catalog = Catalogue()
    catalog.responses[catalog.search_route(METRO)] = replay_json(200, {"results": [
        {**catalog.product, "unit": "kg", "in_stock": True, "available_for_cart": True},
        {**catalog.product, "ean": "9876543210", "title": "Гречка", "unit": None, "weight": None,
         "in_stock": True, "available_for_cart": True},
    ]})
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    db = api.app[DATABASE]
    async with ingress(api, clock, tmp_path) as panel, ingress(api, clock, tmp_path, peer="172.30.32.2") as direct:
        payload = dict(kind="sku", chain="metro", store_id=METRO, product_key=f"metro:{catalog.ean}", unit="kg",
                       quantity="0.123456789012345678901234567890123456789")
        denied = mutation(0, "add", **payload)
        await cart(direct, status=403)
        await cart(direct, denied, status=403)
        await cart(panel, denied, status=403, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"})
        await cart(panel, denied, status=400, headers={"X-Ingress-Path": "/../not-ingress"})
        async with api.get(PATH) as response:
            assert response.status == 404
        async with api.post(PATH, json=denied) as response:
            assert response.status == 404

        result = await drive(clock, request(panel, "POST", "/products/search", headers=PREFIX,
                                           json={"query": "гречка"}))
        assert {offer["product_key"] for offer in result["offers"]} == {payload["product_key"], "metro:9876543210"}
        baseline = catalog.transport.requests.copy()
        before = await unrelated_data(db)
        await cart(panel, denied, status=400)
        for moved in ({"store_id": OTHER}, {"product_key": "metro:absent"}, {"product_key": "metro:9876543210"},
                      {"search_token": "A" * 32}, {"unit": "pack", "quantity": "2"}):
            await cart(panel, mutation(0, "add", **{**payload, "search_token": result["refresh_token"], **moved}),
                       status=400)

        accepted = mutation(0, "add", **payload, search_token=result["refresh_token"])
        draft = await cart(panel, accepted)
        line, = draft["lines"]
        assert draft["cart_revision"] == 1
        assert line == {**payload, "id": line["id"], "title": catalog.product["title"], "unit": "kg", "available": True}
        await set_enabled(api, False)
        await cart(panel, status=403)
        await cart(panel, mutation(1, "remove", line_id=line["id"]), status=403)
        await set_enabled(api, True)
        assert await cart(panel) == draft

        clock.advance(timedelta(hours=24))
        stale = {"cart_revision": 1, "lines": [{**line, "available": False}]}
        assert await cart(panel) == stale
        assert await cart(panel, accepted) == stale
        await cart(panel, mutation(1, "add", **payload, search_token=result["refresh_token"]), status=400)
        assert await cart(panel) == stale
        assert await unrelated_data(db) == before
        assert catalog.transport.requests == baseline
