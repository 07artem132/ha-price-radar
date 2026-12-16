from datetime import timedelta

import pytest

from price_radar.app.http import ReplayTransport
from price_radar.app.panel import RECIPE_CALCULATOR
from price_radar.app.recipe_library import RecipeLibraryError

import test_atb as atb
from test_providers import replay_json
from test_recipe_import import CONFIRM, IMPORT, PAGE, ROBOTS, URL, page, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_search import NOT_FOUND, finish, recipe_panel
from test_store_discovery import CENTER, body, drive

CALCULATE = "/recipes/calculate"


async def test_calculate_purchase_and_used_from_same_collection(recipe_panel, clock):
    _, _, routes, stock = atb.replay(clock)
    query = ("GET", atb.search_url("борошно"))
    routes.update({ROBOTS: NOT_FOUND, PAGE: page("300 г борошна"),
                   query: listing(card("97606", "Борошно 500 г", 50)),
                   ("GET", stock): replay_json(200, [{"id": 1262}])})
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    preview = await finish(clock, panel.post(IMPORT, json={"url": URL}))
    saved = await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))
    inputs = {"recipes": [{"id": saved["id"], "servings": 4}]}
    assert (await api.post(CALCULATE, json=inputs)).status == 404
    assert (await panel.post(CALCULATE, json=inputs, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    result = await drive(clock, panel.post(CALCULATE, json=inputs))
    assert result.status == 200, await result.text()
    assert result.headers["Cache-Control"] == "no-store"
    calculated = await result.json()
    combined = calculated["combined"]
    assert combined == calculated["by_chain"]["atb"]
    assert combined["checkout_cents"] == 5000 and combined["used_cents"] == 3000
    assert combined["checkout_complete"] and combined["used_complete"] and calculated["optimal"]
    dish, = combined["dishes"]
    assert (dish["checkout_per_serving_cents"], dish["used_per_serving_cents"]) == (1250, 750)
    group, = combined["groups"]
    assert group["leftover"] == "200" and group["purchases"][0]["quantity"] == "1"
    assert replay.requests.count(query) == 1
    calculator = panel.server.app[RECIPE_CALCULATOR]
    _, confirmed = await calculator.require_result(calculated["version"], chain="atb")
    bought, = confirmed.groups[0].purchases
    assert bought.key == ("atb", "1262", group["purchases"][0]["product_key"])
    assert bought.quantity == 1

    resized = inputs | {"recipes": [{"id": saved["id"], "servings": 2}], "version": calculated["version"]}
    response = await panel.post(CALCULATE, json=resized)
    assert response.status == 200, await response.text()
    assert (await response.json())["combined"]["used_cents"] == 1500
    assert replay.requests.count(query) == 1
    too_far = await panel.post(CALCULATE, json=inputs | {"criteria": {"max_distance_km": 0}})
    assert too_far.status == 200, await too_far.text()
    excluded = await too_far.json()
    assert excluded["by_chain"] == {} and "no_stores" in excluded["combined"]["reasons"]
    assert replay.requests.count(query) == 1

    clock.advance(timedelta(hours=24))
    assert (await panel.post(CALCULATE, json=resized)).status == 409
    with pytest.raises(RecipeLibraryError, match="Дані калькуляції змінилися"):
        await calculator.require_result(calculated["version"])
    assert replay.requests.count(query) == 1

    empty = await panel.post(CALCULATE, json=inputs | {"criteria": {"chains": []}})
    assert empty.status == 200, await empty.text()
    missing = await empty.json()
    assert not missing["optimal"] and missing["combined"]["checkout_cents"] is None
    assert "no_stores" in missing["combined"]["reasons"]
    assert replay.requests.count(query) == 1
