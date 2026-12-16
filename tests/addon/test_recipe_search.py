import asyncio
import re
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.http import USER_AGENT, HostPaused, HttpResponse, ReplayResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.recipe_network import XML_BYTES, RecipeResourceError, recipe_body_reader
from price_radar.app.recipe_search import SHUBA, RecipeSearchSettings
from price_radar.app.recipe_urls import RecipeURLPolicy, validate_recipe_url
from price_radar.app.server import ACCOUNTS, DATABASE, HTTP, LOGIN_MANAGER, RECIPE_NETWORK, RECIPE_SEARCH

ROOT = "https://shuba.life"
ROBOTS = ("GET", ROOT + "/robots.txt")
QUERY = "борщ"
SEARCH = ("GET", ROOT + "/search?" + urlencode({"term": QUERY}))
PATH = "/recipes/search"
INPUT = {"query": QUERY, "sources": ["shuba.life"]}
HTML = {"Content-Type": "text/html; charset=utf-8"}
TEXT = {"Content-Type": "text/plain; charset=utf-8"}
NOT_FOUND = HttpResponse(404, b"", {})
RESULTS = HttpResponse(200, b'''<a href="/recipes/1-test?utm_source=search">&lt;Test&gt;</a>
<a href="https://shuba.life/recipes/1-test">Duplicate</a>
<a href="https://else.example/recipes/2-test">External</a>
<a href="/articles/3-test">Article</a>''', HTML, {"irrelevant": "cookie"})


@pytest.fixture
async def recipe_panel(open_client, postgres_dsn, tmp_path):
    async def open_(transport, *, settings=lambda: RecipeSearchSettings(profiles=(SHUBA,))):
        browser = ReplayTransport({})
        api = await open_client(postgres_dsn, transport=transport, browser=browser, panel_port=0,
                                data_dir=tmp_path, recipe_settings=settings)
        async with asyncio.timeout(5):
            await api.app[DATABASE].wait_ready()
        panel = TestClient(TestServer(create_panel(api.app[LOGIN_MANAGER], api.app[ACCOUNTS], api.app[DATABASE],
                                                  allowed_peer="127.0.0.1", recipe_search=api.app[RECIPE_SEARCH])))
        await panel.start_server()
        panels.append(panel)
        return api, panel, browser

    panels = []
    yield open_
    await asyncio.gather(*(panel.close() for panel in panels))


async def seen(transport, count, *, timeout=2):
    async with asyncio.timeout(timeout):
        while len(transport.requests) < count:
            await asyncio.sleep(0)


async def finish(clock, call, *, timeout=2):
    task = asyncio.ensure_future(call)
    async with asyncio.timeout(timeout):
        try:
            while not task.done():
                await asyncio.sleep(0.001)
                clock.advance(timedelta(milliseconds=25))
            return await task
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("directives", [b"Crawl-delay: 2\nRequest-rate: 2/10", b"Crawl-delay: 5\nRequest-rate: 2/4"])
async def test_first_form_uses_shared_rules_from_robots_start(recipe_panel, clock, directives):
    body = asyncio.get_running_loop().create_future()
    replay = ReplayTransport({ROBOTS: ReplayResponse(200, TEXT, (body,)), SEARCH: RESULTS})
    _, panel, browser = await recipe_panel(replay)
    first = asyncio.create_task(panel.post(PATH, json=INPUT, headers={"X-Ingress-Path": "/ha/ingress/radar"}))
    second = asyncio.create_task(panel.post(PATH, json=INPUT))
    await seen(replay, 1)
    clock.advance(timedelta(seconds=2))
    body.set_result(b"User-agent: *\nCrawl-delay: 70\n\nUser-agent: PriceRadar\nDisallow: /\n"
                    + directives + b"\nSitemap: https://shuba.life/sitemap.xml\n")
    clock.advance(timedelta(seconds=2, milliseconds=999))
    for _ in range(15):
        await asyncio.sleep(0)
    assert replay.requests == [ROBOTS]
    # Allow DB persistence after publishing the rules, without advancing to robots completion + 5 s.
    clock.advance(timedelta(milliseconds=1))
    await seen(replay, 2)
    assert replay.requests == [ROBOTS, SEARCH]
    clock.advance(timedelta(seconds=4, milliseconds=999))
    for _ in range(10):
        await asyncio.sleep(0)
    assert replay.requests == [ROBOTS, SEARCH]
    clock.advance(timedelta(milliseconds=1))
    async with asyncio.timeout(2):
        for task in (first, second):
            response = await task
            assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
            source, = (await response.json())["sources"]
            assert source["status"] == "ok"
            assert source["results"] == [{"title": "<Test>", "url": ROOT + "/recipes/1-test"}]
    assert replay.requests == [ROBOTS, SEARCH, SEARCH]
    assert replay.request_headers == [{"User-Agent": USER_AGENT}] * 3
    assert not browser.requests


async def test_robots_404_ttl_and_failed_single_flight(recipe_panel, clock):
    responses = {ROBOTS: NOT_FOUND, SEARCH: RESULTS}
    replay = ReplayTransport(responses)
    _, panel, _ = await recipe_panel(replay)
    for _ in range(2):
        assert (await finish(clock, panel.post(PATH, json=INPUT))).status == 200
    assert replay.requests == [ROBOTS, SEARCH, SEARCH]

    clock.advance(timedelta(hours=24))
    body = asyncio.get_running_loop().create_future()
    responses[ROBOTS] = body
    first = asyncio.create_task(panel.post(PATH, json=INPUT))
    second = asyncio.create_task(panel.post(PATH, json=INPUT))
    await seen(replay, 4)
    body.set_result(HttpResponse(503, b"Unavailable", TEXT))
    async with asyncio.timeout(2):
        for task in (first, second):
            source, = (await (await task).json())["sources"]
            assert source["status"] == "error" and source["results"] == []
    assert replay.requests == [ROBOTS, SEARCH, SEARCH, ROBOTS]


