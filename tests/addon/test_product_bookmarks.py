import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE

from test_price_collection import Catalogue, METRO, OTHER, request, scan, wait_for_scan
from test_product_panel import PREFIX, ingress, products, ready
from test_retention import patch
from test_silpo_account_prices import PRODUCT_KEY, prices  # noqa: F401
from test_storage import DatabaseProxy
from test_store_discovery import drive

PATH = "/products/bookmarks"
KEY = "metro:saved-sku"


async def bookmarks(panel, method="GET", *, status=200, headers=PREFIX, **kwargs):
    async with panel.request(method, PATH, headers=headers, **kwargs) as response:
        assert response.status == status, await response.text()
        assert response.headers.get("Cache-Control") == "no-store"
        if status == 200:
            return await response.json()


async def unrelated_data(database):
    async with database.acquire() as connection:
        return await connection.fetchrow("""
            SELECT (SELECT count(*) FROM watches) AS watches,
                   (SELECT count(*) FROM watch_sources) AS watch_sources,
                   (SELECT count(*) FROM watch_products) AS watch_products,
                   (SELECT count(*) FROM purchases) AS purchases,
                   (SELECT count(*) FROM plans) AS plans,
                   (SELECT count(*) FROM personal_offers) AS personal_offers,
                   (SELECT jsonb_agg(to_jsonb(p) ORDER BY product_key, scope_id, day) FROM prices p) AS prices
            """)


