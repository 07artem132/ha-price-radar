import asyncio
import json
import re
from datetime import timedelta
from urllib.parse import urlencode

import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.browser import AbHost
from price_radar.app.http import USER_AGENT, HostPaused, HttpResponse, ReplayResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.recipe_network import XML_BYTES, RecipeResourceError, recipe_body_reader
from price_radar.app.recipe_search import BUILTIN_RECIPE_PROFILES, SHUBA, RecipeJsonApi, RecipeSearchSettings, RecipeSiteProfile
from price_radar.app.recipe_suggestions import RecipeSuggestions
from price_radar.app.recipe_urls import RecipeURLPolicy, RecipeURLSource, validate_recipe_url
from price_radar.app.server import (
    ACCOUNTS, CART, DATABASE, DISCOVERY, HTTP, LOGIN_MANAGER, MATCHING, RECIPE_NETWORK,
    RECIPE_COMMANDS, RECIPE_PLANS, RECIPE_POLICIES, RECIPE_SEARCH, RECIPE_SUGGESTIONS,
)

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
async def recipe_panel(open_client, postgres_dsn, tmp_path, clock):
    async def open_(transport, *, settings=lambda: RecipeSearchSettings(profiles=(SHUBA,)),
                    seasonal=None, **database_options):
        browser = ReplayTransport({})
        api = await open_client(postgres_dsn, transport=transport, browser=browser, panel_port=0,
                                data_dir=tmp_path, recipe_settings=settings, **database_options)
        async with asyncio.timeout(5):
            await api.app[DATABASE].wait_ready()
        suggestions = api.app[RECIPE_SUGGESTIONS] if seasonal is None else RecipeSuggestions(
            api.app[DATABASE], api.app[DISCOVERY], clock, api.app[RECIPE_SEARCH], api.app[RECIPE_POLICIES],
            seasonal=seasonal,
        )
        panel = TestClient(TestServer(create_panel(api.app[LOGIN_MANAGER], api.app[ACCOUNTS], api.app[DATABASE],
                                                  allowed_peer="127.0.0.1", recipe_search=api.app[RECIPE_SEARCH],
                                                  recipe_policies=api.app[RECIPE_POLICIES], discovery=api.app[DISCOVERY],
                                                  matching=api.app[MATCHING], clock=clock, cart_api=api.app[CART],
                                                  recipe_plans=api.app[RECIPE_PLANS], recipe_commands=api.app[RECIPE_COMMANDS],
                                                  recipe_suggestions=suggestions)))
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
    assert (await api.get("/recipes/sources")).status == 404
    settings = RecipeSearchSettings(enabled=False, profiles=(SHUBA,))
    assert (await panel.post(PATH, json=INPUT)).status == 403
    assert not replay.requests


async def test_builtin_forms_send_only_the_first_page_and_return_clean_recipe_links(recipe_panel, clock):
    query = "що приготувати з курки & +?"
    cases = [
        ("klopotenko.com", "GET", "/?" + urlencode({"s": query}), None,
         '<article class="type-post"><a href="/other-post/">Стаття</a></article>'
         '<article class="type-ranna_recipe"><p><a href="/test-dish/?utm_source=x">Зразок</a>'
         '<a href="/test-dish">Дублікат</a><a rel="next" href="/page">Далі</a></article>'
         '<footer><a href="/about/">Про сайт</a></footer>',
         "/test-dish/"),
        ("shuba.life", "GET", "/search?" + urlencode({"term": query}), None,
         '<a href="/recipes/1-test?utm_source=x">Зразок</a>', "/recipes/1-test"),
        ("picantecooking.com", "GET", "/uk/poshuk?" + urlencode({"q": query}), None,
         '<a href="/pl/recipe/test">Інша мова</a><a href="/uk/recipe/test?utm_source=x">Зразок</a>',
         "/uk/recipe/test"),
        ("www.smachno.in.ua", "POST", "/view_search.php", {"search": query, "submit": "Знайти"},
         '<a href="https://smachno.in.ua/prygotuvannya.php?id=4&amp;utm_source=x#ref">Зразок</a>'
         '<a href="/prygotuvannya.php?id=4">Дублікат</a>'
         '<a href="/prygotuvannya.php">Без ідентифікатора</a>'
         '<a href="http://www.smachno.in.ua/prygotuvannya.php?id=5">HTTP</a>'
         '<a href="/prygotuvannya.php?id=6">Другий зразок</a>',
         "/prygotuvannya.php?id=4"),
    ]
    responses = {}
    for host, method, path, fields, html, result in cases:
        root = f"https://{host}"
        responses["GET", root + "/robots.txt"] = NOT_FOUND
        responses[method, root + path] = HttpResponse(
            200, (html + '<a rel="next" href="?page=2">Далі</a>').encode(), HTML,
        )
    replay = ReplayTransport(responses)
    _, panel, browser = await recipe_panel(
        replay, settings=lambda: RecipeSearchSettings(profiles=BUILTIN_RECIPE_PROFILES),
    )
    hosts = [case[0] for case in cases]
    catalog = await panel.get("/recipes/sources")
    assert catalog.headers["Cache-Control"] == "no-store"
    assert [row["source"] for row in (await catalog.json())["sources"]] == hosts
    assert not replay.requests

    request = asyncio.create_task(panel.post(PATH, json={"query": query, "sources": hosts}))
    async with asyncio.timeout(3):
        await seen(replay, len(hosts))
        clock.advance(timedelta(seconds=1))
        response = await request
    assert response.status == 200
    rows = (await response.json())["sources"]
    assert [row["source"] for row in rows] == hosts
    for row, (host, method, path, fields, _, result) in zip(rows, cases, strict=True):
        expected = [{"title": "Зразок", "url": f"https://{host}{result}"}]
        if fields is not None:
            expected.append({"title": "Другий зразок", "url": f"https://{host}/prygotuvannya.php?id=6"})
        assert row["status"] == "ok" and row["results"] == expected
        assert replay.request_data[replay.requests.index((method, f"https://{host}{path}"))] == fields
    assert set(replay.requests) == responses.keys() and len(replay.requests) == len(responses)
    assert not browser.requests


