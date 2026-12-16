import asyncio
from datetime import timedelta

import pytest

from price_radar.app.http import ReplayResponse, ReplayTransport
from price_radar.app.needs import NeedQuery
from price_radar.app.recipe_correspondence import IngredientQuery
from price_radar.app.recipe_ingredients import parse_ingredient
from price_radar.app.recipe_measures import canonical_product

import test_atb as atb
from test_providers import replay_json
from test_recipe_import import CONFIRM, IMPORT, PAGE, ROBOTS, SMACHNO, URL, page, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_search import NOT_FOUND, finish, recipe_panel
from test_store_discovery import CENTER, body, drive


def ingredient_query(raw):
    row = parse_ingredient(raw)
    return IngredientQuery.from_product(row.product, row.clarification, row.note)


def test_correspondence_uses_product_and_explicit_constraints_only():
    first = ingredient_query("200 г сиру кисломолочного 5% (перетерти)")
    second = ingredient_query("300 г сиру кисломолочного (5 %)")
    assert first.key == second.key
    assert first.key != ingredient_query("200 г сиру кисломолочного 9%").key
    assert first.key != ingredient_query("200 г сирка кисломолочного 5%").key
    assert first.key != ingredient_query("200 г сиру кисломолочного 5% 400 г").key
    query = NeedQuery(first.automatic)
    assert query.matches("Сир кисломолочний 5%, 400 г")
    assert not query.matches("Сирок кисломолочний 5%, 400 г")
    assert not query.matches("Сир кисломолочний 9%, 400 г")
    query = NeedQuery(first.manual("сир кисломолочний 400 г"))
    assert query.matches("Сир кисломолочний 5%, 400 г")
    assert not query.matches("Сир кисломолочний 5%, 200 г")
    with pytest.raises(ValueError):
        first.manual("сир кисломолочний 9%")
    lactose_free = ingredient_query("250 мл молока (без лактози)")
    assert lactose_free.key == ingredient_query("300 мл молока без лактози").key
    assert lactose_free.key != ingredient_query("250 мл молока").key
    query = NeedQuery(lactose_free.manual("молоко 900 мл"))
    assert query.matches("Молоко без лактози 900 мл")
    assert not query.matches("Молоко без цукру з додаванням лактози 900 мл")
    combined = ingredient_query("250 мл молока (без лактози та без цукру, кімнатної температури)")
    assert combined.key == ingredient_query("300 мл молока без цукру без лактози").key
    assert combined.key != lactose_free.key
    assert not NeedQuery(combined.automatic).matches("Молоко без лактози 900 мл")


def test_ambiguous_ingredient_has_no_automatic_correspondence():
    limited_choice = ingredient_query("200 г масла або олії (без лактози)")
    assert limited_choice.choices == ("масло без лактози", "олія без лактози")
    assert limited_choice.key is None and limited_choice.manual("олія") == "олія без лактози"
    source = ingredient_query("200 г масла або олії")
    assert source.automatic is source.key is None
    assert source.choices == ("масло", "олія")
    assert source.manual("олія") == "олія"
    with pytest.raises(ValueError):
        source.manual("олія або масло")
    assert canonical_product("сиру кисломолочного") == "сир кисломолочний"


@pytest.mark.asyncio
async def test_local_edit_memory_reset_and_restart(recipe_panel, clock):
    second_url, third_url, ambiguous_url = (URL.replace("42", number) for number in ("43", "44", "45"))
    replay = ReplayTransport({ROBOTS: NOT_FOUND, PAGE: page("200 г сиру кисломолочного 5%"),
                              ("GET", second_url): page("300 г сиру кисломолочного (5%)"),
                              ("GET", third_url): page("150 г сиру кисломолочного 9%"),
                              ("GET", ambiguous_url): page("200 г масла або олії")})
    api, panel, _ = await recipe_panel(replay, settings=settings)

    async def saved(url=URL):
        preview = await finish(clock, panel.post(IMPORT, json={"url": url}))
        assert preview.status == 200, await preview.text()
        reply = await panel.post(CONFIRM, json=selection(await preview.json()))
        assert reply.status == 201, await reply.text()
        value = await reply.json()
        return await (await panel.get(f"/recipes/{value['id']}")).json()

    async def get(value):
        response = await panel.get(f"/recipes/{value['id']}")
        assert response.status == 200, await response.text()
        return await response.json()

    async def edit(value, action, query=None, *, status=200):
        ingredient = value["ingredients"][0]
        data = {"revision": value["revision"], "memory_revision": ingredient["correspondence"]["memory_revision"],
                "action": action}
        if query is not None:
            data["query"] = query
        response = await panel.post(f"/recipes/{value['id']}/ingredients/{ingredient['id']}/correspondence", json=data)
        assert response.status == status, await response.text()
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json()

    first, second, other, ambiguous = await saved(), await saved(second_url), await saved(third_url), await saved(ambiguous_url)
    assert ambiguous["ingredients"][0]["correspondence"]["query"] is None
    await edit(ambiguous, "remember", "олія", status=400)
    ambiguous = await edit(ambiguous, "correct", "олія")
    assert ambiguous["ingredients"][0]["correspondence"]["source"] == "row"
    assert (await edit(ambiguous, "reset"))["ingredients"][0]["correspondence"]["query"] is None
    first = await edit(first, "remember", "сир кисломолочний 5%")
    assert first["ingredients"][0]["correspondence"]["source"] == "memory"
    conflict = await edit(second, "reset", status=409)
    second = conflict["current"]
    assert second["ingredients"][0]["correspondence"]["source"] == "memory"
    first = await edit(first, "correct", "сир кисломолочний 400 г")
    original_id = first["ingredients"][0]["id"]
    assert first["ingredients"][0]["correspondence"]["source"] == "row"
    repeat = await finish(clock, panel.post(IMPORT, json={"url": URL}))
    saved_again = await panel.post(CONFIRM, json=selection(await repeat.json()))
    assert saved_again.status == 200
    assert (await saved_again.json())["revision"] == first["revision"]
    await api.close()
    api, panel, browser = await recipe_panel(replay, settings=settings)
    first, second = await get(first), await get(second)
    assert first["ingredients"][0]["id"] == original_id
    assert "400 г" in first["ingredients"][0]["correspondence"]["query"]
    assert second["ingredients"][0]["correspondence"]["query"] == "сир кисломолочний 5%"
    other = (await get(other))["ingredients"][0]["correspondence"]
    assert other["query"] == "сир кисломолочний 9%" and other["source"] == "automatic"
    first = await edit(first, "reset")
    assert first["ingredients"][0]["correspondence"]["source"] == "automatic"
    assert (await get(second))["ingredients"][0]["correspondence"]["source"] == "automatic"
    assert await (await api.get("/api/watchlist")).json() == []
    assert replay.requests == [ROBOTS, PAGE, ("GET", second_url), ("GET", third_url), ("GET", ambiguous_url), PAGE]
    assert not browser.requests


