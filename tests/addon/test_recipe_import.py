import asyncio
import json
from dataclasses import replace
from datetime import timedelta

import pytest

from price_radar.app.browser import AbHost
from price_radar.app.http import HttpResponse, ReplayResponse, ReplayTransport
from price_radar.app.recipe_network import PAGE_BYTES
from price_radar.app.recipe_search import SMACHNO, RecipeSearchSettings
from price_radar.app.recipe_urls import RecipeURLSource
from price_radar.app.server import DATABASE, RECIPE_SEARCH
from test_recipe_search import HTML, NOT_FOUND, PATH, recipe_panel, seen

HOST = "https://www.smachno.in.ua"
URL = HOST + "/prygotuvannya.php?id=42"
IMPORT = "/recipes/import"
CONFIRM = IMPORT + "/confirm"
ROBOTS = ("GET", HOST + "/robots.txt")
PAGE = ("GET", URL)


def page(*ingredients, canonical="https://smachno.in.ua/prygotuvannya.php?id=42", stable=False):
    recipes = [{"@type": "Recipe", "name": "Страва <test>",
                "recipeIngredient": [row] if isinstance(row, str) else list(row),
                "recipeYield": "4 порції", "prepTime": "PT10M", "cookTime": "PT0.5S",
                "image": ["https://unknown.example/image.jpg", "https://cdn.example/image.jpg?tracking=x"],
                "recipeInstructions": "not-delivered"} for row in ingredients]
    if stable:
        recipes[0]["@id"] = "#dish"
    data = f'<link rel="CANONICAL" href="{canonical}"><script type="application/ld+json">'
    return HttpResponse(200, (data + json.dumps(recipes).replace("<", r"\u003c") + "</script>").encode(), HTML)


def settings(profile=SMACHNO, *, enabled=True):
    return RecipeSearchSettings(enabled=enabled, profiles=(profile,) if profile else ())


async def import_page(panel, clock, replay, url=URL, *, refresh_robots=False):
    robots_count = len(replay.requests)
    task = asyncio.create_task(panel.post(IMPORT, json={"url": url}))
    try:
        if refresh_robots:
            clock.advance(timedelta(seconds=1))
        if robots_count == 0 or refresh_robots:
            await seen(replay, robots_count + 1, timeout=5)
        clock.advance(timedelta(seconds=1))
        async with asyncio.timeout(3):
            return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def preview(panel, clock, replay, url=URL, *, refresh_robots=False):
    response = await import_page(panel, clock, replay, url, refresh_robots=refresh_robots)
    assert response.status == 200, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    return await response.json()


def selection(data, index=0):
    return {"preview_id": data["preview_id"], "dish_key": data["dishes"][index]["dish_key"]}


