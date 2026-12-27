import asyncio
import json
from datetime import datetime, timedelta
from urllib.parse import urlencode

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, IMAGES, MATCHING, REFERENCE_SESSION

from test_price_collection import Catalogue, MEGAMARKET, METRO, OTHER, request, wait_for_scan
from test_product_panel import PREFIX, products, ready
from test_providers import ROOT, replay_json
from test_silpo import LOCAL, catalog, catalog_ready, control, fixture, search_route
from test_silpo_account_prices import prices  # noqa: F401 - pytest fixture
from test_store_discovery import drive

PATH = "/products/search"
MILK = "молоко"


def ingress(api, clock, tmp_path):
    accounts = api.app[ACCOUNTS]
    return TestClient(TestServer(create_panel(
        LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path), accounts, api.app[DATABASE],
        allowed_peer="127.0.0.1", matching=api.app[MATCHING], discovery=api.app[DISCOVERY], clock=clock,
        images=api.app[IMAGES], reference_session=api.app[REFERENCE_SESSION],
    )))


async def search(panel, body, *, status=200, **kwargs):
    async with panel.post(PATH, headers={**PREFIX, "Content-Type": "application/json", **kwargs},
                          data=json.dumps(body)) as reply:
        assert reply.status == status, await reply.text()
        assert reply.headers.get("Cache-Control") == "no-store"
        if status in {200, 409}:
            return await reply.json()


def zakaz_search(store, query=MILK):
    return "GET", f"{ROOT}{store}/products/search/?{urlencode({'q': query})}"


async def configure(api, clock, catalog_data, **settings):
    await ready(api)
    await drive(clock, catalog_data.settings(api, **settings))
    return await wait_for_scan(api, timeout=15)


async def set_enabled(api, enabled):
    policy = (await request(api, "GET", "/api/settings"))["policy"]
    await request(api, "POST", "/api/settings", json={"policy": {
        "schema_version": policy["schema_version"], "revision": policy["revision"],
        "values": {"products_enabled": enabled},
    }})


