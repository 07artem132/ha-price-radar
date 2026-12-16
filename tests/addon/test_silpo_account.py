import asyncio
import base64
import hashlib
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import WSMsgType, web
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


class Shop:
    def __init__(self):
        self.authorization = None
        self.authorize_with_click = False
        self.foreign_state = False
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
                                  "refresh_token": "fixture-refresh", "expires_in": 3600})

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
        result = {PROFILE: {"phone": "+380501234512"}, LOYALTY: {"balance": {"total": 152.40}},
                  OFFLINE: {"orders": self.orders}, ONLINE: {"orders": self.online_orders}}[params["name"]]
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
@pytest.mark.parametrize("foreign_state", [False, True], ids=["valid-state", "foreign-state"])
async def test_silpo_login_in_ingress(silpo_site, postgres_dsn, schema, clock, abkit_host, tmp_path, foreign_state):
    fake, base_url = silpo_site
    fake.authorize_with_click = True
    fake.foreign_state = foreign_state
    app = create_app(postgres_dsn, schema=schema, clock=clock, data_dir=tmp_path, abkit_host=abkit_host,
                     browser_fallback=False, panel_port=0, silpo_base_url=base_url)
    callback = asyncio.get_running_loop().create_future()

    async def observe_callback(request, response):
        if request.rel_url.path == urlsplit(CALLBACK_URL).path and not callback.done():
            callback.set_result(response.status)

    app.on_response_prepare.append(observe_callback)
    async with TestServer(app, port=PORT):
        async with asyncio.timeout(10):
            await app[DATABASE].wait_ready()
        panel_app = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], allowed_peer="127.0.0.1")
        async with TestClient(TestServer(panel_app)) as panel:
            before = await account(panel)
            assert before["chain"] == "silpo"
            assert before["login_supported"] is True
            async with panel.ws_connect("/api/accounts/silpo/login") as socket:
                await run(clock, challenge_frame(socket))
                assert not callback.done()
                assert not fake.tokens
                await click(socket, *POINT)

                async def result():
                    assert await callback == 200
                    while (message := await socket.receive()).type == WSMsgType.BINARY:
                        pass
                    return message.json()

                status = await run(clock, result())
                assert status == {"status": "idle" if foreign_state else "connected"}

            after = await account(panel)
            if foreign_state:
                assert not fake.tokens
                assert after == before
            else:
                assert (after["state"], after["label"]) == ("connected", "+380•••••12")
                assert fake.tokens[0]["grant_type"] == "authorization_code"
                assert fake.tokens[0]["redirect_uri"] == CALLBACK_URL
                assert fake.calls == [(PROFILE, {})]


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
    assert fake.revocations[0]["token"] == "fixture-refresh"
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
