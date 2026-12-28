import asyncio
from datetime import timedelta
from decimal import Decimal

from price_radar.app.http import ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE
from test_need_matching import NEED, WATCHLIST, need_catalog, search_route, todo_need
from test_price_collection import METRO, OTHER, request, scan, wait_for_scan
from test_product_panel import PREFIX, ingress, ready
from test_receipt_import import receipt
from test_silpo_account_prices import LOCAL, PRODUCT_KEY, prices
from test_storage import DatabaseProxy
from test_store_discovery import drive

PATH = "/products/watches"
BOOKMARKS = "/products/bookmarks"
OFFER_FIELDS = {
    "chain", "store_id", "store_name", "product_key", "title", "price", "price_scope", "stock", "sale_kind",
    "size_value", "size_unit", "unit_price", "unit_price_unit", "seen_at", "valid_until", "category", "discount",
    "promo_from", "promo_until",
}


async def panel_request(panel, method="GET", path=PATH, *, status=200, headers=PREFIX, **kwargs):
    async with panel.request(method, path, headers=headers, **kwargs) as response:
        assert response.status == status, await response.text()
        assert response.headers["Cache-Control"] == "no-store"
        if status == 200:
            return await response.json()
        if status == 204:
            assert await response.read() == b""


async def test_watch_prices_and_mutations_share_ha_state(open_client, postgres_dsn, clock, tmp_path, need_catalog):
    catalog = need_catalog
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    last = await wait_for_scan(api)
    product = await drive(clock, catalog.watch(api, clock))
    product_action = {"kind": "product", "product_key": product["product_key"]}
    async with ingress(api, clock, tmp_path) as panel:
        attempts = catalog.transport.requests.copy()
        assert await panel_request(panel) == {
            "observed_at": clock.now().isoformat(),
            "watches": [{**product, "offer": None, "alternatives": []}],
        }
        assert await panel_request(panel, "POST", json=product_action) == {"id": product["id"]}
        # Спільний ключ один, але планувальник шукає за написанням першого запису.
        alternate = NEED["query"].upper()
        for store in (METRO, OTHER):
            catalog.responses[search_route(store, alternate)] = catalog.responses[catalog.search_route(store)]
        need, duplicate = await asyncio.gather(
            panel_request(panel, "POST", json=NEED),
            panel_request(panel, "POST", json={**NEED, "query": f"  {alternate}  "}),
        )
        assert duplicate == need
        assert {row["id"] for row in await request(api, "GET", WATCHLIST)} == {product["id"], need["id"]}
        assert (await panel_request(panel, path=BOOKMARKS))["bookmarks"] == []
        assert catalog.transport.requests == attempts
        assert await wait_for_scan(api) == last

        catalog.offer(METRO, price=12345, title=product["title"],
                      discount={"status": True, "old_price": 15000, "due_date": "2025-01-23"})
        last = await drive(clock, scan(api, clock, last))
        tracked, needed = (await panel_request(panel))["watches"]
        offer = tracked["offer"]
        key = product["product_key"]
        assert offer.keys() == OFFER_FIELDS
        assert (offer["product_key"], offer["store_id"], offer["price"]) == (key, METRO, 123.45)
        assert (offer["promo_from"], offer["promo_until"]) == (None, "2025-01-23")
        assert needed["offer"] == offer
        assert needed["alternatives"] == [{"product_key": key, "title": offer["title"]}]

        attempts = catalog.transport.requests.copy()
        reject = f"{PATH}/{need['id']}/reject"
        await panel_request(panel, "POST", reject, json={"product_key": "metro:missing"}, status=404)
        await panel_request(panel, "POST", f"{PATH}/{product['id']}/reject", json={"product_key": key}, status=404)
        for _ in range(2):
            await panel_request(panel, "POST", reject, json={"product_key": key}, status=204)
        assert (await request(api, "GET", WATCHLIST))[1]["candidates"] == []
        tracked, needed = (await panel_request(panel))["watches"]
        assert needed["offer"] is None and needed["alternatives"] == []
        assert tracked["offer"] == offer  # Відхилення кандидата не прибирає окреме стеження за SKU.
        assert catalog.transport.requests == attempts
        assert await wait_for_scan(api) == last

        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        tracked = (await panel_request(panel))["watches"][0]
        assert tracked["id"] == product["id"] and tracked["offer"] is None
        catalog.offer(OTHER, price=16890, title=product["title"])
        last = await drive(clock, scan(api, clock, last))
        tracked = (await panel_request(panel))["watches"][0]
        assert (tracked["offer"]["store_id"], tracked["offer"]["price"]) == (OTHER, 168.90)

        catalog.offer(OTHER, price=10000, title=product["title"], available_for_cart=False)
        await drive(clock, scan(api, clock, last))
        assert (await panel_request(panel))["watches"][0]["offer"] is None

        clock.advance(timedelta(seconds=1))
        now = clock.now()
        ends = now + timedelta(minutes=1)
        await api.app[DATABASE].record_observation(
            Offer("metro", OTHER, "store", catalog.ean, product["title"], Decimal("11.25"), "",
                  "in_stock", now, promotion_ends_at=ends),
            now,
        )
        tracked = (await panel_request(panel))["watches"][0]
        assert (tracked["offer"]["price"], tracked["offer"]["valid_until"]) == (11.25, ends.isoformat())
        clock.advance(ends - clock.now())
        assert (await panel_request(panel))["watches"][0]["offer"] is None

        await request(api, "DELETE", f"{WATCHLIST}/{need['id']}", status=204)
        await panel_request(panel, "POST", BOOKMARKS, json={"product_key": key})
        await panel_request(panel, "DELETE", f"{PATH}/{product['id']}", json={}, status=204)
        assert await request(api, "GET", WATCHLIST) == []
        assert (await panel_request(panel))["watches"] == []
        assert [b["product_key"] for b in (await panel_request(panel, path=BOOKMARKS))["bookmarks"]] == [key]


