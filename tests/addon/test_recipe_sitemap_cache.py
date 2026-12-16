import asyncio
import re
from dataclasses import replace
from datetime import timedelta
from gzip import compress
from uuid import uuid4

import pytest

from price_radar.app.http import HttpResponse, ReplayResponse, ReplayTransport
from price_radar.app.recipe_search import SHUBA, RecipeSearchSettings
from price_radar.app.recipe_sitemaps import SITEMAP_PROFILE_ADDRESSES, SITEMAP_PUBLISHED_BYTES
from price_radar.app.recipe_urls import RecipeURLPolicy
from price_radar.app.server import DATABASE, SITEMAP_JOBS

from test_recipe_search import finish, recipe_panel, seen


ROOT = "https://shuba.life"
ROBOTS = ("GET", ROOT + "/robots.txt")
INDEX = ("GET", ROOT + "/sitemap.xml")
FIRST = ("GET", ROOT + "/recipes-uk.xml.gz")
SECOND = ("GET", ROOT + "/recipes-uk-2.xml")
THIRD = ("GET", ROOT + "/recipes-uk-3.xml")
PROFILE = replace(SHUBA, search_form=None, sitemap_policy=RecipeURLPolicy(re.compile(r"/[\w-]+\.xml(?:\.gz)?")))
INPUT = {"query": "борщ", "sources": ["shuba.life"]}
XML = {"Content-Type": "application/xml"}


def robots(*maps, visit=""):
    body = "User-agent: PriceRadar\nDisallow: /\n" + visit + "".join(f"Sitemap: {url}\n" for _, url in maps)
    return HttpResponse(200, body.encode(), {"Content-Type": "text/plain"})


def index(*maps):
    sections = "".join(f"<sitemap><loc>{url}</loc><lastmod>{date}</lastmod></sitemap>" for (_, url), date in maps)
    return HttpResponse(200, f"<sitemapindex>{sections}</sitemapindex>".encode(), XML)


def sitemap(number):
    return f"<urlset><url><loc>{ROOT}/recipes/{number}-borshch</loc></url></urlset>".encode()


async def search(clock, panel, *, query="борщ"):
    response = await finish(clock, panel.post("/recipes/search", json={**INPUT, "query": query}), timeout=12)
    assert response.status == 200
    source, = (await response.json())["sources"]
    return source


def settings():
    return RecipeSearchSettings(profiles=(PROFILE,))


async def test_index_refresh_retains_unchanged_sections_and_prunes_only_removed(recipe_panel, clock):
    maps = ((FIRST, "2025-01-10"), (SECOND, "2025-01-12"), (THIRD, "2025-01-11"))
    gz = compress(sitemap(1))
    responses = {ROBOTS: robots(INDEX), INDEX: index(*maps),
                 FIRST: ReplayResponse(200, {"Content-Type": "application/gzip"}, (gz[:1], gz[1:])),
                 SECOND: HttpResponse(200, compress(sitemap(2)), {**XML, "Content-Encoding": "gzip"}),
                 THIRD: HttpResponse(200, sitemap(3), XML)}
    replay = ReplayTransport(responses)
    _, panel, browser = await recipe_panel(replay, settings=settings)
    result = await search(clock, panel)
    assert result["coverage"] == "limited"
    assert len(result["results"]) == 2
    assert replay.requests == [ROBOTS, INDEX, SECOND, THIRD]
    assert len((await search(clock, panel))["results"]) == 3  # Тільки ще не прочитаний розділ.
    assert replay.requests[-1] == FIRST
    await search(clock, panel)
    assert len(replay.requests) == 5
    clock.advance(timedelta(days=1))
    responses[INDEX] = index((SECOND, "2025-01-19"), maps[2])
    responses[SECOND] = HttpResponse(200, sitemap(4), XML)
    result = await search(clock, panel)
    assert {row["url"].split("/")[-1] for row in result["results"]} == {"3-borshch", "4-borshch"}
    assert replay.requests[5:] == [ROBOTS, INDEX, SECOND]
    assert not browser.requests