async def test_one_get_then_local_library_and_photo_policy(recipe_panel, clock, caplog):
    search_url = HOST + "/view_search.php"
    replay = ReplayTransport({
        ROBOTS: HttpResponse(200, b"User-agent: *\nDisallow: /\nCrawl-delay: 5\nHost: smachno.in.ua", {"Content-Type": "text/plain"}),
        ("POST", search_url): HttpResponse(200, b'<a href="/prygotuvannya.php?id=42&amp;tag=1">Test</a>', HTML),
        PAGE: page("500 г моркви", "2 яйця", canonical="https://outside.example/prygotuvannya.php?id=9"),
    })
    profile = replace(SMACHNO, photo_hosts=("cdn.example",))
    current = settings(profile)
    api, panel, browser = await recipe_panel(replay, settings=lambda: current)
    search = asyncio.create_task(panel.post(PATH, json={"query": "test", "sources": [profile.source.host]}))
    await seen(replay, 1)
    clock.advance(timedelta(seconds=5))
    async with asyncio.timeout(3):
        result, = (await (await search).json())["sources"][0]["results"]
    request = asyncio.create_task(panel.post(IMPORT, json={"url": result["url"]}))
    clock.advance(timedelta(seconds=4, milliseconds=999))
    for _ in range(10):
        await asyncio.sleep(0)
    assert replay.requests == [ROBOTS, ("POST", search_url)]
    clock.advance(timedelta(milliseconds=1))
    async with asyncio.timeout(3):
        response = await request
    data = await response.json()
    assert data["source_url"] == "https://smachno.in.ua/prygotuvannya.php?id=42"
    assert data["site_name"] == SMACHNO.name
    assert [dish["ingredients"][0]["raw"] for dish in data["dishes"]] == ["500 г моркви", "2 яйця"]
    assert data["dishes"][0]["photo_url"] == "https://cdn.example/image.jpg"
    assert data["dishes"][0]["times"] == [{"kind": "prep", "seconds": "600"}, {"kind": "cook", "seconds": "0.5"}]
    assert await (await panel.get("/recipes")).json() == []
    payload = selection(data)
    assert (await panel.post(CONFIRM, json=payload | {"ingredients": ["tampered"]})).status == 400
    assert (await panel.post(CONFIRM, json=payload | {"site_name": "tampered"})).status == 400
    first = await panel.post(CONFIRM, json=payload)
    assert first.status == 201, await first.text()
    saved = await first.json()
    repeat = await panel.post(CONFIRM, json=payload)
    assert repeat.status == 200 and await repeat.json() == saved
    row, = await (await panel.get("/recipes")).json()
    detail = f"/recipes/{row['id']}"
    details = await (await panel.get(detail)).json()
    assert {key: value for key, value in details.items() if key != "ingredients"} == {
        key: value for key, value in saved.items() if key != "ingredients"
    }
    assert [row["id"] for row in details["ingredients"]] == [row["id"] for row in saved["ingredients"]]
    for path in (detail + "/photo", f"{IMPORT}/{data['preview_id']}/{payload['dish_key']}/photo"):
        photo = await panel.get(path, allow_redirects=False)
        assert photo.status == 303
        assert photo.headers["Location"] == "https://cdn.example/image.jpg"
        assert photo.headers["Referrer-Policy"] == "no-referrer"
        assert photo.headers["Cache-Control"] == "no-store"
    assert "not-delivered" not in json.dumps(saved)
    current = settings(replace(profile, enabled=False))
    api.app[RECIPE_SEARCH].settings_changed()
    assert (await (await panel.get(detail)).json())["photo_url"] is None
    assert (await panel.get(detail + "/photo", allow_redirects=False)).status == 404
    assert (await panel.post(CONFIRM, json=payload)).status == 409
    assert (await panel.post(IMPORT, json={"url": URL})).status == 400
    assert (await panel.post(detail + "/delete", json={"revision": 1})).status == 400
    assert (await panel.post(detail + "/delete", json={"revision": 2, "confirm": True})).status == 409
    assert (await panel.post(detail + "/delete", json={"revision": 1, "confirm": True})).status == 204
    assert (await panel.get(detail)).status == 404
    assert replay.requests == [ROBOTS, ("POST", search_url), PAGE] and not browser.requests
    assert URL not in caplog.text and "500 г моркви" not in caplog.text