async def test_watch_omits_account_fallback_and_card_data(prices, clock, tmp_path):
    await prices.connect()
    async with ingress(prices.client, clock, tmp_path) as panel:
        prices.provider(503)
        prices.mcp.items = [prices.mcp.matching(basePrice=64.90, available=True)]
        await prices.scan()
        tracked, = await request(prices.client, "GET", WATCHLIST)
        assert tracked["best"]["price"] == 64.90
        attempts = prices.replay.requests.copy(), prices.replay.mcp_request_starts.copy()
        watch, = (await panel_request(panel))["watches"]
        assert watch["id"] == tracked["id"] and watch["offer"] is None
        assert (prices.replay.requests, prices.replay.mcp_request_starts) == attempts

        prices.provider(price=58.90, stock=None)
        await prices.scan()
        watch, = (await panel_request(panel))["watches"]
        assert watch["offer"].keys() == OFFER_FIELDS
        assert (watch["offer"]["product_key"], watch["offer"]["store_id"], watch["offer"]["price"]) == (
            PRODUCT_KEY, LOCAL, 58.90,
        )

        public = watch["offer"]
        prices.provider(503)
        prices.mcp.items = [prices.mcp.matching(basePrice=58.90, available=True)]
        await prices.scan()
        watch, = (await panel_request(panel))["watches"]
        # MCP не оновлює час, наявність або ціну вже підтвердженої публічної пропозиції.
        assert watch["offer"] == public