async def test_direct_map_honors_index_lastmod_and_survives_removal_from_index(recipe_panel, clock):
    responses = {ROBOTS: robots(INDEX, FIRST), INDEX: index((FIRST, "2025-01-10"), (SECOND, "2025-01-12")),
                 FIRST: HttpResponse(200, sitemap(1), XML), SECOND: HttpResponse(200, sitemap(2), XML)}
    replay = ReplayTransport(responses)
    _, panel, _ = await recipe_panel(replay, settings=settings)
    assert len((await search(clock, panel))["results"]) == 2
    await search(clock, panel)  # Зафіксувати початкове значення lastmod з прочитаного індексу.
    calls = len(replay.requests)

    clock.advance(timedelta(days=1))
    responses[INDEX] = index((FIRST, "2025-01-19"))
    responses[FIRST] = HttpResponse(200, sitemap(3), XML)
    result = await search(clock, panel)
    assert [row["url"] for row in result["results"]] == [ROOT + "/recipes/3-borshch"]
    assert replay.requests[calls:] == [ROBOTS, INDEX, FIRST]

    clock.advance(timedelta(days=1))
    responses[INDEX] = index()
    result = await search(clock, panel)
    assert [row["url"] for row in result["results"]] == [ROOT + "/recipes/3-borshch"]
    assert replay.requests[calls + 3:] == [ROBOTS, INDEX]


@pytest.mark.parametrize("broken", ["gzip", "xml", "truncated-gzip", "waf"])
async def test_failed_stream_stops_and_preserves_the_last_good_section(recipe_panel, clock, broken):
    responses = {ROBOTS: robots(FIRST), FIRST: HttpResponse(200, sitemap(1), XML)}
    replay = ReplayTransport(responses)
    _, panel, browser = await recipe_panel(replay, settings=settings)
    before = await search(clock, panel)
    clock.advance(timedelta(days=7))
    if broken == "gzip":
        bomb = compress(b"<urlset>" + b" " * (8 * 1024 * 1024) + b"</urlset>")
        chunks = (bomb, b"unread")
        headers = {"Content-Type": "application/gzip"}
    elif broken == "truncated-gzip":
        chunks = (compress(sitemap(2))[:-4],)
        headers = {"Content-Type": "application/gzip"}
    elif broken == "waf":
        chunks = (b"<html><title>Just a moment...</title>", b"unread")
        headers = {"Content-Type": "text/html"}
    else:
        chunks = (sitemap(2).replace(b"</urlset>", b""), b"</wrong>", b"unread")
        headers = XML
    responses[FIRST] = ReplayResponse(200, headers, chunks)
    after = await search(clock, panel)
    assert after["results"] == before["results"]
    assert after["read_at"] == before["read_at"] and after["stale"] is True
    assert after["message"]
    if broken == "waf":
        assert after["status"] == "paused" and after["until"]
    assert replay.response_bytes_read[-1] < sum(map(len, chunks)) or broken == "truncated-gzip"
    assert not browser.requests


