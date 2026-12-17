from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from price_radar.app.providers.base import ReviewAggregate
from price_radar.app.server import DATABASE, DISCOVERY

from test_price_collection import Catalogue, METRO, OTHER, request
from test_product_panel import PREFIX
from test_product_panel_filters import catalog_get, metro_offer
from test_product_panel_search import MILK, configure, ingress, search
from test_providers import replay_json
from test_silpo import LOCAL, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_store_discovery import drive


async def test_public_review_is_sku_specific_and_refresh_cannot_restore_it(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    rated = {**fixture("product"), "title": "Тестове молоко 900 г", "displayRatio": "900г", "stock": 3,
             "guestProductRating": 4.8, "guestProductRatingCount": 176}
    sibling = {**rated, "externalProductId": 123456, "guestProductRatingCount": 0}
    route = search_route(LOCAL, MILK, 20)
    detail = detail_route(LOCAL, rated["externalProductId"])
    key = f"silpo:{rated['externalProductId']}"
    catalogue.responses.update({**catalog(), control(LOCAL): catalog_ready(LOCAL), detail: replay_json(200, rated)})
    catalogue.responses[route] = replay_json(200, {"items": [rated, sibling]})
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, chains=["silpo"], store_overrides={"silpo": LOCAL})
    db, discovery = api.app[DATABASE], api.app[DISCOVERY]
    store, = await discovery.selected_stores(refresh=False)

    async with ingress(api, clock, tmp_path) as panel:
        initial = await drive(clock, search(panel, {"query": MILK}))
        snapshot = {row["product_key"]: row for row in initial["offers"]}
        expected = {"mean": 4.8, "count": 176, "source": "Сільпо", "observed_at": snapshot[key]["seen_at"]}
        assert snapshot[key]["review"] == expected
        assert snapshot["silpo:123456"]["review"] is None

        async def refresh():
            return await request(panel, "POST", "/products/search/refresh", headers=PREFIX,
                                 json={"token": initial["refresh_token"]})

        old_offer = await drive(clock, discovery.registry["silpo"].provider.fetch_offer(store, str(rated["externalProductId"])))
        await db.record_observation(old_offer, clock.now())
        expected["observed_at"] = old_offer.seen_at.isoformat()
        grid, = (await catalog_get(panel, chain="silpo", category=old_offer.category))["offers"]
        assert grid["review"] == expected
        assert {row["product_key"]: row["review"] for row in (await refresh())["offers"]}[key] == expected

        replacement = {**rated, "title": "Тестове молоко 500 г", "displayRatio": "500г", "guestProductRating": 3.2}
        catalogue.responses[route] = replay_json(200, {"items": [replacement]})
        newer = await drive(clock, search(panel, {"query": MILK}))
        assert newer["offers"][0]["review"]["mean"] == 3.2
        assert all(row["review"] is None for row in (await refresh())["offers"])

        catalogue.responses[route] = replay_json(200, {"items": [{**rated, "guestProductRatingCount": 0}]})
        no_review = await drive(clock, search(panel, {"query": MILK}))
        assert no_review["offers"][0]["review"] is None
        await db.record_observation(old_offer, clock.now())  # Запізнілий запис справжнього старого спостереження.
        assert (await catalog_get(panel))["offers"][0]["review"] is None
        assert all(row["review"] is None for row in (await refresh())["offers"])


async def test_review_is_one_public_publisher_pool_and_expires(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    now = clock.now()
    aged = now - timedelta(days=30)
    old = metro_offer(aged, "expired", 45, review=ReviewAggregate(Decimal("4.0"), 9))
    valid = metro_offer(now, "valid", 45, review=ReviewAggregate(Decimal("4.5"), 12))
    await db.record_observation(old, now)
    await db.record_observation(valid, now)
    await db.record_observation(replace(valid, store_id=OTHER), now)
    clock.advance(timedelta(seconds=1))
    account = replace(valid, store_id=OTHER, seen_at=clock.now(), review=ReviewAggregate(Decimal("5"), 100))
    await db.record_observation(account, clock.now(), from_mcp=True)
    async with ingress(api, clock, tmp_path) as panel:
        attempts = catalogue.transport.requests.copy()
        rows = {row["product_key"]: row["review"] for row in (await catalog_get(panel))["offers"]}
        assert rows == {old.product_key: None, valid.product_key: {
            "mean": 4.5, "count": 12, "source": "zakaz", "observed_at": now.isoformat(),
        }}
        assert catalogue.transport.requests == attempts
