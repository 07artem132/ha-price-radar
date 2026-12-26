import asyncio
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL

from price_radar.app.clock import ManualClock
from price_radar.app.http import (
    AiohttpTransport, HostPaused, HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport,
    http_attempt_budget,
)

pytestmark = pytest.mark.asyncio


class NoAttemptLeft(Exception):
    pass


class NotifyingClock(ManualClock):
    def __init__(self):
        super().__init__(datetime(2025, 1, 20, tzinfo=UTC))
        self.waiting = asyncio.Event()

    async def sleep(self, seconds):
        self.waiting.set()
        await super().sleep(seconds)


@pytest.fixture
def catalog_budget():
    # Сценарій обриву можна запускати окремо й на коді без каталожного обліку.
    from price_radar.app.http import catalog_attempt_budget

    return catalog_attempt_budget


@pytest_asyncio.fixture
async def http_upstream(request):
    # Ізольований образ add-on запускає цей самий тест без плагінів HA та pytest-socket.
    if find_spec("pytest_socket") is not None:
        request.getfixturevalue("socket_enabled")
    requests = []
    handlers = {}
    clock = NotifyingClock()

    async def dispatch(request):
        requests.append((request.path, request.transport, clock.now()))
        return await handlers[request.path](request)

    app = web.Application()
    app.router.add_get("/{route}", dispatch)
    async with TestServer(app) as server, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=0.5)) as session:
        transport = AiohttpTransport(session)
        yield server.make_url, transport, clock, handlers, requests


async def test_disconnect_after_request_on_reused_socket_is_not_replayed(http_upstream):
    url, transport, clock, handlers, requests = http_upstream
    client = HttpClient(transport, clock, MemoryPauseStore())
    charged = []

    async def charge():
        if charged:
            raise NoAttemptLeft
        charged.append(clock.now())

    async def warm(_request):
        return web.Response(text="warm")

    async def disconnect(request):
        if len(requests) == 2:  # відповідь на першу відправку вже не доставляється
            request.transport.abort()
        return web.Response(text="second send")

    handlers.update({"/warm": warm, "/disconnect": disconnect})
    assert (await client.request("GET", str(url("/warm")))).body == b"warm"
    clock.advance(timedelta(seconds=1))
    with http_attempt_budget(charge), pytest.raises(aiohttp.ClientConnectionError):
        await client.request("GET", str(url("/disconnect")))
    assert len(charged) == 1
    assert [path for path, _, _ in requests] == ["/warm", "/disconnect"]
    assert requests[0][1] is requests[1][1]


@pytest.mark.parametrize(("status", "challenge"), [(403, False), (429, False), (403, True)])
async def test_paused_host_does_not_send_or_charge_again(http_upstream, catalog_budget, status, challenge):
    url, transport, clock, handlers, requests = http_upstream
    target = url("/denied")
    browser = ReplayTransport({("GET", str(target)): HttpResponse(200, b"browser", {})})
    client = HttpClient(transport, clock, MemoryPauseStore(), browser=browser)
    charged = []

    async def charge(host):
        charged.append(host)

    async def deny(_request):
        headers = {"CF-Mitigated": "challenge"} if challenge else {}
        return web.Response(status=status, headers=headers)

    handlers["/denied"] = deny
    with catalog_budget(charge):
        with pytest.raises(HostPaused) as first:
            await client.request("GET", str(target))
        assert first.value.status == status
        clock.advance(timedelta(seconds=1))
        with pytest.raises(HostPaused) as next_request:
            await client.request("GET", str(target))
    assert first.value.until == next_request.value.until
    assert charged == [target.host]
    assert len(requests) == 1
    assert not browser.requests


@pytest.mark.parametrize("failure", [NoAttemptLeft, ConnectionError])
async def test_redirect_destination_requires_a_separate_attempt(http_upstream, catalog_budget, failure):
    url, transport, clock, handlers, requests = http_upstream
    client = HttpClient(transport, clock, MemoryPauseStore())
    source = url("/redirect")
    destination = url("/destination").with_host("localhost")
    checked = []

    async def charge(host):
        checked.append(host)
        if host == destination.host:
            raise failure

    async def redirect(_request):
        return web.Response(status=302, headers={"Location": str(destination)})

    async def reached(_request):
        return web.Response(text="unaccounted redirect")

    handlers.update({"/redirect": redirect, "/destination": reached})
    with catalog_budget(charge):
        response = await client.request("GET", str(source))
        assert response.status == 302
        with pytest.raises(failure):
            await client.request("GET", str(source.join(URL(response.headers["Location"]))))
    assert checked == [source.host, destination.host]
    assert [path for path, _, _ in requests] == ["/redirect"]


@pytest.mark.parametrize(("failure", "permits"), [("unavailable", 2), ("timeout", 2), ("unavailable", 1)])
async def test_explicit_retry_waits_and_needs_another_permit(http_upstream, catalog_budget, failure, permits):
    url, transport, clock, handlers, requests = http_upstream
    client = HttpClient(transport, clock, MemoryPauseStore())
    target = url("/retry")
    checked = []
    release = asyncio.Event()

    async def charge(host):
        assert host == target.host
        checked.append(clock.now())
        if len(checked) > permits:
            raise NoAttemptLeft

    async def retry(_request):
        if len(requests) == 1:
            if failure == "timeout":
                await release.wait()
            return web.Response(status=503)
        return web.Response(text="retry")

    handlers["/retry"] = retry
    with catalog_budget(charge):
        task = asyncio.create_task(client.request("GET", str(target)))
        try:
            async with asyncio.timeout(2):
                await clock.waiting.wait()
                clock.advance(timedelta(milliseconds=999))
                await asyncio.sleep(0)
                assert len(checked) == len(requests) == 1
                clock.advance(timedelta(milliseconds=1))
                if permits == 1:
                    with pytest.raises(NoAttemptLeft):
                        await task
                else:
                    assert (await task).body == b"retry"
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
    assert checked[:permits] == [stamp for _, _, stamp in requests]
    assert checked[1] - checked[0] == timedelta(seconds=1)