async def test_watch_sources_are_shared_without_purchase_or_scan(open_client, postgres_dsn, clock, tmp_path):
    transport = ReplayTransport({})
    api = await open_client(postgres_dsn, transport=transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    for day, number in ((clock.today() - timedelta(days=14), 1), (clock.today(), 2)):
        await request(api, "POST", "/api/receipts", json={"text": receipt(day, number, "Кефір 900г 72.00 А")})
    await todo_need(api, present=True)
    async with ingress(api, clock, tmp_path) as panel:
        before = (await panel_request(panel))["watches"]
        learned = next(watch for watch in before if watch["sources"] == ["receipt"])
        compared = next(watch for watch in await request(api, "GET", WATCHLIST) if watch["id"] == learned["id"])
        assert compared["purchase"]["count"] == 2
        assert learned == {"id": compared["id"], "title": compared["title"], "kind": "need", "product_key": None,
                           "sources": ["receipt"], "offer": None, "alternatives": []}
        todo = next(watch for watch in before if watch["sources"] == ["todo"])
        assert await panel_request(panel, "POST", json=NEED) == {"id": todo["id"]}
        watches = {row["id"]: row for row in await request(api, "GET", WATCHLIST)}
        assert watches[todo["id"]]["sources"] == ["manual", "todo"]
        await todo_need(api, present=False)
        assert (await panel_request(panel))["watches"][-1]["sources"] == ["manual"]
        await todo_need(api, present=True)
        await panel_request(panel, "DELETE", f"{PATH}/{todo['id']}", json={}, status=204)
        await todo_need(api, present=True)
        assert (await panel_request(panel))["watches"] == [learned]
        assert await panel_request(panel, "POST", json=NEED) == {"id": todo["id"]}
        restored = (await panel_request(panel))["watches"][-1]
        assert restored["sources"] == ["manual"]
        assert (await panel_request(panel, path=BOOKMARKS))["bookmarks"] == []
        assert not transport.requests


async def test_watch_ingress_rejects_invalid_requests_without_writes(open_client, postgres_dsn, clock, tmp_path):
    transport = ReplayTransport({})
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        api = await open_client(proxy.dsn, transport=transport, scan_times=("01:00",), data_dir=tmp_path)
        await ready(api)
        async with ingress(api, clock, tmp_path) as panel, ingress(api, clock, tmp_path, peer="172.30.32.2") as direct:
            async with api.get(PATH) as response:
                assert response.status == 404
            await panel_request(direct, "POST", json=NEED, status=403)
            await panel_request(panel, "POST", json=NEED, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"}, status=403)
            await panel_request(panel, "POST", json=NEED, headers={"X-Ingress-Path": "//unsafe"}, status=400)
            await panel_request(panel, params={"scan": "true"}, status=400)
            await panel_request(panel, "POST", json=NEED, params={"scan": "true"}, status=400)
            await panel_request(panel, "POST", data="{}", status=415)
            await panel_request(panel, "POST", data='{"kind":"need","query":"гречка","query":"сир"}',
                                headers={**PREFIX, "Content-Type": "application/json"}, status=400)
            for invalid in ([], {"query": "гречка"}, {**NEED, "source": "todo"}, {**NEED, "query": "а\nб"},
                            {**NEED, "query": " "}, {**NEED, "query": "а" * 151},
                            {"kind": "product", "product_key": "unknown:sku"},
                            {"kind": "product", "product_key": "metro:bad\x00sku"}):
                await panel_request(panel, "POST", json=invalid, status=400)
            await panel_request(panel, "POST", json={"kind": "product", "product_key": "metro:missing"}, status=404)
            await panel_request(panel, "DELETE", f"{PATH}/1", status=415)
            await panel_request(panel, "DELETE", f"{PATH}/1", json={"source": "todo"}, status=400)
            await panel_request(panel, "DELETE", f"{PATH}/1", json={}, status=404)
            await panel_request(panel, "DELETE", f"{PATH}/9223372036854775808", json={}, status=400)
            await panel_request(panel, "POST", f"{PATH}/1/reject", json={"product_key": "metro:x", "offer": {}}, status=400)
            assert await request(api, "GET", WATCHLIST) == []
            kept = await panel_request(panel, "POST", json=NEED)
            policy = (await request(api, "GET", "/api/settings"))["policy"]
            await request(api, "POST", "/api/settings", json={"policy": {
                "schema_version": policy["schema_version"], "revision": policy["revision"],
                "values": {"products_enabled": False},
            }})
            await panel_request(panel, status=403)
            await panel_request(panel, "DELETE", f"{PATH}/{kept['id']}", json={}, status=403)
            policy = (await request(api, "GET", "/api/settings"))["policy"]
            await request(api, "POST", "/api/settings", json={"policy": {
                "schema_version": policy["schema_version"], "revision": policy["revision"],
                "values": {"products_enabled": None},
            }})
            assert (await panel_request(panel))["watches"][0]["id"] == kept["id"]
            await proxy.disconnect()
            await panel_request(panel, status=503)
            assert not transport.requests