async def test_bookmarks_concurrent_save_store_change_and_restart(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()

    async def start():
        api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
        await ready(api)
        return api

    api = await start()
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    last = await wait_for_scan(api, timeout=15)
    limit = {"history_retention_days": 180}
    await patch(api, limit, confirmation=limit)
    await scan(api, clock, last)
    database = api.app[DATABASE]
    now = clock.now()
    sku = Offer("metro", METRO, "store", "saved-sku", "Тестова крупа", Decimal("22.50"),
                "https://example.invalid/synthetic", "running_out", now, card_price=Decimal("9.90"))
    other = replace(sku, store_id=OTHER, price=Decimal("30.75"))
    await database.record_observation(sku, now)
    await database.record_observation(other, now)
    payload = {"product_key": KEY}
    async with ingress(api, clock, tmp_path) as panel:
        baseline = catalog.transport.requests.copy()
        before = await unrelated_data(database)
        assert await bookmarks(panel) == {"bookmarks": [], "observed_at": now.isoformat()}
        assert await bookmarks(panel, params=payload) == {"saved": False}
        assert await asyncio.gather(*(bookmarks(panel, "POST", json=payload) for _ in range(12))) == [
            {"saved": True}
        ] * 12
        assert await bookmarks(panel, params=payload) == {"saved": True}
        data = await bookmarks(panel)
        offer, = (await products(panel))["offers"]
        listed = {field: value for field, value in offer.items()
                  if field not in {"group_key", "brand", "family_key", "family_title", "review"}}
        assert data == {"bookmarks": [{"product_key": KEY, "saved_at": now.isoformat(), "title": sku.title,
                                       "offers": [{**listed, "discount": None}]}], "observed_at": now.isoformat()}
        assert (offer["store_id"], offer["price"]) == (METRO, 22.50)
        original_group = offer["group_key"]
        assert await unrelated_data(database) == before
        assert catalog.transport.requests == baseline

        clock.advance(timedelta(seconds=1))
        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        selected_at = clock.now()
        renamed = replace(other, title="Крупа з новою назвою", seen_at=selected_at)
        await database.record_observation(renamed, selected_at)
        assert await bookmarks(panel, "POST", json=payload) == {"saved": True}
        row, = (await bookmarks(panel))["bookmarks"]
        assert (row["saved_at"], row["title"]) == (now.isoformat(), renamed.title)
        offer, = row["offers"]
        assert (offer["store_id"], offer["price"]) == (OTHER, 30.75)
        current, = (await products(panel))["offers"]
        assert current["group_key"] == original_group
        await database.mark_not_found(KEY, OTHER, clock.now())
        row, = (await bookmarks(panel))["bookmarks"]
        assert (row["title"], row["offers"]) == (renamed.title, [])
    await api.close()

    restarted = await start()
    database = restarted.app[DATABASE]
    async with ingress(restarted, clock, tmp_path) as panel:
        assert await bookmarks(panel, params=payload) == {"saved": True}
        assert (await bookmarks(panel))["bookmarks"] == [row]
        clock.advance(timedelta(days=400))
        await database.prune_history_batch(clock.now())
        assert await database.product_identity(KEY) == ("metro", "saved-sku", None)
        baseline = catalog.transport.requests.copy()
        before = await unrelated_data(database)
        assert before["prices"] is None
        assert await bookmarks(panel, "POST", json=payload) == {"saved": True}
        assert (await bookmarks(panel))["bookmarks"] == [row]
        for _ in range(2):
            assert await bookmarks(panel, "DELETE", json=payload) == {"saved": False}
        assert await bookmarks(panel, params=payload) == {"saved": False}
        assert not (await bookmarks(panel))["bookmarks"]
        await database.prune_history_batch(clock.now())
        assert await database.product_identity(KEY) is None
        await bookmarks(panel, "POST", json=payload, status=404)
        assert await unrelated_data(database) == before
        assert catalog.transport.requests == baseline


async def test_bookmarks_hide_account_fallback(prices, clock, tmp_path):
    await prices.connect()
    prices.provider(503)
    prices.mcp.items = [prices.mcp.matching(basePrice=64.90, available=True)]
    await prices.scan()
    assert await prices.history() == [64.90]
    attempts = prices.replay.mcp_request_starts.copy()
    async with ingress(prices.client, clock, tmp_path) as panel:
        assert await bookmarks(panel, "POST", json={"product_key": PRODUCT_KEY}) == {"saved": True}
        row, = (await bookmarks(panel))["bookmarks"]
        assert row["product_key"] == PRODUCT_KEY and row["offers"] == []
    assert prices.replay.mcp_request_starts == attempts


async def test_bookmarks_protected_and_fail_without_fake_state(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        api = await open_client(proxy.dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
        await ready(api)
        database = api.app[DATABASE]
        await database.remember_products([Offer("metro", METRO, "store", "saved-sku", "Тестова крупа", Decimal("1"),
                                                "https://example.invalid/synthetic", "unknown", clock.now())])
        payload = {"product_key": KEY}

        async def enable(value):
            policy = (await request(api, "GET", "/api/settings"))["policy"]
            await request(api, "POST", "/api/settings", json={"policy": {
                "schema_version": policy["schema_version"], "revision": policy["revision"],
                "values": {"products_enabled": value},
            }})

        async with ingress(api, clock, tmp_path) as panel, ingress(api, clock, tmp_path, peer="172.30.32.2") as direct:
            for method in ("GET", "POST", "DELETE"):
                kwargs = {"params": payload} if method == "GET" else {"json": payload}
                for path in (PATH, "/api" + PATH):
                    async with api.request(method, path, **kwargs) as response:
                        assert response.status == 404
                await bookmarks(direct, method, status=403, **kwargs)
                await bookmarks(panel, method, status=403, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"}, **kwargs)
                await bookmarks(panel, method, status=400, headers={"X-Ingress-Path": "//elsewhere"}, **kwargs)
            for forged in ({**payload, "store_id": OTHER}, {**payload, "title": "Підміна"}, {"product_key": [KEY]}, {}):
                await bookmarks(panel, "POST", json=forged, status=400)
            await bookmarks(panel, "GET", params=[("product_key", KEY), ("product_key", "metro:other")], status=400)
            await bookmarks(panel, "POST", json=payload, params={"title": "Підміна"}, status=400)
            assert await bookmarks(panel, params=payload) == {"saved": False}
            assert await bookmarks(panel, "POST", json=payload) == {"saved": True}
            assert (await bookmarks(panel))["bookmarks"] == [
                {"product_key": KEY, "title": "Тестова крупа", "saved_at": clock.now().isoformat(), "offers": []},
            ]
            await bookmarks(panel, "DELETE", json={**payload, "store_id": OTHER}, status=400)
            await enable(False)
            await bookmarks(panel, status=403)
            await bookmarks(panel, params=payload, status=403)
            await bookmarks(panel, "POST", json=payload, status=403)
            await bookmarks(panel, "DELETE", json=payload, status=403)
            await enable(None)
            assert await bookmarks(panel, params=payload) == {"saved": True}
            await proxy.disconnect()
            await bookmarks(panel, status=503)
            await bookmarks(panel, params=payload, status=503)
            await bookmarks(panel, "POST", json=payload, status=503)
            await bookmarks(panel, "DELETE", json=payload, status=503)
            assert not catalog.transport.requests