async def test_full_cache_replacement_is_atomic_and_growth_stops_reading(recipe_panel, clock):
    responses = {ROBOTS: robots(FIRST), FIRST: HttpResponse(200, sitemap(1), XML)}
    replay = ReplayTransport(responses)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    before = await search(clock, panel)
    database = api.app[DATABASE]
    filler = uuid4()
    async with database.acquire() as conn:
        # Імітуємо зайнятий іншими картами бюджет, не записуючи 48 МіБ тестового XML.
        await conn.execute("""
            INSERT INTO recipe_sitemaps
                (id, host, url, revision, kind, read_at, declarations, address_count, payload_bytes)
            SELECT $1, host, 'https://shuba.life/other.xml', 0, 'urlset', read_at, declarations,
                   $2 - address_count, $3 - payload_bytes
            FROM recipe_sitemaps WHERE url = $4
        """, filler, SITEMAP_PROFILE_ADDRESSES, SITEMAP_PUBLISHED_BYTES, FIRST[1])

    staged, resume = asyncio.Event(), asyncio.Event()

    async def tail():
        staged.set()
        await resume.wait()
        return b"</urlset>"

    clock.advance(timedelta(days=7))
    responses[FIRST] = ReplayResponse(200, XML, (sitemap(2).removesuffix(b"</urlset>"), tail()))
    pending = asyncio.create_task(search(clock, panel))
    try:
        await finish(clock, staged.wait(), timeout=12)
        async with database.acquire() as conn:
            assert (await conn.fetchval("""
                SELECT e.url FROM recipe_sitemaps AS s JOIN recipe_sitemap_entries AS e ON e.section = s.id
                WHERE s.url = $1
            """, FIRST[1])) == before["results"][0]["url"]
    finally:
        resume.set()
        replaced = await pending
    assert replaced["results"][0]["url"].endswith("/2-borshch")
    assert replaced["read_at"] > before["read_at"]

    clock.advance(timedelta(days=7))
    growth = sitemap(3).replace(b"3-borshch", b"333-borshch")
    responses[FIRST] = ReplayResponse(200, XML, (growth.removesuffix(b"</urlset>"), b"</urlset>"))
    after = await search(clock, panel)
    assert after["results"] == replaced["results"] and after["read_at"] == replaced["read_at"]
    assert "місце" in after["message"] and after["stale"]
    assert replay.response_bytes_read[-1] < len(growth)

    async with database.acquire() as conn:
        await conn.execute("UPDATE recipe_sitemaps SET payload_bytes = 1 WHERE id = $1", filler)
    extra = sitemap(4).replace(b"</urlset>", b"") + sitemap(5).removeprefix(b"<urlset>")
    responses[FIRST] = ReplayResponse(200, XML, (extra.removesuffix(b"</urlset>"), b"</urlset>"))
    after = await search(clock, panel)
    assert after["results"] == replaced["results"] and "межу адрес" in after["message"]
    assert replay.response_bytes_read[-1] < len(extra)


@pytest.mark.parametrize("status", [302, 403, 429, 503])
@pytest.mark.parametrize("failed_resource", [ROBOTS, FIRST], ids=["robots", "xml"])
async def test_failed_refresh_keeps_cache_without_following_redirects_or_retrying(
    recipe_panel, clock, status, failed_resource,
):
    responses = {ROBOTS: robots(FIRST), FIRST: HttpResponse(200, sitemap(1), XML)}
    replay = ReplayTransport(responses)
    _, panel, browser = await recipe_panel(replay, settings=settings)
    before = await search(clock, panel)
    clock.advance(timedelta(days=7))
    responses[failed_resource] = HttpResponse(status, b"", {"Location": SECOND[1]})
    after = await search(clock, panel)
    assert after["results"] == before["results"] and after["stale"]
    assert after["read_at"] == before["read_at"]
    expected = [ROBOTS, FIRST, ROBOTS] + ([FIRST] if failed_resource == FIRST else [])
    assert replay.requests == expected
    if status in (403, 429):
        assert after["status"] == "paused" and after["until"]
        assert (await search(clock, panel))["status"] == "paused"
        assert replay.requests == expected
    assert not browser.requests


async def test_xml_budget_is_shared_before_and_after_deferral(recipe_panel, clock):
    clock.advance(timedelta(hours=17, minutes=59))  # 23:59 UTC
    staged, resume = asyncio.Event(), asyncio.Event()

    async def tail():
        staged.set()
        await resume.wait()
        return b"</sitemapindex>"

    body = index((FIRST, "2025-01-20"), (SECOND, "2025-01-19"), (THIRD, "")).body
    responses = {ROBOTS: robots(INDEX, visit="Visit-time: 2355-0000\nVisit-time: 0005-0100\n"),
                 INDEX: ReplayResponse(200, XML, (body.removesuffix(b"</sitemapindex>"), tail())),
                 FIRST: HttpResponse(200, sitemap(1), XML), SECOND: HttpResponse(200, sitemap(2), XML),
                 THIRD: HttpResponse(200, sitemap(3), XML)}
    replay = ReplayTransport(responses)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    query = asyncio.create_task(panel.post("/recipes/search", json=INPUT))
    try:
        async with asyncio.timeout(12):
            # Рухаємо час лише після запису robots.txt, поки інтервал блокує перший XML.
            async with api.app[DATABASE].acquire() as conn:
                while not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM recipe_robots)"):
                    await asyncio.sleep(0.01)
            clock.advance(timedelta(seconds=58))
            await staged.wait()
            clock.advance(timedelta(seconds=2))
            resume.set()
            response = await query
        source, = (await response.json())["sources"]
        assert source["status"] == "deferred" and source["until"].endswith("00:05:00+00:00")
        assert replay.requests == [ROBOTS, INDEX]
        # Дочекатися завершення саме початкової дії, не запускаючи новий пошук.
        job = api.app[SITEMAP_JOBS]._jobs["shuba.life"].task
        clock.advance(timedelta(minutes=5))
        await finish(clock, job, timeout=12)
        assert replay.requests == [ROBOTS, INDEX, FIRST, SECOND]
    finally:
        resume.set()
        if not query.done():
            query.cancel()
            await asyncio.gather(query, return_exceptions=True)