async def test_reordered_dishes_and_ambiguous_update_are_revision_bound(recipe_panel, clock):
    responses = {ROBOTS: NOT_FOUND, PAGE: page("500 г моркви", "2 яйця")}
    replay = ReplayTransport(responses)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    first = await preview(panel, clock, replay)
    records = []
    for index in range(2):
        response = await panel.post(CONFIRM, json=selection(first, index))
        if index == 1:
            assert response.status == 409
            response = await panel.post(CONFIRM, json=selection(first, index) | {"mode": "separate"})
        assert response.status == 201
        records.append(await response.json())

    responses[PAGE] = page("2 яйця", "500 г моркви")
    reordered = await preview(panel, clock, replay)
    assert await (await panel.post(CONFIRM, json=selection(reordered, 1))).json() == records[0]
    responses[PAGE] = page("600 г моркви", "2 яйця")
    updated = await preview(panel, clock, replay)
    choice = selection(updated)
    conflict = await panel.post(CONFIRM, json=choice)
    assert conflict.status == 409
    options = (await conflict.json())["candidates"]
    assert {row["id"] for row in options} == {row["id"] for row in records}
    pick = {"mode": "update", "id": records[0]["id"], "revision": 1}
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("UPDATE recipes SET revision = 2 WHERE id = $1::text::uuid", pick["id"])
    stale = await panel.post(CONFIRM, json=choice | pick)
    assert stale.status == 409 and (await stale.json())["current"]["revision"] == 2
    response = await panel.post(CONFIRM, json=choice | pick | {"revision": 2})
    new = await response.json()
    assert response.status == 200 and new["revision"] == 3 and new["id"] == pick["id"]
    assert new["source_url"] == records[0]["source_url"] and new["site_name"] == records[0]["site_name"]
    assert await (await panel.post(CONFIRM, json=choice)).json() == new
    still_saved = await (await panel.get(f"/recipes/{records[1]['id']}")).json()
    for ingredient in still_saved["ingredients"]:
        del ingredient["correspondence"]
    assert still_saved == records[1]


async def test_profile_removal_and_return_dont_replace_origin(recipe_panel, clock):
    current = settings()
    new_host = "https://recipes.example"
    new_url = new_host + "/prygotuvannya.php?id=42"
    replay = ReplayTransport({
        ROBOTS: NOT_FOUND, PAGE: page("2 яйця", canonical="https://smachno.in.ua/prygotuvannya.php?id=99"),
        ("GET", new_host + "/robots.txt"): NOT_FOUND, ("GET", new_url): page("2 яйця"),
    })
    api, panel, _ = await recipe_panel(replay, settings=lambda: current)
    data = await preview(panel, clock, replay)
    assert data["source_url"] == URL
    saved = await (await panel.post(CONFIRM, json=selection(data))).json()
    current = settings(None)
    api.app[RECIPE_SEARCH].settings_changed()
    current = settings(replace(SMACHNO, name="Нова назва", revision=1))
    api.app[RECIPE_SEARCH].settings_changed()
    assert (await panel.post(CONFIRM, json=selection(data))).status == 409
    again = await preview(panel, clock, replay, "https://smachno.in.ua/prygotuvannya.php?id=42#fragment", refresh_robots=True)
    assert await (await panel.post(CONFIRM, json=selection(again))).json() == saved
    assert saved["photo_url"] is None
    assert replay.requests == [ROBOTS, PAGE, ROBOTS, PAGE]

    current = settings(replace(SMACHNO, source=RecipeURLSource("recipes.example"), revision=2))
    api.app[RECIPE_SEARCH].settings_changed()
    assert (await panel.post(CONFIRM, json=selection(again))).status == 409
    different = selection(await preview(panel, clock, replay, new_url, refresh_robots=True))
    added = await panel.post(CONFIRM, json=different)
    assert added.status == 201
    assert (await added.json())["source_url"] == new_url
    persisted = await (await panel.get(f"/recipes/{saved['id']}")).json()
    assert persisted["revision"] == saved["revision"]
    assert persisted["source_url"] == saved["source_url"]
    assert persisted["ingredients"][0]["id"] == saved["ingredients"][0]["id"]


