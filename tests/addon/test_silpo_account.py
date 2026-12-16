import asyncio
import base64
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest
from aiohttp import WSServerHandshakeError, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.adapters import SessionExpired
from price_radar.app.accounts.silpo_mcp import ToolsChanged
from price_radar.app.accounts.silpo_oauth import CALLBACK_URL, InvalidOAuthCallback
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, LOGIN_MANAGER, PORT, SILPO_MCP, SILPO_OAUTH, create_app

from test_account_panel import POINT, challenge_frame, click

PROFILE = "silpo_get_my_profile"
LOYALTY = "silpo_get_loyalty_info"
OFFLINE = "silpo_get_my_offline_orders"
ONLINE = "silpo_get_my_online_orders"
ADD = "silpo_add_cart_products"
UPDATE = "silpo_update_cart_products"
UPSERT = "silpo_add_or_update_cart_products"
VIEW = "silpo_get_my_shopping_cart"
SLOTS = "silpo_get_time_slots"
CREATE = "silpo_create_shopping_cart"
REMOVE = "silpo_remove_cart_products"
BONUSES = "silpo_apply_cart_bonuses"
CHECKOUT = "silpo_checkout"
CHECKOUT_URL = "https://silpo.ua/checkout"


class Shop:
    def __init__(self):
        self.authorization = None
        self.authorize_with_click = False
        self.foreign_state = False
        self.phone = "+380501234512"
        self.tokens = []
        self.registration = []
        self.revocations = []
        self.rpc = []
        self.calls = []
        self.old_session = None
        self.session = 0
        self.reject_access = None
        self.reject_refresh = False
        self.tools = {name: [] for name in (PROFILE, LOYALTY, ONLINE, OFFLINE, UPSERT)}
        self.tools[OFFLINE] = self.tools[ONLINE] = ["since"]
        self.orders = []
        self.online_orders = []
        self.keep_stream_open = asyncio.Event()
        self.stream_response_sent = asyncio.Event()
        self.hold_stream = False
        self.cart = None
        self.prices = {"101": 80, "102": 160, "103": 120, "104": 200, "900": 25}
        self.sold_out = set()
        self.slots = []
        self.applied = 0

    def cart_tools(self, *, split=False, bonuses=True):
        self.tools.update({
            VIEW: [], SLOTS: ["branchId", "deliveryType"], CREATE: ["branchId", "deliveryType", "timeslot"],
            REMOVE: ["cartId", "productIds"], CHECKOUT: [],
        })
        if split:
            del self.tools[UPSERT]
            self.tools.update({ADD: ["cartId", "products"], UPDATE: ["cartId", "products"]})
        else:
            self.tools[UPSERT] = ["cartId", "products"]
        if bonuses:
            self.tools[BONUSES] = ["cartId", "amount"]

    def cart_result(self, validations=()):
        if self.cart is None:
            return None
        total = sum(item["price"] * item["quantity"] for item in self.cart["products"])
        return {**self.cart, "calculation": {"totalAfterDiscounts": total - self.applied, "minimumOrderAmount": 199,
                                            "appliedBonuses": self.applied, "maxBonusAmount": 120},
                "checkoutWebLink": CHECKOUT_URL, "validations": list(validations)}

    def cart_call(self, name, args):
        if name == VIEW:
            return self.cart_result()
        if name == SLOTS:
            assert args["deliveryType"] == "SelfPickup"
            return {"slots": self.slots}
        if name == CREATE:
            assert args["deliveryType"] == "SelfPickup"
            self.cart = {"id": "fixture-cart", **args, "products": []}
            return self.cart_result()
        assert args["cartId"] == self.cart["id"]
        products = {item["productId"]: item for item in self.cart["products"]}
        validations = []
        if name == REMOVE:
            for key in args["productIds"]:
                del products[key]
        elif name in (ADD, UPDATE, UPSERT):
            for item in args["products"]:
                key = item["productId"]
                if name == ADD:
                    assert key not in products
                elif name == UPDATE:
                    assert key in products
                if key in self.sold_out:
                    validations.append({"productId": key, "reason": "Немає в наявності"})
                else:
                    products[key] = {**item, "name": f"Товар {key}", "price": self.prices[key]}
        else:
            assert name == BONUSES
            self.applied = args["amount"]
        self.cart["products"] = list(products.values())
        return self.cart_result(validations)

    async def metadata(self, request):
        base = f"{request.scheme}://{request.host}"
        return web.json_response({"issuer": base, "authorization_endpoint": f"{base}/authorize",
                                  "token_endpoint": f"{base}/token", "registration_endpoint": f"{base}/register",
                                  "revocation_endpoint": f"{base}/revoke"})

    async def resource(self, request):
        base = f"{request.scheme}://{request.host}"
        return web.json_response({"resource": f"{base}/mcp", "authorization_servers": [base]})

    async def register(self, request):
        self.registration.append(await request.json())
        return web.json_response({"client_id": "fictional-client"}, status=201)

    async def authorize(self, request):
        self.authorization = request.query
        if self.authorize_with_click and request.method == "GET":
            return web.Response(content_type="text/html", text="""
                <form method="post">
                  <button style="position:absolute;left:8px;top:8px;width:105px;height:48px;
                                 appearance:none;border:0;background:#00c000">
                    Увійти
                  </button>
                </form>
            """)
        state = "foreign" if self.foreign_state else self.authorization["state"]
        raise web.HTTPFound(f"{self.authorization['redirect_uri']}?state={state}&code=fixture-code")

    async def token(self, request):
        data = dict(await request.post())
        self.tokens.append(data)
        if self.reject_refresh:
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response({"token_type": "Bearer", "access_token": f"fixture-access-{len(self.tokens)}",
                                  "refresh_token": f"fixture-refresh-{len(self.tokens)}", "expires_in": 3600})

    async def revoke(self, request):
        self.revocations.append(dict(await request.post()))
        return web.Response()

    async def mcp(self, request):
        msg = await request.json()
        method = msg["method"]
        self.rpc.append(method)
        if request.headers.get("Authorization") == self.reject_access:
            return web.Response(status=401, headers={"WWW-Authenticate": 'Bearer error="invalid_token"'})
        if method == "initialize":
            self.session += 1
            return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": {
                "protocolVersion": "2025-03-26", "capabilities": {"tools": {}}, "serverInfo": {"name": "fake"},
            }}, headers={"MCP-Session-Id": str(self.session)})
        assert request.headers["MCP-Session-Id"] == str(self.session)
        if self.old_session == self.session:
            return web.Response(status=404)
        if method == "notifications/initialized":
            return web.Response(status=202)
        if method == "tools/list":
            return web.json_response({"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": [
                {"name": name, "inputSchema": {"type": "object", "required": required,
                                              "properties": {key: {"type": "string"} for key in required}}}
                for name, required in self.tools.items()
            ]}})
        assert method == "tools/call"
        params = msg["params"]
        self.calls.append((params["name"], params["arguments"]))
        reads = {PROFILE: {"phone": self.phone}, LOYALTY: {"balance": {"total": 152.40}},
                 OFFLINE: {"orders": self.orders}, ONLINE: {"orders": self.online_orders}}
        name = params["name"]
        result = reads[name] if name in reads else self.cart_call(name, params["arguments"])
        payload = json.dumps({"jsonrpc": "2.0", "id": msg["id"], "result": {"structuredContent": result}})
        event = f": heartbeat\n\nevent: message\ndata: {payload}\n\n".encode()
        if not self.hold_stream:
            return web.Response(body=event, content_type="text/event-stream")
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        await response.write(event)
        self.stream_response_sent.set()
        await self.keep_stream_open.wait()
        return response


