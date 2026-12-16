import asyncio
import json
from datetime import datetime, timedelta

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from price_radar.app.http import AiohttpTransport, ReplayTransport
from price_radar.app.server import ACCOUNTS, DATABASE

from test_silpo_account import run
from test_providers import replay_json
from test_silpo import LOCAL, OTHER, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_store_discovery import CENTER, body, drive, health

PRODUCT_ID = "994247"
PRODUCT_KEY = f"silpo:{PRODUCT_ID}"
TOOL = "silpo_find_products_batch"
TOKEN = "synthetic-silpo-price-token"
LOYALTY = "silpo_get_loyalty_info"
ORDER_TOOLS = ("silpo_get_my_offline_orders", "silpo_get_my_online_orders")
OFFER_TOOLS = ("silpo_get_my_promos", "silpo_get_my_coupons")


class PriceMcpServer:
    def __init__(self, clock):
        self.clock = clock
        self.searches = []
        self.offers = []
        self.offer_payloads = {}
        self.items = []

    async def handle(self, request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        message = await request.json()
        match message["method"]:
            case "initialize":
                result = {"protocolVersion": message["params"]["protocolVersion"],
                          "capabilities": {"tools": {}}, "serverInfo": {"name": "test-silpo", "version": "1"}}
            case "notifications/initialized":
                return web.Response(status=202)
            case "tools/list":
                fields = {name: {"type": "string"} for name in ("branchId", "deliveryType", "timeslotStart", "timeslotEnd")}
                fields["products"] = {"type": "array", "items": {"type": "string"}}
                schema = {TOOL: fields, LOYALTY: {}, **dict.fromkeys(OFFER_TOOLS, {}),
                          **dict.fromkeys(ORDER_TOOLS, {"since": {"type": "string"}})}
                result = {"tools": [{"name": name, "inputSchema": {
                    "type": "object", "required": list(properties), "properties": properties,
                }} for name, properties in schema.items()]}
            case "tools/call":
                name = message["params"]["name"]
                if name == LOYALTY:
                    payload = {"balance": {"total": 152.40}}
                elif name in ORDER_TOOLS:
                    payload = {"orders": []}
                elif name in OFFER_TOOLS:
                    self.offers.append(name)
                    payload = self.offer_payloads.get(name, {"items": []})
                else:
                    assert name == TOOL
                    args = message["params"]["arguments"]
                    assert (args["branchId"], args["deliveryType"], args["products"]) == (LOCAL, "SelfPickup", [PRODUCT_ID])
                    start = datetime.fromisoformat(args["timeslotStart"])
                    end = datetime.fromisoformat(args["timeslotEnd"])
                    assert self.clock.now() < start < end
                    self.searches.append(self.clock.now())
                    payload = {"queries": [{"query": PRODUCT_ID, "products": self.items}]}
                result = {"structuredContent": payload, "content": [{"type": "text", "text": json.dumps(payload)}]}
            case _:
                pytest.fail(f"Unexpected MCP method: {message['method']}")
        return web.json_response({"jsonrpc": "2.0", "id": message["id"], "result": result})

    def matching(self, **fields):
        return {"id": "synthetic-mcp-product-id", "externalProductId": int(PRODUCT_ID),
                "branchId": LOCAL, "name": "Крупа гречана",
                "slug": "grechka-994247", **fields}


class ProviderReplay(ReplayTransport):
    def __init__(self, responses, mcp_base_url, session, clock):
        super().__init__(responses)
        self.mcp_prefix = mcp_base_url + "/"
        self.http = AiohttpTransport(session)
        self.clock = clock
        self.mcp_request_starts = []

    async def request(self, method, url, *, headers, data=None, read_body=None):
        if url.startswith(self.mcp_prefix):
            # Міряємо інтервал між відправленнями, не між отриманнями на сервері.
            self.mcp_request_starts.append(self.clock.now())
            return await self.http.request(method, url, headers=headers, data=data, read_body=read_body)
        return await super().request(method, url, headers=headers, data=data, read_body=read_body)


async def wait_for_scan(client, previous=None):
    while not (last := (await health(client))["last_scan"]) or last == previous:
        await asyncio.sleep(0.01)
    return last


class PriceScan:
    def __init__(self, clock, mcp, replay, responses, row, start):
        self.clock = clock
        self.mcp = mcp
        self.replay = replay
        self.responses = responses
        self.row = row
        self.start = start
        self.last = None

    async def connect(self):
        await self.client.app[ACCOUNTS].connect("silpo", {
            "client_id": "synthetic-price-client", "access_token": TOKEN, "refresh_token": "synthetic-price-refresh",
        }, "Сільпо", None)

    def provider(self, status=200, **fields):
        self.responses[detail_route(LOCAL, PRODUCT_ID)] = replay_json(status, {**self.row, **fields})

    async def wait_for_scan(self):
        self.last = await wait_for_scan(self.client, self.last)

    async def scan(self):
        async def completed():
            self.clock.advance(timedelta(seconds=1))
            assert await body(self.client, "POST", "/api/scan") == {"started": True}
            await self.wait_for_scan()

        await run(self.clock, completed())

    async def history(self):
        history = await body(self.client, "GET", "/api/history", params={"product_key": PRODUCT_KEY, "store_id": LOCAL})
        return [row["price"] for row in history["points"]]

    async def diagnostics(self):
        return (await health(self.client))["providers"].get("silpo", {})

    async def sync(self):
        previous = next(row["last_sync"] for row in await body(self.client, "GET", "/api/accounts")
                        if row["chain"] == "silpo")

        async def completed():
            async with self.client.post("/api/accounts/silpo/sync") as result:
                assert result.status == 202, await result.text()
            while True:
                account = next(row for row in await body(self.client, "GET", "/api/accounts") if row["chain"] == "silpo")
                if account["last_sync"] != previous:
                    return account
                await asyncio.sleep(0.01)

        return await run(self.clock, completed())

    async def restart(self):
        await self.client.close()
        self.client = await self.start()


@pytest.fixture
async def prices(open_client, postgres_dsn, clock, tmp_path):
    mcp = PriceMcpServer(clock)
    app = web.Application()
    app.router.add_post("/mcp", mcp.handle)
    row = fixture("product")
    responses = {**catalog(), control(LOCAL): catalog_ready(LOCAL), control(OTHER): catalog_ready(OTHER),
                 search_route(LOCAL, "гречка", 20): replay_json(200, {"items": [row]})}
    async with TestServer(app) as server, ClientSession() as session:
        base = str(server.make_url("/")).rstrip("/")
        replay = ProviderReplay(responses, base, session, clock)

        async def start():
            client = await open_client(postgres_dsn, transport=replay, scan_times=("01:00",), data_dir=tmp_path,
                                       browser_fallback=False, silpo_base_url=base)
            async with asyncio.timeout(10):
                await client.app[DATABASE].wait_ready()
            return client

        scenario = PriceScan(clock, mcp, replay, responses, row, start)
        scenario.client = await start()
        settings = await drive(clock, body(scenario.client, "POST", "/api/settings", json={
            **CENTER, "chains": ["silpo"], "store_overrides": {"silpo": LOCAL},
        }))
        assert settings["stores"][0]["store_id"] == LOCAL
        await run(clock, scenario.wait_for_scan())
        found = await drive(clock, body(scenario.client, "GET", "/api/search?q=гречка&chain=silpo&limit=20"))
        assert found["offers"][0]["product_key"] == PRODUCT_KEY
        await body(scenario.client, "POST", "/api/watchlist", json={"kind": "product", "product_key": PRODUCT_KEY})
        yield scenario
        await scenario.client.close()


async def test_price_gap_uses_only_same_product_and_branch_with_connected_account(prices):
    prices.provider(404)
    prices.mcp.items = [prices.mcp.matching(basePrice=64.90)]
    await prices.scan()
    assert await prices.history() == []
    assert not prices.mcp.searches

    await prices.connect()
    # An unrelated MCP feature can disappear without disabling price collection.
    await prices.client.app[ACCOUNTS].set_state("silpo", "error", "tools_changed")
    wrong_branch = prices.mcp.matching(branchId=OTHER, basePrice=2)
    wrong_product = prices.mcp.matching(id=PRODUCT_ID, externalProductId=9942470, basePrice=3)
    unidentified = {"externalProductId": int(PRODUCT_ID), "basePrice": 4}
    prices.mcp.items = [wrong_branch, wrong_product, unidentified]
    await prices.scan()
    assert await prices.history() == []

    prices.mcp.items.append(prices.mcp.matching(basePrice=64.90))
    await prices.scan()
    assert await prices.history() == [64.90]
    assert len(prices.mcp.searches) == 2


@pytest.mark.parametrize("status", [403, 503, 200], ids=["blocked", "unavailable", "format_changed"])
async def test_provider_failure_marks_usable_mcp_source(prices, status):
    await prices.connect()
    prices.provider(status, price=None)
    prices.mcp.items = [prices.mcp.matching(basePrice=64.90, price=19.90, available=True)]
    await prices.scan()
    assert await prices.history() == [64.90], (await prices.diagnostics(), len(prices.replay.mcp_request_starts))
    assert (await prices.diagnostics())["source"] == "mcp"


@pytest.mark.parametrize(("provider_price", "mcp_price", "divergences"), [(58.90, 63.99, 1), (100, 101, 0)])
async def test_public_price_wins_and_enrichment_is_same_branch(prices, provider_price, mcp_price, divergences):
    await prices.connect()
    prices.provider(price=provider_price, stock=None)
    terms = "Від 2 шт"
    end = "2025-01-25T21:59:00+00:00"
    prices.mcp.items = [prices.mcp.matching(branchId=OTHER, basePrice=1, promotionConditions="Не той магазин"),
                        prices.mcp.matching(basePrice=mcp_price, available=True, promotionConditions=terms,
                                            promotionEndsAt=end)]
    await prices.scan()
    assert await prices.history() == [provider_price]
    assert (await prices.diagnostics()).get("price_divergences", 0) == divergences
    watch, = await body(prices.client, "GET", "/api/watchlist")
    assert watch["best"]["price"] == provider_price
    assert watch["best"]["stock"] == "in_stock"
    assert watch["best"]["conditional_offer"] == terms
    assert watch["best"]["promotion_ends_at"] == end


async def test_same_day_mcp_fallback_does_not_overwrite_public_history(prices):
    await prices.connect()
    prices.provider(price=58.90)
    await prices.scan()
    assert await prices.history() == [58.90]

    prices.provider(503)
    prices.mcp.items = [prices.mcp.matching(basePrice=63.99, available=True)]
    await prices.scan()
    assert await prices.history() == [58.90]
    watch, = await body(prices.client, "GET", "/api/watchlist")
    assert watch["best"]["price"] == 58.90
    assert (await prices.diagnostics())["price_divergences"] == 1


async def test_unlabelled_mcp_price_does_not_enter_public_history(prices):
    await prices.connect()
    prices.provider(503)
    prices.mcp.items = [prices.mcp.matching(price=49.90, available=True)]
    await prices.scan()
    assert await prices.history() == []
    assert (await prices.diagnostics()).get("source") != "mcp"
    assert len(prices.mcp.searches) == 1
    async with prices.client.app[DATABASE].acquire() as connection:
        personal = await connection.fetchrow(
            "SELECT kind, price, auto_applied FROM personal_offers WHERE product_key = $1", PRODUCT_KEY,
        )
        assert (personal["kind"], float(personal["price"]), personal["auto_applied"]) == ("personal", 49.90, False)


async def test_coupons_and_promos_are_separate_from_verdict_and_expire(prices):
    await prices.connect()
    prices.provider(price=49.90, stock=10)
    await prices.scan()
    watch, = await body(prices.client, "GET", "/api/watchlist")
    baseline = watch["best"]["evaluation"]
    valid_until = (prices.clock.now() + timedelta(hours=1)).isoformat()
    promos, coupons = OFFER_TOOLS
    prices.mcp.offer_payloads[promos] = {"items": [
        {"lagerId": int(PRODUCT_ID), "price": 45.90, "active": True},
        {"lagerId": 123456, "price": 1, "active": True},
    ]}
    prices.mcp.offer_payloads[coupons] = {"items": [
        {"lagerId": PRODUCT_ID, "conditions": "−20 % після активації", "validUntil": valid_until},
    ]}
    await prices.sync()
    watch, = await body(prices.client, "GET", "/api/watchlist")
    personal = {row["kind"]: row for row in watch["best"]["personal"]}
    assert (personal["personal"]["price"], personal["personal"]["auto_applied"]) == (45.90, True)
    coupon = personal["coupon"]
    assert coupon["conditions"] == "−20 % після активації" and not coupon["auto_applied"]
    assert watch["best"]["evaluation"] == baseline
    assert await prices.history() == [49.90]
    async with prices.client.app[DATABASE].acquire() as connection:
        assert await connection.fetchval("SELECT count(*) FROM personal_offers") == 2

    prices.clock.advance(timedelta(hours=2))
    watch, = await body(prices.client, "GET", "/api/watchlist")
    assert [row["kind"] for row in watch["best"]["personal"]] == ["personal"]

    prices.mcp.offer_payloads[promos] = {"unknown": True}
    prices.mcp.offer_payloads[coupons] = {"items": []}
    assert (await prices.sync())["reason"] == "format_changed"
    prices.clock.advance(timedelta(days=3))
    watch, = await body(prices.client, "GET", "/api/watchlist")
    assert watch["best"]["personal"] == []
    assert watch["best"]["evaluation"] == baseline


async def test_inactive_coupon_is_a_plan_option_but_not_counted(prices):
    await prices.connect()
    prices.provider(price=49.90, stock=10)
    await prices.scan()
    prices.mcp.offer_payloads[OFFER_TOOLS[1]] = {"items": [
        {"lagerId": int(PRODUCT_ID), "price": 39.90, "active": True, "conditions": "Активувати купон"},
    ]}
    await prices.sync()
    result = await body(prices.client, "POST", "/api/plan", json={
        "items": [{"product_key": PRODUCT_KEY, "amount": 2}],
    })
    store, = result["stores"]
    row, = store["items"]
    assert (row["price"], row["sum"], result["total"]) == (49.90, 99.80, 99.80)
    option, = row["personal_options"]
    assert (option["kind"], option["price"], option["auto_applied"]) == ("coupon", 39.90, False)
    assert not row.get("personal")


async def test_price_budget_survives_restart_and_reopens_at_kyiv_midnight(prices):
    await prices.connect()
    prices.provider(503)
    prices.mcp.items = [prices.mcp.matching(basePrice=64.90)]
    # Імітуємо попереднє споживання: з ліміту 1 + 20 лишилися три запити
    # ініціалізації MCP і один запит ціни.
    async with prices.client.app[DATABASE].acquire() as connection:
        await connection.execute(
            "INSERT INTO account_request_limits (chain, scope, day, used) VALUES ('silpo', 'prices', $1, 17)",
            prices.clock.today(),
        )
    await prices.scan()
    starts = list(prices.replay.mcp_request_starts)
    searches = list(prices.mcp.searches)
    assert (len(starts), len(searches)) == (4, 1)
    for previous, current in zip(starts, starts[1:]):
        assert current - previous >= timedelta(seconds=1), starts
    assert await prices.history() == [64.90]

    await prices.restart()
    prices.mcp.items = [prices.mcp.matching(basePrice=80)]
    await prices.scan()
    assert prices.replay.mcp_request_starts == starts
    assert await prices.history() == [64.90]

    async def sync_bonuses():
        async with prices.client.post("/api/accounts/silpo/sync") as response:
            assert response.status == 202, await response.text()
        while True:
            accounts = await body(prices.client, "GET", "/api/accounts")
            account = next(row for row in accounts if row["chain"] == "silpo")
            if account["last_sync"] is not None:
                return account["bonuses"]
            await asyncio.sleep(0.01)

    bonuses = await run(prices.clock, sync_bonuses())
    assert bonuses["amount"] == 152.40
    assert prices.mcp.offers == list(OFFER_TOOLS)
    assert prices.mcp.searches == searches

    # Київ: наступна доба, UTC: усе ще 20 січня.
    now = prices.clock.now()
    prices.clock.advance(now.replace(hour=22, minute=1) - now)
    await prices.scan()
    assert len(prices.mcp.searches) == len(searches) + 1
    assert await prices.history() == [64.90, 80]