@pytest.mark.parametrize("on_robots", [False, True])
@pytest.mark.parametrize("disabled", [False, True])
async def test_policy_change_cancels_pending_import(recipe_panel, clock, on_robots, disabled):
    body = asyncio.get_running_loop().create_future()
    responses = {ROBOTS: NOT_FOUND, PAGE: page("2 яйця")}
    responses[ROBOTS if on_robots else PAGE] = ReplayResponse(200, HTML, (body,))
    replay = ReplayTransport(responses)
    current = settings()
    api, panel, _ = await recipe_panel(replay, settings=lambda: current)
    task = asyncio.create_task(panel.post(IMPORT, json={"url": URL}))
    await seen(replay, 1, timeout=5)
    if not on_robots:
        clock.advance(timedelta(seconds=1))
        await seen(replay, 2, timeout=5)
    current = settings(replace(SMACHNO, enabled=False), enabled=not disabled)
    api.app[RECIPE_SEARCH].settings_changed()
    async with asyncio.timeout(2):
        assert (await task).status == (403 if disabled else 409)
    assert body.cancelled()
    current = settings()
    api.app[RECIPE_SEARCH].settings_changed()
    assert await (await panel.get("/recipes")).json() == []
    assert replay.requests == ([ROBOTS] if on_robots else [ROBOTS, PAGE])


async def test_source_policy_change_cancels_save_waiting_for_page_lock(recipe_panel, clock):
    replay = ReplayTransport({ROBOTS: NOT_FOUND, PAGE: page("2 яйця")})
    current = settings()
    api, panel, _ = await recipe_panel(replay, settings=lambda: current)
    data = await preview(panel, clock, replay)

    async with asyncio.TaskGroup() as tasks, api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", URL)
        pending = tasks.create_task(panel.post(CONFIRM, json=selection(data)))
        async with asyncio.timeout(5):
            while not await conn.fetchval("""
                SELECT EXISTS (
                    SELECT 1 FROM pg_locks waiting
                    JOIN pg_locks held USING (locktype, database, classid, objid, objsubid)
                    WHERE held.locktype='advisory' AND held.pid=pg_backend_pid() AND held.granted AND NOT waiting.granted
                )
            """):
                await asyncio.sleep(0.01)
            current = settings(replace(SMACHNO, revision=SMACHNO.revision + 1))
            api.app[RECIPE_SEARCH].settings_changed()
            assert (await pending).status == 409

    assert await (await panel.get("/recipes")).json() == []
    assert replay.requests == [ROBOTS, PAGE]