@asynccontextmanager
async def serve_silpo():
    fake = Shop()
    app = web.Application()
    app.add_routes([web.get("/.well-known/oauth-authorization-server", fake.metadata),
                    web.get("/.well-known/oauth-protected-resource/mcp", fake.resource),
                    web.post("/register", fake.register), web.get("/authorize", fake.authorize),
                    web.post("/authorize", fake.authorize),
                    web.post("/token", fake.token), web.post("/revoke", fake.revoke), web.post("/mcp", fake.mcp)])
    async with TestServer(app) as site:
        yield fake, str(site.make_url("")).rstrip("/")


@pytest.fixture
async def shop(socket_enabled, open_client, postgres_dsn, tmp_path):
    async with serve_silpo() as (fake, base_url):
        client = await open_client(postgres_dsn, data_dir=tmp_path, browser_fallback=False, silpo_base_url=base_url)
        async with asyncio.timeout(10):
            await client.app[DATABASE].wait_ready()
        try:
            yield client, fake, base_url
        finally:
            fake.keep_stream_open.set()
            await client.close()


@pytest.fixture
async def silpo_site(socket_enabled):
    async with serve_silpo() as site:
        yield site


async def run(clock, operation):
    # Пропускаємо секунди ліміту HTTP, не переводячи добу чи термін дії токена.
    async def tick():
        while True:
            await asyncio.sleep(0.005)
            clock.advance(timedelta(seconds=1))

    task = asyncio.create_task(tick())
    try:
        async with asyncio.timeout(20):
            return await operation
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def login(client, clock):
    oauth = client.app[SILPO_OAUTH]
    url = await run(clock, oauth.begin())
    async with client.session.get(url, allow_redirects=False) as response:
        assert response.status == 302
        callback = response.headers["Location"]
    result = await run(clock, oauth.complete(callback))
    await client.app[ACCOUNTS].connect("silpo", *result)
    return url