async def test_window_started_before_midnight_stays_open_after_midnight(recipe_panel, clock):
    clock.advance(timedelta(hours=18, minutes=5))
    responses = {ROBOTS: robots(FIRST, visit="Visit-time: 2355-0010\n"),
                 FIRST: HttpResponse(200, sitemap(1), XML)}
    replay = ReplayTransport(responses)
    _, panel, _ = await recipe_panel(replay, settings=settings)
    assert (await search(clock, panel))["status"] == "ok"
    assert replay.requests == [ROBOTS, FIRST]


@pytest.mark.parametrize("outcome", ["runs", "cancel", "changed_rules", "changed_profile", "disabled", "restart"])
async def test_one_visit_time_job_across_midnight(recipe_panel, clock, outcome):
    clock.advance(timedelta(hours=17, minutes=50))  # 23:50 UTC
    responses = {ROBOTS: robots(INDEX, visit="Visit-time: 0005-0100\n"),
                 INDEX: index((FIRST, "2025-01-20"), (SECOND, "2025-01-19"), (THIRD, "")),
                 FIRST: HttpResponse(200, sitemap(1), XML), SECOND: HttpResponse(200, sitemap(2), XML),
                 THIRD: HttpResponse(200, sitemap(3), XML)}
    config = replace(settings(), robots_ttl=timedelta(minutes=10))
    replay = ReplayTransport(responses)
    api, panel, _ = await recipe_panel(replay, settings=lambda: config)
    first = await search(clock, panel)
    second = await search(clock, panel, query="Гарбуз")
    for reply in (first, second):
        assert reply["status"] == "deferred" and reply["until"].endswith("00:05:00+00:00")
    assert first["job_id"] == second["job_id"]
    assert replay.requests == [ROBOTS]
    if outcome == "cancel":
        async def cancel(job):
            response = await panel.post("/recipes/sitemap/cancel", json={"source": "shuba.life", "job_id": job})
            assert response.status == 200
            return (await response.json())["cancelled"]

        assert await cancel(first["job_id"])
        latest = await search(clock, panel)
        assert not await cancel(first["job_id"])
        assert await cancel(latest["job_id"])
    elif outcome == "changed_rules":
        responses[ROBOTS] = robots(INDEX, visit="Visit-time: 0200-0300\n")
        job = api.app[SITEMAP_JOBS]._jobs["shuba.life"].task
    elif outcome == "changed_profile":
        config = replace(config, profiles=(replace(PROFILE, revision=1),))
        api.app[SITEMAP_JOBS].reconcile()
    elif outcome == "disabled":
        config = replace(config, enabled=False)
        api.app[SITEMAP_JOBS].reconcile()
    elif outcome == "restart":
        await panel.close()
        await api.close()
        await recipe_panel(replay, settings=lambda: config)
    clock.advance(timedelta(minutes=15))
    if outcome == "runs":
        await finish(clock, seen(replay, 5, timeout=12), timeout=12)
        assert replay.requests == [ROBOTS, ROBOTS, INDEX, FIRST, SECOND]
    else:
        if outcome == "changed_rules":
            await finish(clock, job, timeout=12)
            clock.advance(timedelta(hours=2))
        assert replay.requests == ([ROBOTS, ROBOTS] if outcome == "changed_rules" else [ROBOTS])