async def test_documented_json_api_filters_and_caps_results(recipe_panel, clock):
    source = RecipeURLSource("synthetic.example", ("alias.synthetic.example",))
    profile = RecipeSiteProfile("Синтетичне джерело", source, RecipeURLPolicy(re.compile(r"/dish/\d+")),
                                RecipeJsonApi("/api/search", "phrase", "items", "label", "link"))
    query = ("GET", f"https://{source.host}/api/search?" + urlencode({"phrase": QUERY}))
    rows = [
        {"label": "<b>Зразок</b>", "link": "https://alias.synthetic.example/dish/1?via=search#ref"},
        {"label": "Дублікат", "link": "/dish/1"},
        {"label": "Інший сайт", "link": "https://other.example/dish/1"},
        {"label": "Завелика назва" * 30, "link": "/dish/2"},
        {"label": "Сторінка", "link": "/news/2"},
        *({"label": f"Зразок {i}", "link": f"/dish/{i}"} for i in range(3, 15)),
    ]
    replay = ReplayTransport({
        ("GET", f"https://{source.host}/robots.txt"): NOT_FOUND,
        query: HttpResponse(200, json.dumps({"items": rows, "next": "/api/search?page=2"}).encode(),
                            {"Content-Type": "application/json"}),
    })
    _, panel, _ = await recipe_panel(replay, settings=lambda: RecipeSearchSettings(profiles=(profile,)))
    response = await finish(clock, panel.post(PATH, json={"query": QUERY, "sources": [source.host]}))
    row, = (await response.json())["sources"]
    assert row["status"] == "ok"
    assert row["results"] == [
        {"title": title, "url": f"https://{source.host}/dish/{number}"}
        for number, title in [(1, "<b>Зразок</b>"), *((i, f"Зразок {i}") for i in range(3, 12))]
    ]
    assert replay.requests == [("GET", f"https://{source.host}/robots.txt"), query]


async def test_empty_and_failed_sources_do_not_hide_a_success(recipe_panel, clock, caplog):
    query = "що приготувати з курки"
    requests = [
        ("GET", "https://shuba.life/search?" + urlencode({"term": query})),
        ("GET", "https://picantecooking.com/uk/poshuk?" + urlencode({"q": query})),
        ("POST", "https://www.smachno.in.ua/view_search.php"),
    ]
    hosts = ["shuba.life", "picantecooking.com", "www.smachno.in.ua"]
    caplog.set_level("DEBUG")
    secret = "невидимі дані відповіді"
    replay = ReplayTransport({
        **{("GET", f"https://{host}/robots.txt"): NOT_FOUND for host in hosts},
        requests[0]: RESULTS,
        requests[1]: HttpResponse(200, b'<a href="?page=2">Next</a>', HTML),
        requests[2]: HttpResponse(503, secret.encode(), HTML),
    })
    _, panel, _ = await recipe_panel(replay, settings=lambda: RecipeSearchSettings(profiles=BUILTIN_RECIPE_PROFILES))
    request = asyncio.create_task(panel.post(PATH, json={"query": query, "sources": hosts}))
    async with asyncio.timeout(3):
        await seen(replay, len(hosts))
        clock.advance(timedelta(seconds=1))
        response = await request
    assert response.status == 200
    found, empty, failed = (await response.json())["sources"]
    assert found["results"] == [{"title": "<Test>", "url": ROOT + "/recipes/1-test"}]
    assert empty["status"] == "empty" and empty["message"] == "Змініть запит"
    assert failed["status"] == "error" and secret not in failed["message"]
    assert set(replay.requests) == {*(("GET", f"https://{host}/robots.txt") for host in hosts), *requests}
    assert all(value not in caplog.text for value in (query, secret, "<Test>", ROOT, requests[0][1]))