async def account(client):
    async with client.get("/api/accounts") as response:
        assert response.status == 200
        return (await response.json())[0]


@pytest.mark.browser
@pytest.mark.parametrize("scenario", ["valid-state", "foreign-state", "same-account", "other-account", "missing-phone"])
async def test_silpo_login_in_ingress(silpo_site, postgres_dsn, schema, clock, abkit_host, tmp_path, scenario):
    fake, base_url = silpo_site
    app = create_app(postgres_dsn, schema=schema, clock=clock, data_dir=tmp_path, abkit_host=abkit_host,
                     browser_fallback=False, panel_port=0, silpo_base_url=base_url)
    callback = asyncio.get_running_loop().create_future()

    async def observe_callback(request, response):
        if request.rel_url.path == urlsplit(CALLBACK_URL).path and not callback.done():
            callback.set_result(response.status)

    app.on_response_prepare.append(observe_callback)
    async with TestClient(TestServer(app, port=PORT)) as client:
        async with asyncio.timeout(10):
            await app[DATABASE].wait_ready()
        panel_app = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], allowed_peer="127.0.0.1")
        async with TestClient(TestServer(panel_app)) as panel:
            reauth = {"same-account": "0501234512", "other-account": "+380671234512", "missing-phone": None}
            if scenario in reauth:
                await login(client, clock)
                for state in ("connected", "error"):
                    await app[ACCOUNTS].set_state("silpo", state)
                    with pytest.raises(WSServerHandshakeError) as conflict:
                        await panel.ws_connect("/api/accounts/silpo/login")
                    assert conflict.value.status == 409
                await app[ACCOUNTS].set_state("silpo", "expired")
                fake.phone = reauth[scenario]
            fake.authorize_with_click = True
            fake.foreign_state = scenario == "foreign-state"
            previous = await app[ACCOUNTS].get_secret("silpo")
            token_count, call_count = len(fake.tokens), len(fake.calls)
            before = await account(panel)
            assert before["chain"] == "silpo"
            assert before["login_supported"] is True
            async with panel.ws_connect("/api/accounts/silpo/login") as socket:
                await run(clock, challenge_frame(socket))
                assert not callback.done()
                assert len(fake.tokens) == token_count
                await click(socket, *POINT)

                async def result():
                    assert await callback == 200
                    while (message := await socket.receive()).type == WSMsgType.BINARY:
                        pass
                    return message.json()

                status = await run(clock, result())
                expected = {"foreign-state": "idle", "other-account": "logout_first",
                            "missing-phone": "logout_first"}.get(scenario, "connected")
                assert status == {"status": expected}

            after = await account(panel)
            if scenario == "foreign-state":
                assert not fake.tokens
                assert after == before
                return
            assert fake.tokens[-1]["grant_type"] == "authorization_code"
            assert fake.tokens[-1]["redirect_uri"] == CALLBACK_URL
            assert fake.calls[call_count:] == [(PROFILE, {})]
            current = await app[ACCOUNTS].get_secret("silpo")
            if scenario in ("other-account", "missing-phone"):
                assert after == before
                assert current == previous
                assert [grant["token"] for grant in fake.revocations] == ["fixture-refresh-2"]
            else:
                assert (after["state"], after["label"]) == ("connected", "+380•••••12")
                assert current["access_token"] == f"fixture-access-{token_count + 1}"