async def test_recipe_alternatives_share_checkout_snapshot_and_exclusions(recipe_panel, clock):
    _, _, routes, stock_url = atb.replay(clock)
    rejected = card("97606", "Сир кисломолочний 5% 200 г", 40)
    pack = card("135089", "Сир кисломолочний 5% 400 г", 60)
    dessert = card("135090", "Сирок кисломолочний 5% 400 г", 10)
    fatty = card("135091", "Сир кисломолочний 9% 400 г", 11)
    search = ("GET", atb.search_url("сир кисломолочний"))
    routes.update({ROBOTS: NOT_FOUND, PAGE: page("200 г сиру кисломолочного 5%"),
                   search: listing(rejected, pack, dessert, fatty)})
    for sku, offer in (("97606", rejected), ("135089", pack), ("135090", dessert), ("135091", fatty)):
        routes["GET", atb.search_url(sku)] = listing(offer)
        routes["GET", stock_url.replace("97606", sku)] = replay_json(200, [{"id": 1262}])
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=None)
    preferences = "/recipes/settings"
    policy = await body(panel, "POST", preferences, json={
        "schema_version": 1, "revision": 0,
        "values": {"recipe_sites": [{"host": SMACHNO.source.host}], "recipe_chains": ["atb"]},
    })
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))

    async def wait_scan(after=None):
        while True:
            state = await body(api, "GET", "/api/scan")
            if not state["running"] and state["last_scan"] and state["last_scan"] != after:
                return state["last_scan"]
            await asyncio.sleep(0.005)

    since = await finish(clock, wait_scan())
    query = "сир кисломолочний 5%"
    need = await body(api, "POST", "/api/watchlist", json={"kind": "need", "query": query})
    clock.advance(timedelta(seconds=1))
    assert await body(api, "POST", "/api/scan") == {"started": True}
    await finish(clock, wait_scan(since))
    rejected_key = "atb:97606"
    rejection = await api.post(f"/api/watchlist/{need['id']}/reject", json={"product_key": rejected_key})
    assert rejection.status == 204, await rejection.text()

    imported = await finish(clock, panel.post(IMPORT, json={"url": URL}))
    saved = await panel.post(CONFIRM, json=selection(await imported.json()))
    assert saved.status == 201, await saved.text()
    result = await saved.json()
    ingredient, = result["ingredients"]
    path = f"/recipes/{result['id']}/ingredients/{ingredient['id']}/alternatives"
    payload = {"revision": result["revision"], "memory_revision": None}
    watch_before = await body(api, "GET", "/api/watchlist")
    pack_key = "atb:135089"
    history_params = {"product_key": pack_key}
    history_before = await body(api, "GET", "/api/history", params=history_params)
    alternatives = await drive(clock, panel.post(path, json=payload))
    assert alternatives.status == 200, await alternatives.text()
    data = await alternatives.json()
    assert data["status"] == "complete"
    offer, = data["offers"]
    assert (offer["product_key"], offer["price"]) == (pack_key, 60)
    comparison = {"query": query, "chains": data["chains"], "product_key": pack_key}
    explained = await drive(clock, panel.post("/recipes/compare", json=comparison))
    assert explained.status == 200, await explained.text()
    assert [row["product_key"] for row in (await explained.json())["offers"]] == [pack_key]
    for key in (rejected_key, "atb:135090", "atb:135091"):
        refused = await drive(clock, panel.post("/recipes/compare", json=comparison | {"product_key": key}))
        assert refused.status == 404
    assert await body(api, "GET", "/api/watchlist") == watch_before
    assert await body(api, "GET", "/api/history", params=history_params) == history_before

    # A policy disable cancels in-flight collection, even if re-enabled before the caller resumes.
    pending_body = asyncio.get_running_loop().create_future()
    routes[search] = ReplayResponse(200, {}, (pending_body,))
    seen = replay.requests.count(search)
    async with asyncio.timeout(3):
        pending = asyncio.create_task(panel.post(path, json=payload))
        try:
            while replay.requests.count(search) == seen:
                clock.advance(timedelta(milliseconds=25))
                await asyncio.sleep(0.001)
            disabled = await body(panel, "POST", preferences, json={
                "schema_version": 1, "revision": policy["revision"], "values": {"recipes_enabled": False},
            })
            await body(panel, "POST", preferences, json={
                "schema_version": 1, "revision": disabled["revision"], "values": {"recipes_enabled": None},
            })
            assert (await pending).status == 403
            assert pending_body.cancelled()
        finally:
            if not pending.done():
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
            pending_body.cancel()
