import asyncio
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.http import ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.providers.base import Offer
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, MATCHING

from test_eva import STORE as EVA_STORE, locations as eva_locations
from test_price_collection import Catalogue, MEGAMARKET, METRO, OTHER, request, wait_for_scan
from test_providers import replay_json
from test_silpo_account_prices import PRODUCT_KEY, prices
from test_storage import DatabaseProxy
from test_store_discovery import CENTER, drive


PATH = "/products"
PREFIX = {"X-Ingress-Path": "/api/hassio_ingress/example"}


def ingress(api, clock, tmp_path, *, peer="127.0.0.1", catalog_access=None):
    accounts = api.app[ACCOUNTS]
    panel = create_panel(LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path),
                         accounts, api.app[DATABASE], allowed_peer=peer, discovery=api.app[DISCOVERY], clock=clock,
                         matching=api.app[MATCHING], catalog_access=catalog_access)
    return TestClient(TestServer(panel))


async def products(panel, *, status=200, headers=PREFIX, cursor=None):
    async with panel.get(PATH, headers=headers, params={} if cursor is None else {"cursor": cursor}) as response:
        assert response.status == status, await response.text()
        assert response.headers.get("Cache-Control") == "no-store"
        if status == 200:
            return await response.json()


async def ready(api):
    async with asyncio.timeout(15):
        await api.app[DATABASE].wait_ready()