async def cart_request(client, method, path="", *, status=200, chain="silpo", **kwargs):
    async with client.request(method, f"/api/cart/{chain}{path}", **kwargs) as response:
        assert response.status == status, await response.text()
        return await response.json()


async def save_cart_plan(client, clock, ids, *, store="55", chain="silpo"):
    plan_id = uuid4()
    items = [{"product_key": f"{chain}:{sku}", "title": f"Товар {sku}", "packs": packs} for sku, packs in ids]
    await client.app[DATABASE].save_plan(plan_id, {
        "stores": [{"store": {"chain": chain, "store_id": store}, "items": items}],
    }, clock.now())
    return str(plan_id)


def cart_slots(fake, clock):
    def slot(hours, available=True):
        start = clock.now() + timedelta(hours=hours)
        return {"start": start.isoformat(), "end": (start + timedelta(hours=1)).isoformat(),
                "available": available}
    fake.slots = [slot(3), slot(1, False), slot(2), slot(-3)]
    return fake.slots[2]


@pytest.mark.parametrize("split", [False, True], ids=["upsert", "add-update"])
async def test_prepare_and_view_cart(shop, clock, split):
    client, fake, _ = shop
    fake.cart_tools(split=split)
    slot = cart_slots(fake, clock)
    plan_id = await save_cart_plan(client, clock, [("101", 2), ("102", 1), ("103", 1), ("104", 1)])
    payload = {"plan_id": plan_id}
    denied = await cart_request(client, "POST", "/prepare", status=409, json=payload)
    assert denied["state"] == "needs_login"
    async with client.get(f"/api/plan/{plan_id}") as response:
        assert (await response.json())["stores"][0]["store"]["account"] == "needs_login"
    await login(client, clock)
    async with client.get(f"/api/plan/{plan_id}") as response:
        assert (await response.json())["stores"][0]["store"]["account"] == "connected"
    result = await run(clock, cart_request(client, "POST", "/prepare", json=payload))
    assert {row["product_id"]: row["quantity"] for row in result["added"]} == {
        "101": 2, "102": 1, "103": 1, "104": 1,
    }
    assert result["total"] == 640 and result["minimum_order"] == 199
    assert result["checkout_url"] == CHECKOUT_URL
    assert not result["unavailable"] and result["applied_bonuses"] == 0
    assert fake.cart["timeslot"] == {"start": slot["start"], "end": slot["end"]}
    view = await run(clock, cart_request(client, "GET"))
    assert (view["store_id"], view["delivery_type"], view["total"]) == ("55", "SelfPickup", result["total"])
    assert view["items"] == result["added"]
    assert {name for name, _ in fake.calls} <= {PROFILE, VIEW, SLOTS, CREATE, ADD if split else UPSERT}


@pytest.mark.parametrize("split", [False, True], ids=["upsert", "add-update"])
async def test_cart_merge_replace_and_unavailable(shop, clock, split):
    client, fake, _ = shop
    fake.cart_tools(split=split)
    cart_slots(fake, clock)
    await login(client, clock)
    first = await save_cart_plan(client, clock, [("101", 1), ("900", 1)])
    await run(clock, cart_request(client, "POST", "/prepare", json={"plan_id": first}))

    plan_id = await save_cart_plan(client, clock, [("101", 2), ("102", 1), ("103", 1)])
    payload = {"plan_id": plan_id}
    start = len(fake.calls)
    conflict = await run(clock, cart_request(client, "POST", "/prepare", status=409, json=payload))
    assert {item["product_id"] for item in conflict["items"]} == {"101", "900"}
    assert [name for name, _ in fake.calls[start:]] == [VIEW]

    fake.sold_out.add("103")
    merged = await run(clock, cart_request(client, "POST", "/prepare", json={**payload, "mode": "merge"}))
    assert {item["product_id"]: item["quantity"] for item in merged["items"]} == {"101": 3, "102": 1, "900": 1}
    assert {item["product_id"]: item["quantity"] for item in merged["added"]} == {"101": 2, "102": 1}
    assert merged["unavailable"] == [{"product_id": "103", "reason": "Немає в наявності"}]
    if split:
        assert any(name == UPDATE and args["products"] == [{"productId": "101", "quantity": 3}]
                   for name, args in fake.calls)

    replaced = await run(clock, cart_request(client, "POST", "/prepare", json={**payload, "mode": "replace"}))
    assert {item["product_id"]: item["quantity"] for item in replaced["items"]} == {"101": 2, "102": 1}
    names = [name for name, _ in fake.calls]
    assert names.index(REMOVE) < len(names) - 1 - names[::-1].index(ADD if split else UPSERT)