@pytest.mark.parametrize(("response", "status"), [
    (HttpResponse(301, b"", {"Location": "https://unknown.example/"}), 502),
    (HttpResponse(503, b"", HTML), 502),
    (HttpResponse(429, b"", {}), 429),
    (HttpResponse(200, b'<title>Just a moment...</title>', HTML), 429),
    (ReplayResponse(200, HTML, (b"x" * PAGE_BYTES, b"x", b"never")), 502),
    (HttpResponse(200, b"<p>Only text</p>", HTML), 422),
])
async def test_import_failure_never_opens_other_pages(recipe_panel, clock, response, status):
    replay = ReplayTransport({ROBOTS: NOT_FOUND, PAGE: response})
    api, panel, browser = await recipe_panel(replay, settings=settings)
    for url in ("https://127.0.0.1/", "https://unknown.example/", HOST + "/robots.txt", HOST + "/prygotuvannya.php"):
        assert (await panel.post(IMPORT, json={"url": url})).status == 400
    assert (await panel.post(IMPORT, data={"url": URL})).status == 415
    assert (await panel.post(IMPORT, json={"url": URL}, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    assert (await api.post(IMPORT, json={"url": URL})).status == 404
    failure = await import_page(panel, clock, replay)
    assert failure.status == status, await failure.text()
    assert failure.headers["Cache-Control"] == "no-store"
    if status == 429:
        assert (await panel.post(IMPORT, json={"url": URL})).status == 429
    assert await (await panel.get("/recipes")).json() == []
    assert replay.requests == [ROBOTS, PAGE] and not browser.requests


async def test_expired_preview_cannot_write_to_library(recipe_panel, clock):
    replay = ReplayTransport({ROBOTS: NOT_FOUND, PAGE: page("2 яйця")})
    _, panel, _ = await recipe_panel(replay, settings=settings)
    data = await preview(panel, clock, replay)
    clock.advance(timedelta(minutes=15))
    assert (await panel.post(CONFIRM, json=selection(data))).status == 409
    assert await (await panel.get("/recipes")).json() == []
    assert replay.requests == [ROBOTS, PAGE]


async def test_stable_identifier_update_keeps_ingredient_identity(recipe_panel, clock):
    responses = {ROBOTS: NOT_FOUND, PAGE: page("1–2 яйця", stable=True)}
    replay = ReplayTransport(responses)
    _, panel, _ = await recipe_panel(replay, settings=settings)
    first = selection(await preview(panel, clock, replay))
    original = await (await panel.post(CONFIRM, json=first)).json()
    ingredient, = original["ingredients"]
    assert ingredient["quantity"] == {"minimum": "1", "maximum": "2"}
    html = responses[PAGE].body.replace(b"PT10M", b"PT11M")
    responses[PAGE] = HttpResponse(200, html, HTML)
    new = selection(await preview(panel, clock, replay))
    assert new["dish_key"] == first["dish_key"]
    conflict = await panel.post(CONFIRM, json=new | {"mode": "separate"})
    assert conflict.status == 409 and (await conflict.json())["separate"] is False
    data = await (await panel.post(CONFIRM, json=new | {
        "mode": "update", "id": original["id"], "revision": original["revision"],
    })).json()
    assert data["ingredients"] == [ingredient] and data["times"][0]["seconds"] == "660"


@pytest.mark.browser
async def test_panel_previews_import_and_deletes_with_confirmation(recipe_panel, clock, abkit_host, tmp_path):
    search = ("POST", HOST + "/view_search.php")
    profile = replace(SMACHNO, photo_hosts=("cdn.example",))
    replay = ReplayTransport({
        ROBOTS: NOT_FOUND,
        search: HttpResponse(200, b'<a href="/prygotuvannya.php?id=42">Test</a>', HTML),
        PAGE: page("500 г моркви", ("2 яйця", "200 г масла або олії")),
    })
    _, panel, _ = await recipe_panel(replay, settings=lambda: settings(profile))
    async with asyncio.timeout(20):
        host = await AbHost.start(abkit_host, tmp_path / "import-browser")
        try:
            block = (await host.call("open", url=str(panel.make_url("/"))))["block"]

            async def evaluate(js):
                return (await host.call("eval", block=block, function="() => " + js, world="page")).get("value")

            async def until(js):
                while not (value := await evaluate(js)):
                    await asyncio.sleep(0.025)
                return value

            await until("document.querySelector('#show-recipes') && document.readyState === 'complete'")
            await evaluate("document.querySelector('#show-recipes').click()")
            await until("!document.querySelector('#recipe-paste').hidden")
            await evaluate("""{
                document.querySelector('#recipe-query').value = 'Test';
                document.querySelector('#recipe-sources input').click();
                document.querySelector('#recipe-search').requestSubmit();
            }""")
            await seen(replay, 1)
            clock.advance(timedelta(seconds=1))
            await until("document.querySelector('#recipe-results li button')?.textContent")
            assert replay.requests == [ROBOTS, search]
            await evaluate("document.querySelector('#recipe-results li button').click()")
            clock.advance(timedelta(seconds=1))
            await until("!document.querySelector('#recipe-preview').hidden")
            cards = await evaluate("""Array.from(document.querySelectorAll('#recipe-preview .recipe-card'), card => ({
                title: card.querySelector('h4').textContent,
                site: card.querySelector('a').textContent,
                source: card.querySelector('a').href,
                photo: card.querySelector('a:nth-of-type(1)[rel~=noreferrer][href$="/photo"]')?.textContent,
                svg: !!card.querySelector('svg'),
                externalImage: !!card.querySelector('img, iframe, [src], [srcset]'),
            }))""")
            assert cards == [{
                "title": "Страва", "site": SMACHNO.name, "source": "https://smachno.in.ua/prygotuvannya.php?id=42",
                "photo": "Відкрити фото на зовнішньому сайті", "svg": True, "externalImage": False,
            }] * 2
            assert await evaluate("document.querySelector('#recipes-list').childElementCount") == 0
            await evaluate("document.querySelectorAll('#recipe-preview .recipe-card button')[1].click()")
            await until("document.querySelector('#recipes-list .recipe-card h4')?.textContent")
            await evaluate("document.querySelector('#recipes-list .recipe-card button').click()")
            assert await until("document.querySelector('#recipes-list .recipe-card ol li > span')?.textContent") == "2 яйця"
            editor = "#recipes-list .recipe-card ol > li:first-child details"
            draft_editor = "#recipes-list .recipe-card ol > li:nth-child(2) details"
            await evaluate(f"document.querySelector('{draft_editor} summary').click()")
            assert await evaluate(f"document.querySelector('{draft_editor} summary').textContent") == "Потрібно уточнити товар"
            await evaluate(f"""Array.from(document.querySelectorAll('{draft_editor} button'))
                .find(button => button.textContent === 'олія').click()""")
            await evaluate(f"document.querySelector('{editor} summary').click()")
            await evaluate(f"""document.querySelector("{editor} input").value = "яйце куряче" """)
            await evaluate(f"""Array.from(document.querySelectorAll('{editor} button'))
                .find(button => button.textContent === 'Виправити тут').click()""")
            assert await until(f"document.querySelector('{editor} summary').textContent === 'Виправлено тут: яйце куряче'")
            assert await evaluate(f"document.querySelector('{draft_editor}').open")
            assert await evaluate(f"document.querySelector('{draft_editor} input').value") == "олія"
            assert await evaluate(f"document.querySelector('{draft_editor} summary').textContent") == "Потрібно уточнити товар"
            await evaluate(f"""Array.from(document.querySelectorAll('{editor} button'))
                .find(button => button.textContent === 'Запам’ятати').click()""")
            assert await until(f"document.querySelector('{editor} summary').textContent === 'Запам’ятований запит: яйце куряче'")
            await evaluate(f"""Array.from(document.querySelectorAll('{editor} button'))
                .find(button => button.textContent === 'Скинути…').click()""")
            await evaluate(f"""Array.from(document.querySelectorAll('{editor} button'))
                .find(button => button.textContent === 'Так, скинути').click()""")
            assert await until(f"document.querySelector('{editor} summary').textContent === 'Автоматичний запит: яйце'")
            assert await evaluate("!performance.getEntriesByType('resource').some(entry => entry.name.endsWith('/alternatives'))")
            await evaluate(f"""Array.from(document.querySelectorAll('{editor} button'))
                .find(button => button.textContent === 'Варіанти з магазинів').click()""")
            assert await until(f"document.querySelector('{editor} [aria-live]').textContent === 'Немає вибраних магазинів для перевірки'")
            await evaluate("""Array.from(document.querySelectorAll('#recipes-list .recipe-card button'))
                .find(button => button.textContent === 'Видалити рецепт…').click()""")
            assert await until("""Array.from(document.querySelectorAll('#recipes-list .recipe-card button'))
                .some(button => button.textContent === 'Так, видалити')""")
            await evaluate("""Array.from(document.querySelectorAll('#recipes-list .recipe-card button'))
                .find(button => button.textContent === 'Так, видалити').click()""")
            await until("!document.querySelector('#recipes-list .recipe-card')")
            await evaluate(f"""{{
                document.querySelector('#recipe-url').value = {json.dumps(URL)};
                document.querySelector('#recipe-paste').requestSubmit();
            }}""")
            clock.advance(timedelta(seconds=1))
            await until("!document.querySelector('#recipe-preview').hidden")
            assert replay.requests == [ROBOTS, search, PAGE, PAGE]
            assert await evaluate("performance.getEntriesByType('resource').every(entry => new URL(entry.name).origin === location.origin)")
        finally:
            await host.close()
