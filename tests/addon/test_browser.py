import asyncio
import hashlib
import io
import tarfile

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from price_radar.app.browser import BrowserCrashed, BrowserEngine, BrowserTransport, EngineBuild
from price_radar.app.clock import Clock
from price_radar.app.db import PostgresPauseStore
from price_radar.app.http import AiohttpTransport, BrowserUnavailable, ChallengeNotPassed, HttpClient, ReplayTransport
from price_radar.app.server import DATABASE

from test_storage import expect_database, health

ITEMS = {"items": [{"id": "1", "price": 59.9}]}
# Як у Cloudflare: без cookie — 403 зі сторінкою, що JS-ом ставить cookie і перезавантажується.
PASSING = "<script>setTimeout(() => { document.cookie = 'clearance=ok; path=/'; location.reload(); }, 300)</script>"
CAPTCHA = "<div class='g-recaptcha' data-sitekey='test'></div>"


class ChallengeSite:
    def __init__(self, challenge: str) -> None:
        self.challenge = challenge
        self.slow_started = asyncio.Event()
        self.app = web.Application()
        self.app.router.add_get("/{tail:.*}", self.handle)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        if request.cookies.get("clearance") != "ok":
            return web.Response(
                status=403, content_type="text/html", headers={"cf-mitigated": "challenge"},
                text=f"<html><head><title>Just a moment...</title></head><body>{self.challenge}</body></html>",
            )
        if request.path == "/api/items":
            return web.json_response(ITEMS)
        if request.path == "/api/slow":
            self.slow_started.set()
            await asyncio.sleep(30)
        return web.Response(text="<html><head><title>Магазин</title></head></html>", content_type="text/html")


async def start_site(challenge: str):
    site = ChallengeSite(challenge)
    server = TestServer(site.app, host="127.0.0.1")
    await server.start_server()
    return site, server


@pytest.fixture
async def browser(abkit_host, tmp_path, socket_enabled):
    async with aiohttp.ClientSession() as session:
        transport = BrowserTransport(BrowserEngine(tmp_path / "abkit", session, host=abkit_host),
                                     tmp_path / "profile", challenge_timeout=10)
        yield transport
        await transport.aclose()


@pytest.mark.browser
async def test_challenge_passes_in_browser_and_cookie_is_reused(browser):
    site, server = await start_site(PASSING)
    try:
        url = str(server.make_url("/api/items"))
        response = await browser.request("GET", url, headers={"User-Agent": "PriceRadar", "Accept": "application/json"})
        assert (response.status, response.json()) == (200, ITEMS)
        assert response.headers["content-type"].startswith("application/json")
        again = await browser.request("GET", url, headers={})
        assert again.json() == ITEMS
    finally:
        await server.close()


@pytest.mark.browser
async def test_captcha_is_not_solved(abkit_host, tmp_path, socket_enabled):
    site, server = await start_site(CAPTCHA)
    try:
        async with aiohttp.ClientSession() as session:
            transport = BrowserTransport(BrowserEngine(tmp_path / "abkit", session, host=abkit_host),
                                         tmp_path / "profile", challenge_timeout=3)
            try:
                with pytest.raises(ChallengeNotPassed):
                    await transport.request("GET", str(server.make_url("/api/items")), headers={})
            finally:
                await transport.aclose()
    finally:
        await server.close()


@pytest.mark.browser
async def test_host_exit_mid_scan_fails_request_and_next_starts_new_process(browser):
    site, server = await start_site(PASSING)
    try:
        await browser.request("GET", str(server.make_url("/api/items")), headers={})
        first = browser._host.pid
        slow = asyncio.create_task(browser.request("GET", str(server.make_url("/api/slow")), headers={}))
        await asyncio.wait_for(site.slow_started.wait(), 10)
        browser._host._process.kill()
        with pytest.raises(BrowserCrashed):
            await asyncio.wait_for(slow, 10)
        response = await browser.request("GET", str(server.make_url("/api/items")), headers={})
        assert response.json() == ITEMS
        assert browser._host.pid != first
    finally:
        await server.close()


@pytest.mark.browser
async def test_http_client_reaches_json_through_browser_and_health_shows_it(
    browser, open_client, postgres_dsn,
):
    site, server = await start_site(PASSING)
    client = await open_client(postgres_dsn, transport=ReplayTransport({}), browser=browser)
    await expect_database(client, "ok")
    try:
        async with aiohttp.ClientSession() as session:
            http = HttpClient(AiohttpTransport(session), Clock(), PostgresPauseStore(client.app[DATABASE]),
                              browser=browser)
            response = await http.request("GET", str(server.make_url("/api/items")))
        assert response.json() == ITEMS
        current = await health(client)
        assert current["hosts"]["127.0.0.1"]["transport"] == "browser"
        assert current["browser"] == {"state": "ready"}
    finally:
        await server.close()


def engine_archive() -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        script = b"#!/bin/sh\n"
        info = tarfile.TarInfo("abkit/ABHost")
        info.size, info.mode = len(script), 0o755
        tar.addfile(info, io.BytesIO(script))
    return buffer.getvalue()


@pytest.fixture
async def engine_server(socket_enabled):
    archive = engine_archive()

    async def download(request: web.Request) -> web.Response:
        return web.Response(body=archive)

    app = web.Application()
    app.router.add_get("/abkit.tar.gz", download)
    server = TestServer(app, host="127.0.0.1")
    await server.start_server()
    yield server, hashlib.sha256(archive).hexdigest()
    await server.close()


async def test_engine_downloads_once_and_checks_sha256(engine_server, tmp_path):
    server, sha256 = engine_server
    build = EngineBuild("9.9.9", str(server.make_url("/abkit.tar.gz")), sha256)
    async with aiohttp.ClientSession() as session:
        engine = BrowserEngine(tmp_path, session, build=build)
        assert engine.as_dict() == {"state": "absent"}
        host = await engine.host()
        assert host == tmp_path / "9.9.9" / "abkit" / "ABHost"
        assert host.is_file()
        assert engine.as_dict() == {"state": "ready"}
        assert BrowserEngine(tmp_path, session, build=build).as_dict() == {"state": "ready"}


@pytest.mark.parametrize(("path", "sha256", "reason"), [
    ("/abkit.tar.gz", "0" * 64, "sha256_mismatch"),
    ("/missing.tar.gz", None, "download_failed: HTTP 404"),
])
async def test_engine_download_failure_is_reported(engine_server, tmp_path, path, sha256, reason):
    server, good = engine_server
    build = EngineBuild("9.9.9", str(server.make_url(path)), sha256 or good)
    async with aiohttp.ClientSession() as session:
        engine = BrowserEngine(tmp_path, session, build=build)
        with pytest.raises(BrowserUnavailable, match=reason):
            await engine.host()
        assert engine.as_dict() == {"state": "failed", "reason": reason}
        assert not (tmp_path / "9.9.9").exists()
        assert sorted(path.name for path in tmp_path.iterdir()) == []