@pytest.mark.parametrize("supported", [False, True])
async def test_bonus_amounts_and_cancellation(shop, clock, supported):
    client, fake, _ = shop
    fake.cart_tools(bonuses=supported)
    cart_slots(fake, clock)
    await login(client, clock)
    plan_id = await save_cart_plan(client, clock, [("101", 8)])
    await run(clock, cart_request(client, "POST", "/prepare", json={"plan_id": plan_id}))
    assert fake.applied == 0 and not any(name == BONUSES for name, _ in fake.calls)
    if not supported:
        assert await run(clock, cart_request(
            client, "POST", "/bonuses", status=501, json={"amount": 100},
        )) == {"error": "unsupported"}
        assert fake.applied == 0
        return

    result = await run(clock, cart_request(client, "POST", "/bonuses", json={"amount": 100}))
    assert result["total"] == 540 and result["applied_bonuses"] == 100
    for amount in (200, 125, -1, True, "10"):
        await run(clock, cart_request(client, "POST", "/bonuses", status=400, json={"amount": amount}))
        assert fake.applied == 100
    cancelled = await run(clock, cart_request(client, "POST", "/bonuses", json={"amount": 0}))
    assert cancelled["total"] == 640 and cancelled["applied_bonuses"] == 0
    assert [args["amount"] for name, args in fake.calls if name == BONUSES] == [100, 0]
    assert not any(name == CHECKOUT for name, _ in fake.calls)


async def test_unsupported_carts_and_plan_without_chain_items(shop, clock):
    client, fake, _ = shop
    for chain in ("atb", "varus"):
        for method, path in [("GET", ""), ("POST", "/prepare"), ("POST", "/bonuses")]:
            assert await cart_request(client, method, path, chain=chain, status=501) == {"error": "unsupported"}
    await login(client, clock)
    plan_id = await save_cart_plan(client, clock, [("101", 1)], chain="atb")
    start = len(fake.calls)
    result = await cart_request(client, "POST", "/prepare", status=400, json={"plan_id": plan_id})
    assert result["error"] == "no_chain_items" and len(fake.calls) == start


async def test_login_pkce_profile_and_revoke(shop, clock):
    client, fake, base = shop
    auth_url = await login(client, clock)
    assert (await account(client))["label"] == "+380•••••12"
    assert (await account(client))["state"] == "connected"
    assert fake.registration[0]["redirect_uris"] == [CALLBACK_URL]
    assert fake.registration[0]["client_name"] == "Ціновий радар"
    assert fake.registration[0]["token_endpoint_auth_method"] == "none"
    token = fake.tokens[0]
    query = parse_qs(urlsplit(auth_url).query)
    assert query["resource"] == [token["resource"]] == [f"{base}/mcp"]
    assert query["code_challenge_method"] == ["S256"]
    digest = base64.urlsafe_b64encode(hashlib.sha256(token["code_verifier"].encode()).digest()).decode().rstrip("=")
    assert query["code_challenge"] == [digest]
    await run(clock, client.app[SILPO_OAUTH].begin())
    assert len(fake.registration) == 1
    assert (await run(clock, client.delete("/api/accounts/silpo"))).status == 200
    assert fake.revocations[0]["token"] == "fixture-refresh-1"
    assert (await account(client))["state"] == "needs_login"