@pytest.mark.browser
async def test_recipe_panel_searches_only_on_submit_and_renders_text(recipe_panel, clock, abkit_host, tmp_path):
    picante = ("GET", "https://picantecooking.com/uk/poshuk?" + urlencode({"q": QUERY}))
    replay = ReplayTransport({
        ROBOTS: NOT_FOUND,
        SEARCH: RESULTS,
        ("GET", "https://picantecooking.com/robots.txt"): NOT_FOUND,
        picante: HttpResponse(503, b"fixture", TEXT),
    })
    _, panel, browser = await recipe_panel(
        replay, settings=lambda: RecipeSearchSettings(profiles=BUILTIN_RECIPE_PROFILES),
    )

    async with asyncio.timeout(10):
        host = await AbHost.start(abkit_host, tmp_path / "test-panel-browser")
        try:
            block = (await host.call("open", url=str(panel.make_url("/"))))["block"]

            async def evaluate(js):
                return (await host.call("eval", block=block, function=js, world="page"))["value"]

            after = 0
            while True:
                batch = await host.call("events", block=block, after=after, wait=True)
                if any(event["type"] == "loaded" for event in batch["events"]):
                    break
                after = batch["next"]
            assert await evaluate("""() => {
                [...document.querySelectorAll('button')].find(button => button.textContent === 'Рецепти').click();
                return !document.querySelector('#recipe-section').hidden;
            }""")

            async def until(js):
                while not (value := await evaluate(js)):
                    await asyncio.sleep(0.01)
                return value

            await until("() => !document.querySelector('#recipe-search').hidden")
            assert await evaluate("""() => {
                const form = document.querySelector('#recipe-search');
                form.querySelector('[value="shuba.life"]').click();
                form.querySelector('[value="picantecooking.com"]').click();
                form.requestSubmit();
                const input = form.querySelector('input[type="search"]');
                input.value = 'борщ';
                input.dispatchEvent(new Event('input', {bubbles: true}));
                return input.value === 'борщ';
            }""")
            assert not replay.requests
            await evaluate("() => { document.querySelector('#recipe-search').requestSubmit(); return true; }")
            await seen(replay, 2)
            clock.advance(timedelta(seconds=1))
            assert await until("""() => {
                const results = document.querySelector('#recipe-results');
                const link = results.querySelector('a');
                return link && results.children.length === 2 && {
                    title: link.textContent, url: link.href, html: !!link.querySelector('test'),
                    links: results.querySelectorAll('a').length,
                };
            }""") == {"title": "<Test>", "url": ROOT + "/recipes/1-test", "html": False, "links": 1}
            assert set(replay.requests) == {ROBOTS, SEARCH, picante, ("GET", "https://picantecooking.com/robots.txt")}
            assert len(replay.requests) == 4 and not browser.requests
        finally:
            await host.close()


@pytest.mark.parametrize("blocked_on_robots", [True, False])
async def test_disable_cancels_an_active_search_without_restarting(recipe_panel, clock, blocked_on_robots):
    blocked = asyncio.get_running_loop().create_future()
    responses = {ROBOTS: NOT_FOUND, SEARCH: RESULTS}
    responses[ROBOTS if blocked_on_robots else SEARCH] = ReplayResponse(
        200, TEXT if blocked_on_robots else HTML, (blocked,),
    )
    replay = ReplayTransport(responses)
    settings = RecipeSearchSettings(profiles=(SHUBA,))
    api, panel, _ = await recipe_panel(replay, settings=lambda: settings)
    request = asyncio.create_task(panel.post(PATH, json=INPUT))
    await seen(replay, 1)
    if not blocked_on_robots:
        clock.advance(timedelta(seconds=1))
        await seen(replay, 2)
    settings = RecipeSearchSettings(enabled=False, profiles=(SHUBA,))
    api.app[RECIPE_SEARCH].settings_changed()
    async with asyncio.timeout(2):
        response = await request
    assert response.status == 403 and response.headers["Cache-Control"] == "no-store"
    assert blocked.cancelled()
    assert (await panel.get("/recipes")).status == 403
    catalog = await panel.get("/recipes/sources")
    assert await catalog.json() == {"enabled": False, "sources": []}
    settings = RecipeSearchSettings(profiles=(SHUBA,))
    api.app[RECIPE_SEARCH].settings_changed()
    assert (await panel.get("/recipes")).status == 200
    assert replay.requests == ([ROBOTS] if blocked_on_robots else [ROBOTS, SEARCH])
