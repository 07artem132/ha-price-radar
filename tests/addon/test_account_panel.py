import asyncio
import io
import stat
from datetime import timedelta
from urllib.parse import urlsplit

import pytest
from aiohttp import ClientSession, WSMsgType, WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.accounts.flows import LoginResult
from price_radar.app.browser import BrowserEngine
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE

from test_accounts import open_ready

LOGIN = "/api/accounts/atb/login"
POINT = (60, 32)
TEXT = "вигаданий код входу"


async def test_non_ingress_peer_is_refused(open_client, postgres_dsn, clock, tmp_path):
    api = await open_ready(open_client, postgres_dsn, tmp_path)
    store = api.app[ACCOUNTS]
    async with ClientSession() as session:
        manager = LoginManager(BrowserEngine(tmp_path / "engine", session), store, clock, tmp_path)
        async with TestClient(TestServer(create_panel(manager, store, api.app[DATABASE]))) as panel:
            for path in ("/", "/api/accounts", LOGIN, "/api/plans/01918897-9e64-7eef-a5cb-07922855ddc4"):
                response = await panel.get(path, headers={"X-Forwarded-For": "172.30.32.2"})
                assert response.status == 403
        assert (await api.get(LOGIN)).status == 404


@pytest.fixture
async def login_panel(open_client, postgres_dsn, clock, abkit_host, tmp_path):
    async def login(_):
        return web.Response(content_type="text/html", text="""
            <form action="/cabinet" method="post">
              <input name="code" style="position:absolute;left:8px;top:70px">
              <button style="position:absolute;left:8px;top:8px;width:105px;height:48px;
                             appearance:none;border:0;background:#00c000">
                Перевірка
              </button>
            </form>
        """)

    async def cabinet(request):
        assert (await request.post())["code"] == TEXT
        response = web.Response(content_type="text/html", text="<h1 id='connected'>Кабінет</h1>")
        response.set_cookie("test_session", "invented_value")
        return response

    site = web.Application()
    site.add_routes([web.get("/", login), web.post("/cabinet", cabinet)])
    api = await open_ready(open_client, postgres_dsn, tmp_path)
    async with TestServer(site) as website, ClientSession() as session:
        class TestFlow:
            async def begin(self):
                return str(website.make_url("/"))

            async def check(self, page):
                if urlsplit(page.url).path != "/cabinet":
                    return None
                assert await page.evaluate("() => !!document.querySelector('#connected')")
                return LoginResult({"cookies": await page.cookies()}, "+380•••••12", None)

        store = api.app[ACCOUNTS]
        engine = BrowserEngine(tmp_path / "engine", session, host=abkit_host)
        manager = LoginManager(engine, store, clock, tmp_path)
        manager.register_flow("atb", TestFlow)
        app = create_panel(manager, store, api.app[DATABASE], allowed_peer="127.0.0.1")
        async with TestClient(TestServer(app)) as panel:
            yield panel


async def account(panel, chain="atb"):
    response = await panel.get("/api/accounts")
    assert response.status == 200
    return next(account for account in await response.json() if account["chain"] == chain)


async def challenge_frame(socket):
    async with asyncio.timeout(10):
        while True:
            frame = await socket.receive_bytes()
            with Image.open(io.BytesIO(frame)) as image:
                assert image.format == "JPEG"
                assert image.quantization[0][0] == 10  # JPEG quality 70 luminance table.
                red, green, blue = image.getpixel((25, 24))
                if green > 150 and red < 40 and blue < 40:
                    return


async def click(socket, x, y):
    await socket.send_json([
        {"type": "mouse", "action": action, "x": x, "y": y, "button": "left", "clicks": 1}
        for action in ("down", "up")
    ])


@pytest.mark.browser
async def test_human_verification_in_ingress(login_panel, tmp_path, caplog):
    panel = login_panel
    caplog.set_level("DEBUG")
    response = await panel.get("/", headers={"X-Ingress-Path": "/api/hassio_ingress/test"})
    assert '<base href="/api/hassio_ingress/test/">' in await response.text()
    assert (await panel.get("/panel.js")).status == 200
    assert not (await account(panel, "varus"))["login_supported"]
    assert (await panel.get("/api/accounts/varus/login")).status == 501

    async with panel.ws_connect(LOGIN) as socket:
        await challenge_frame(socket)
        with pytest.raises(WSServerHandshakeError) as error:
            await panel.ws_connect(LOGIN)
        assert error.value.status == 409
        assert (await account(panel))["state"] == "needs_login"
        assert stat.S_IMODE((tmp_path / "accounts/atb/profile").stat().st_mode) == 0o700
        with pytest.raises(TimeoutError):
            await socket.receive(timeout=0.6)
        await click(socket, 60, 81)
        await socket.send_json([{"type": "text", "text": TEXT}])
        await click(socket, *POINT)
        async with asyncio.timeout(10):
            while (message := await socket.receive()).type == WSMsgType.BINARY:
                pass
        assert message.json() == {"status": "connected"}
    atb = await account(panel)
    assert (atb["state"], atb["label"]) == ("connected", "+380•••••12")
    assert "invented_value" not in str(atb)
    assert TEXT not in caplog.text
    assert "invented_value" not in caplog.text
    response = await panel.delete("/api/accounts/atb")
    assert (await response.json())["state"] == "needs_login"
    assert not (tmp_path / "accounts/atb/profile").exists()


@pytest.mark.browser
async def test_abandoned_login_ends_without_changing_account(login_panel, clock):
    panel = login_panel
    before = await account(panel)
    async with panel.ws_connect(LOGIN) as socket:
        await challenge_frame(socket)
        clock.advance(timedelta(minutes=10))
        message = await socket.receive(timeout=5)
        assert message.json() == {"status": "idle"}
        assert (await socket.receive(timeout=5)).type == WSMsgType.CLOSE
    assert await account(panel) == before

    async with panel.ws_connect(LOGIN) as socket:
        await challenge_frame(socket)
    assert await account(panel) == before