@pytest.mark.parametrize(("for_robots", "status", "headers", "chunks", "read", "paused"), [
    (True, 200, TEXT, (b"a" * (512 * 1024), b"!", b"unread"), 512 * 1024 + 1, False),
    (False, 200, HTML, (b"a" * (2 * 1024 * 1024), b"!", b"unread"), 2 * 1024 * 1024 + 1, False),
    (False, 200, TEXT, (b"unread",), 0, False),
    (False, 301, {"Location": "https://else.example/"}, (b"unread",), 0, False),
    (False, 503, HTML, (b"unread",), 0, False),
    (False, 403, HTML, (b"unread",), 0, True),
    (False, 429, HTML, (b"unread",), 0, True),
    (False, 200, {**HTML, "CF-Mitigated": "challenge"}, (b"unread",), 0, True),
    (True, 200, HTML, (b"<title>Just a moment", b"unread"), 20, True),
    (False, 200, HTML, (b'<form id="captcha-', b'form">', b"unread"), 24, True),
])
async def test_response_failure_stops_reading_without_fallback(
    recipe_panel, clock, for_robots, status, headers, chunks, read, paused,
):
    key = ROBOTS if for_robots else SEARCH
    replay = ReplayTransport({ROBOTS: NOT_FOUND, key: ReplayResponse(status, headers, chunks)})
    api, panel, browser = await recipe_panel(replay)
    response = await finish(clock, panel.post(PATH, json=INPUT))
    source, = (await response.json())["sources"]
    assert source["status"] == ("paused" if paused else "error") and source["results"] == []
    expected = [ROBOTS] if for_robots else [ROBOTS, SEARCH]
    assert replay.requests == expected and replay.response_bytes_read[-1] == read
    if paused:
        clock.advance(timedelta(minutes=59))
        with pytest.raises(HostPaused):
            await api.app[HTTP].request("GET", ROOT + "/same-host-store-call")
        assert replay.requests == expected
    assert not browser.requests


async def test_ten_seconds_includes_body_but_not_waiting_for_host(recipe_panel, clock):
    blocked_chunk = asyncio.get_running_loop().create_future()
    replay = ReplayTransport({ROBOTS: NOT_FOUND, SEARCH: ReplayResponse(200, HTML, (b"prefix", blocked_chunk))})
    _, panel, browser = await recipe_panel(replay)
    task = asyncio.create_task(panel.post(PATH, json=INPUT))
    await seen(replay, 1)
    clock.advance(timedelta(seconds=1))
    await seen(replay, 2)
    clock.advance(timedelta(seconds=9, milliseconds=999))
    assert not task.done()
    clock.advance(timedelta(milliseconds=1))
    async with asyncio.timeout(2):
        source, = (await (await task).json())["sources"]
    assert source["status"] == "error" and replay.response_bytes_read == [0, 6]
    assert blocked_chunk.cancelled() and replay.requests == [ROBOTS, SEARCH] and not browser.requests


async def test_replay_preserves_form_fields_and_stops_at_xml_limit(recipe_panel, clock):
    post = ("POST", ROOT + "/form")
    xml = ("GET", ROOT + "/sitemap.xml")
    media = {"Content-Type": "application/xml"}
    block = b"a" * (64 * 1024)
    replay = ReplayTransport({
        ROBOTS: NOT_FOUND,
        post: ReplayResponse(200, HTML, (b"response",)),
        xml: ReplayResponse(200, media, (block,) * (XML_BYTES // len(block)) + (b"!", b"unread")),
    })
    api, _, _ = await recipe_panel(replay)
    network = api.app[RECIPE_NETWORK]
    fields = {"search": QUERY, "submit": "Знайти"}
    target = validate_recipe_url(post[1], SHUBA.source, RecipeURLPolicy(re.compile("/form")))
    response = await finish(clock, network.request("POST", target, SHUBA.source, data=fields,
                                                   read_body=recipe_body_reader(frozenset({"text/html"}), 128)))
    assert response.body == b"response"
    target = validate_recipe_url(xml[1], SHUBA.source, RecipeURLPolicy(re.compile(r"/sitemap\.xml")))
    with pytest.raises(RecipeResourceError, match="перевищує"):
        await finish(clock, network.request("GET", target, SHUBA.source,
                                            read_body=recipe_body_reader(frozenset({"application/xml"}), XML_BYTES)))
    assert replay.requests == [ROBOTS, post, xml]
    assert replay.request_data == [None, fields, None]
    assert replay.response_bytes_read == [0, 8, XML_BYTES + 1]


async def test_search_requires_explicit_json_action_and_enabled_source(recipe_panel):
    replay = ReplayTransport({})
    settings = RecipeSearchSettings()
    api, panel, _ = await recipe_panel(replay, settings=lambda: settings)
    assert (await panel.get("/recipes")).status == 200
    assert (await panel.post(PATH, json=INPUT)).status == 400
    settings = RecipeSearchSettings(profiles=(SHUBA,))
    assert (await panel.post(PATH, json={**INPUT, "query": "  "})).status == 400
    cross = await panel.post(PATH, json=INPUT, headers={"Sec-Fetch-Site": "cross-site"})
    assert cross.status == 403 and cross.headers["Cache-Control"] == "no-store"
    assert (await panel.post(PATH, data=INPUT)).status == 415
    assert (await api.post(PATH, json=INPUT)).status == 404
    settings = RecipeSearchSettings(enabled=False, profiles=(SHUBA,))
    assert (await panel.post(PATH, json=INPUT)).status == 403
    assert not replay.requests