async def test_products_read_only_coverage_and_partial_scan(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    async with ingress(api, clock, tmp_path) as panel:
        empty = await products(panel)
        assert empty.pop("filter_context")
        assert empty == {"enabled": True, "coverage": "no_stores", "offers": [], "categories": [],
                         "stores": [], "next_cursor": None, "observed_at": clock.now().isoformat()}
        await drive(clock, catalog.settings(api, chains=["metro", "megamarket"],
                                            store_overrides={"metro": METRO, "megamarket": MEGAMARKET}))
        last = await wait_for_scan(api, timeout=15)
        assert (await products(panel))["coverage"] == "no_offers"
        watch = await drive(clock, catalog.watch(api, clock))
        await drive(clock, catalog.watch(api, clock, "megamarket"))
        assert (await products(panel))["offers"] == []  # Разовий пошук та стеження самі не спостереження.
        catalog.offer(METRO, price=12345, verbose_stock="running_out")
        catalog.responses[catalog.detail_route(MEGAMARKET)] = replay_json(200, {"changed": True})
        assert await request(api, "POST", "/api/scan") == {"started": True}
        last = await wait_for_scan(api, last, clock=clock, timeout=15)
        attempts = catalog.transport.requests.copy()
        watchlist = await request(api, "GET", "/api/watchlist")
        best = next(item["best"] for item in watchlist if item["id"] == watch["id"])
        data = await products(panel)
        assert data["coverage"] == "known"
        offer, = data["offers"]
        discount = offer["discount"]
        assert discount["verdict"] == "normal" and discount["history_days"] == 0
        assert {key: value for key, value in offer.items()
                if key not in {"discount", "group_key", "family_key", "card_version", "package_version"}} == {
            "chain": "metro", "store_id": METRO, "product_key": watch["product_key"],
            "title": catalog.product["title"], "price": 123.45, "price_scope": "store",
            "size_value": best["size_value"], "size_unit": best["size_unit"],
            "unit_price": best["unit_price"], "unit_price_unit": best["unit_price_unit"],
            "store_name": next(store["name"] for store in data["stores"] if store["chain"] == "metro"),
            "stock": "running_out", "sale_kind": "packaged", "seen_at": best["last_seen"],
            "valid_until": (datetime.fromisoformat(best["last_seen"]) + timedelta(days=1)).isoformat(),
            "promo_from": None, "promo_until": None,
            "category": catalog.product.get("category"),
            "brand": catalog.product.get("brand"),
            "family_title": "Metro Chef Buckwheat · 1000 г",
            "review": None,
        }
        assert {store["chain"]: store.get("error") for store in data["stores"]} == {
            "metro": None, "megamarket": "format_changed",
        }
        assert await products(panel) == data
        assert catalog.transport.requests == attempts
        assert await request(api, "GET", "/api/watchlist") == watchlist
        assert await wait_for_scan(api) == last


async def test_products_expiry_exact_store_and_cursor(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    database = api.app[DATABASE]
    now = clock.now()
    base = Offer("metro", METRO, "store", "sku", "Тестова крупа", Decimal("22.50"),
                 "https://example.invalid/synthetic", "in_stock", now, card_price=Decimal("9.90"))

    async def record(sku, at=now, **fields):
        await database.record_observation(replace(base, product_id=sku, seen_at=at, **fields), at)

    promotion_end = now + timedelta(minutes=5)
    await record("sku00", promotion_ends_at=promotion_end)
    for idx in range(1, 26):
        await record(f"sku{idx:02d}")
    await record("other", store_id=OTHER)
    await record("unknown", stock="unknown")
    await record("out", stock="out_of_stock")
    await record("removed")
    await database.mark_not_found("metro:removed", METRO, now)
    await record("expired", now - timedelta(days=1))
    await record("future", now + timedelta(seconds=1))
    await record("ended", promotion_ends_at=now)
    await database.remember_products([replace(base, product_id="unobserved")])
    attempts = catalog.transport.requests.copy()
    async with ingress(api, clock, tmp_path) as panel:
        first = await products(panel)
        assert len(first["offers"]) == 24
        second = await products(panel, cursor=first["next_cursor"])
        assert second["next_cursor"] is None
        assert [offer["product_key"] for offer in first["offers"] + second["offers"]] == [
            f"metro:sku{idx:02d}" for idx in range(26)
        ]
        assert {offer["price"] for offer in first["offers"]} == {22.50}
        assert first["offers"][0]["valid_until"] == promotion_end.isoformat()
        clock.advance(timedelta(minutes=5))
        assert "metro:sku00" not in {offer["product_key"] for offer in (await products(panel))["offers"]}
        assert catalog.transport.requests == attempts
        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        switched_at = catalog.transport.requests.copy()
        await products(panel, cursor=first["next_cursor"], status=409)
        changed = await products(panel)
        offer, = changed["offers"]
        assert (offer["store_id"], offer["product_key"]) == (OTHER, "metro:other")
        assert catalog.transport.requests == switched_at


async def test_products_exclude_real_account_fallback(prices, clock, tmp_path):
    await prices.connect()
    async with ingress(prices.client, clock, tmp_path) as panel:
        prices.provider(503)
        prices.mcp.items = [prices.mcp.matching(basePrice=64.90, available=True)]
        await prices.scan()
        assert await prices.history() == [64.90]
        attempts = prices.replay.mcp_request_starts.copy()
        assert (await products(panel))["offers"] == []
        assert prices.replay.mcp_request_starts == attempts

        prices.provider(price=58.90, stock=None)
        await prices.scan()
        offer, = (await products(panel))["offers"]
        assert (offer["product_key"], offer["price"], offer["stock"]) == (PRODUCT_KEY, 58.90, "in_stock")

        prices.provider(503)
        prices.mcp.items = [prices.mcp.matching(basePrice=58.90, available=True)]
        await prices.scan()
        assert await prices.history() == [58.90]
        # Та сама ціна з акаунта не подовжує строк раніше підтвердженої публічної пропозиції.
        retained, = (await products(panel))["offers"]
        assert (retained["price"], retained["seen_at"], retained["valid_until"]) == (
            offer["price"], offer["seen_at"], offer["valid_until"],
        )
        clock.advance(datetime.fromisoformat(offer["valid_until"]) - clock.now())
        assert (await products(panel))["offers"] == []


async def test_products_chain_price_does_not_transfer_stock(open_client, postgres_dsn, clock, tmp_path):
    transport = ReplayTransport(eva_locations())
    api = await open_client(postgres_dsn, transport=transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, request(api, "POST", "/api/settings", json={**CENTER, "chains": ["eva"]}))
    await wait_for_scan(api, timeout=15)
    stores = (await request(api, "GET", "/api/stores?chain=eva&all=true"))["stores"]
    other = next(store["store_id"] for store in stores if store["store_id"] != EVA_STORE.store_id)
    database = api.app[DATABASE]
    now = clock.now()
    offer = Offer("eva", other, "chain", "chain-stock", "Тестова крупа", Decimal("10.00"),
                  "https://example.invalid/synthetic", "in_stock", now)
    await database.record_observation(offer, now)
    async with ingress(api, clock, tmp_path) as panel:
        assert (await products(panel))["offers"] == []
        await drive(clock, request(api, "POST", "/api/settings", json={"store_overrides": {"eva": other}}))
        observed, = (await products(panel))["offers"]
        assert (observed["store_id"], observed["stock"], observed["price_scope"]) == (other, "in_stock", "chain")


async def test_product_compare_drops_response_after_selected_store_changes(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    now = clock.now()
    base = Offer("metro", METRO, "store", catalog.ean, "Тестова крупа", Decimal(100),
                 "https://example.invalid/product", "in_stock", now, ean=catalog.ean)
    await api.app[DATABASE].record_observation(base, now)
    identity = {"chain": "metro", "store_id": METRO, "product_key": base.product_key}
    compare = f"{PATH}/compare"
    baseline = len(catalog.transport.requests)

    async with ingress(api, clock, tmp_path) as panel:
        async with api.post(compare, json=identity) as response:
            assert response.status == 404
        async with panel.post(compare, headers=PREFIX, json={**identity, "query": "інший товар"}) as response:
            assert response.status == 400
        assert len(catalog.transport.requests) == baseline

        route = catalog.detail_route(METRO)
        detail = catalog.responses[route]
        started = asyncio.Event()
        reply = asyncio.get_running_loop().create_future()

        async def held_response():
            started.set()
            return await reply

        async def compare_original():
            async with panel.post(compare, headers=PREFIX, json=identity) as response:
                assert response.status == 409, await response.text()
                assert response.headers["Cache-Control"] == "no-store"
                assert await response.json() == {"error": "selection_changed"}

        clock.advance(timedelta(seconds=1))
        exchange = held_response()
        catalog.responses[route] = exchange
        pending = asyncio.create_task(compare_original())
        try:
            async with asyncio.timeout(10):
                await started.wait()
                await catalog.settings(api, store_overrides={"metro": OTHER})
                reply.set_result(detail)
                await pending
        finally:
            pending.cancel()
            reply.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            if not started.is_set():
                exchange.close()
    assert catalog.transport.requests[baseline:].count(route) == 1


async def test_products_live_policy_security_and_database_failure(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        api = await open_client(proxy.dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
        await ready(api)
        async with ingress(api, clock, tmp_path) as panel, ingress(api, clock, tmp_path, peer="172.30.32.2") as direct:
            async with panel.get("/", headers=PREFIX) as page:
                assert '<base href="/api/hassio_ingress/example/">' in await page.text()
            async with api.get(PATH) as response:
                assert response.status == 404
            await products(direct, status=403)
            await products(panel, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"}, status=403)
            await products(panel, cursor="invalid", status=400)
            policy = (await request(api, "GET", "/api/settings"))["policy"]
            assert policy["global"]["products_enabled"]["value"] is True

            async def set_enabled(value):
                current = (await request(api, "GET", "/api/settings"))["policy"]
                return await request(api, "POST", "/api/settings", json={"policy": {
                    "schema_version": current["schema_version"], "revision": current["revision"],
                    "values": {"products_enabled": value},
                }})

            history = f"{PATH}/history"
            identity = {"chain": "metro", "store_id": METRO, "product_key": "metro:sku", "days": "14"}
            async with api.get(history, params=identity) as response:
                assert response.status == 404
            async with panel.get(history, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"}, params=identity) as response:
                assert response.status == 403
                assert response.headers["Cache-Control"] == "no-store"
            async with panel.get(history, headers=PREFIX, params={**identity, "days": "16"}) as response:
                assert response.status == 400
            await set_enabled(False)
            assert await products(panel) == {"enabled": False}
            async with panel.get(history, headers=PREFIX, params=identity) as response:
                assert response.status == 403
                assert response.headers["Cache-Control"] == "no-store"
            assert await request(panel, "GET", "/recipes") == []
            assert await request(panel, "GET", "/api/accounts")
            await set_enabled(None)
            assert (await products(panel))["enabled"] is True
            await proxy.disconnect()
            await products(panel, status=503)
            async with panel.get(history, headers=PREFIX, params=identity) as response:
                assert response.status == 503
                assert response.headers["Cache-Control"] == "no-store"
            assert not catalog.transport.requests