async def test_foreign_state_never_exchanges_code(shop, clock):
    client, fake, _ = shop
    oauth = client.app[SILPO_OAUTH]
    await run(clock, oauth.begin())
    with pytest.raises(InvalidOAuthCallback):
        await oauth.complete(f"{CALLBACK_URL}?state=foreign&code=fixture-code")
    assert not fake.tokens
    assert (await account(client))["state"] == "needs_login"


async def test_refresh_at_eighty_percent_and_invalid_token(shop, clock):
    client, fake, _ = shop
    await login(client, clock)
    oauth, mcp = client.app[SILPO_OAUTH], client.app[SILPO_MCP]
    secret = await client.app[ACCOUNTS].get_secret("silpo")
    clock.advance(datetime.fromisoformat(secret["refresh_at"]) - clock.now() - timedelta(seconds=1))
    assert await oauth.access_token() == "fixture-access-1"
    clock.advance(timedelta(seconds=1))
    assert await run(clock, oauth.access_token()) == "fixture-access-2"
    assert fake.tokens[-1]["grant_type"] == "refresh_token"
    fake.reject_access = "Bearer fixture-access-2"
    assert await run(clock, mcp.call_tool(LOYALTY, {})) == {"balance": {"total": 152.40}}
    assert len(fake.tokens) == 3
    fake.reject_access = "Bearer fixture-access-3"
    fake.reject_refresh = True
    with pytest.raises(SessionExpired):
        await run(clock, mcp.call_tool(LOYALTY, {}))
    assert (await account(client))["state"] == "expired"


async def test_mcp_session_renewal_cart_variants_and_whitelist(shop, clock):
    client, fake, _ = shop
    await login(client, clock)
    mcp = client.app[SILPO_MCP]
    assert await run(clock, mcp.cart_product_tools()) == (UPSERT,)
    fake.old_session = fake.session
    del fake.tools[UPSERT]
    fake.tools.update({ADD: [], UPDATE: [], "silpo_checkout": []})
    assert await run(clock, mcp.call_tool(LOYALTY, {})) == {"balance": {"total": 152.40}}
    assert await run(clock, mcp.cart_product_tools()) == (ADD, UPDATE)
    assert fake.rpc.count("notifications/initialized") == 3
    with pytest.raises(ValueError):
        await mcp.call_tool("silpo_checkout", {})
    assert all(name != "silpo_checkout" for name, _ in fake.calls)
    with pytest.raises(ToolsChanged):
        await run(clock, mcp.call_tool(OFFLINE, {}))
    assert (await account(client))["reason"] == "tools_changed"


async def test_sse_result_arrives_before_server_closes_stream(shop, clock):
    client, fake, _ = shop
    await login(client, clock)
    fake.hold_stream = True
    try:
        result = await run(clock, client.app[SILPO_MCP].call_tool(LOYALTY, {}))
        assert fake.stream_response_sent.is_set()
        assert result == {"balance": {"total": 152.40}}
    finally:
        fake.keep_stream_open.set()


async def test_sync_backfill_incremental_rate_limit_and_missing_loyalty(shop, clock):
    client, fake, _ = shop
    await login(client, clock)
    del fake.tools[LOYALTY]
    # Реєстрація й перевірка профілю відбулися в іншій MCP-сесії.
    assert (await run(clock, client.post("/api/accounts/silpo/sync"))).status == 202
    async def synced():
        while (row := await account(client))["last_sync"] is None:
            await asyncio.sleep(0.01)
        return row
    first = await run(clock, synced())
    assert first["reason"] == "tools_changed"
    assert first["bonuses"] is None
    since = datetime.fromisoformat(first["last_sync"]) - timedelta(days=90)
    assert (OFFLINE, {"since": since.isoformat()}) in fake.calls
    clock.advance(timedelta(minutes=3))
    assert (await client.post("/api/accounts/silpo/sync")).status == 429
    fake.tools[LOYALTY] = []
    clock.advance(timedelta(minutes=7))
    assert (await run(clock, client.post("/api/accounts/silpo/sync"))).status == 202
    async def bonuses():
        while (row := await account(client))["bonuses"] is None:
            await asyncio.sleep(0.01)
        return row
    assert (await run(clock, bonuses()))["bonuses"] == {"amount": 152.40, "unit": "бали", "card": None}
    assert (OFFLINE, {"since": first["last_sync"]}) in fake.calls