async def test_search_validation_and_empty_intersection_never_call_provider(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    last = await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    attempts = catalogue.transport.requests.copy()
    async with ingress(api, clock, tmp_path) as panel:
        for invalid in (None, [], {}, {"query": 12}, {"query": "  "}, {"query": "м" * 151},
                        {"query": "мо\nлоко"}, {"query": "молоко\x00"}, {"query": "\n\t"},
                        {"query": MILK, "chains": None}, {"query": MILK, "chains": "metro"},
                        {"query": MILK, "chains": ["metro", []]}, {"query": MILK, "chains": ["unknown"]},
                        {"query": MILK, "store_id": OTHER}):
            await search(panel, invalid, status=400)
        for chains in ([], ["silpo"]):
            result = await search(panel, {"query": MILK, "chains": chains})
            assert result["enabled"] is True and result["offers"] == result["stores"] == []
        await search(panel, {"query": MILK}, status=403, **{"Sec-Fetch-Site": "cross-site"})
        async with api.post(PATH, json={"query": MILK}) as response:
            assert response.status == 404
        await set_enabled(api, False)
        assert (await search(panel, {"query": MILK}))["enabled"] is False
    assert catalogue.transport.requests == attempts
    assert await wait_for_scan(api) == last


async def test_search_distinguishes_empty_unknown_stock_and_exhausted_retries(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    milk = {**fixture("product"), "externalProductId": 123456, "title": "Тестове молоко 900 г",
            "displayRatio": "900г", "stock": None}
    silpo_route = search_route(LOCAL, MILK, 20)
    timeout_route = zakaz_search(MEGAMARKET)
    empty_route = zakaz_search(METRO)
    catalogue.responses.update({
        **catalog(), control(LOCAL): catalog_ready(LOCAL), silpo_route: replay_json(200, {"items": [milk]}),
        timeout_route: TimeoutError(), empty_route: replay_json(200, {"results": []}),
    })
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    last = await configure(api, clock, catalogue, chains=["silpo", "metro", "megamarket"],
                           store_overrides={"silpo": LOCAL, "metro": METRO, "megamarket": MEGAMARKET})
    start = len(catalogue.transport.requests)
    async with ingress(api, clock, tmp_path) as panel:
        assert (await products(panel))["offers"] == []
        assert len(catalogue.transport.requests) == start
        data = await drive(clock, search(panel, {"query": f"\t {MILK} \n"}))
        assert data["enabled"] is True
        assert {row["chain"]: (row["store_id"], row["status"], row.get("error")) for row in data["stores"]} == {
            "silpo": (LOCAL, "results", None), "metro": (METRO, "empty", None),
            "megamarket": (MEGAMARKET, "incomplete", "unavailable"),
        }
        offer, = data["offers"]
        assert offer.pop("photo_token")
        seen_at = datetime.fromisoformat(offer["seen_at"])
        assert {key: value for key, value in offer.items() if key not in {"group_key", "family_key"}} == {
            "chain": "silpo", "store_id": LOCAL,
            "store_name": next(s["name"] for s in data["stores"] if s["chain"] == "silpo"),
            "product_key": "silpo:123456", "title": milk["title"], "price": milk["price"], "price_scope": "store",
            "size_value": 900, "size_unit": "g", "unit_price": 182.22, "unit_price_unit": "kg",
            "stock": "unknown", "sale_kind": "packaged",
            "seen_at": seen_at.isoformat(), "valid_until": (seen_at + timedelta(days=1)).isoformat(),
            "category": "grechka-4872", "discount": None,
            "promo_from": None, "promo_until": None,
            "brand": milk["brandTitle"],
            "family_title": "Тестове молоко · 900 г",
            "review": None,
        }
        assert seen_at <= datetime.fromisoformat(data["observed_at"]) <= clock.now()
        assert (await products(panel))["offers"] == []
    retries = catalogue.transport.requests[start:]
    assert sorted(retries) == sorted([silpo_route, timeout_route, timeout_route, timeout_route, empty_route])
    assert await request(api, "GET", "/api/watchlist") == []
    assert await wait_for_scan(api) == last
    assert (await request(api, "GET", "/api/history", params={"product_key": "silpo:123456", "store_id": LOCAL}))["points"] == []


async def test_panel_search_respects_shared_host_pause(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    query = "м" * 150
    route = zakaz_search(METRO, query)
    catalogue.responses[route] = replay_json(429, {})
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    start = len(catalogue.transport.requests)
    legacy = await drive(clock, request(api, "GET", "/api/search", params={"q": query, "chain": "metro"}))
    assert legacy["errors"]["metro"]["kind"] == "paused"
    async with ingress(api, clock, tmp_path) as panel:
        result = await search(panel, {"query": query, "chains": ["metro"]})
        store, = result["stores"]
        assert (store["store_id"], store["status"], store["error"]) == (METRO, "error", "paused")
        assert result["offers"] == []
    assert catalogue.transport.requests[start:] == [route]


async def test_inflight_search_discards_changed_context(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    start = len(catalogue.transport.requests)

    async def search_while_change(panel, store, status, change):
        started = asyncio.get_running_loop().create_future()
        reply = asyncio.get_running_loop().create_future()

        async def held_response():
            started.set_result(None)
            return await reply

        clock.advance(timedelta(seconds=1))
        exchange = held_response()
        catalogue.responses[zakaz_search(store)] = exchange
        pending = asyncio.create_task(search(panel, {"query": MILK}, status=status))
        try:
            async with asyncio.timeout(10):
                await asyncio.wait((started, pending), return_when=asyncio.FIRST_COMPLETED)
                if pending.done():
                    await pending
                await change()
                reply.set_result(catalogue.responses[catalogue.search_route(store)])
                return await pending
        finally:
            pending.cancel()
            reply.cancel()
            await asyncio.gather(pending, return_exceptions=True)
            if not started.done():
                exchange.close()

    async with ingress(api, clock, tmp_path) as panel:
        stale = await search_while_change(panel, METRO, 409, lambda: catalogue.settings(
            api, store_overrides={"metro": OTHER}))
        assert stale["error"] == "selection_changed"

        disabled = await search_while_change(panel, OTHER, 200, lambda: set_enabled(api, False))
        assert disabled["enabled"] is False and not disabled["offers"]
    assert catalogue.transport.requests[start:] == [zakaz_search(METRO), zakaz_search(OTHER)]


async def test_search_does_not_use_linked_account(prices, clock, tmp_path):  # noqa: F811
    await prices.connect()
    route = search_route(LOCAL, MILK, 20)
    prices.responses[route] = replay_json(200, {"items": [{**prices.row, "stock": 0}]})
    mcp_attempts = prices.replay.mcp_request_starts.copy()
    async with ingress(prices.client, clock, tmp_path) as panel:
        data = await drive(clock, search(panel, {"query": MILK}))
        offer, = data["offers"]
        assert offer["stock"] == "out_of_stock"
        assert not {"personal", "card_price", "conditional_offer"} & offer.keys()
        assert prices.replay.mcp_request_starts == mcp_attempts
