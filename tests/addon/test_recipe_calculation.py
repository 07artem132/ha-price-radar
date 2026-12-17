from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from price_radar.app.clock import KYIV
from price_radar.app.http import ReplayTransport
from price_radar.app.panel import RECIPE_CALCULATOR
from price_radar.app.providers.base import Offer
from price_radar.app.recipe_library import RecipeLibraryError
from price_radar.app.server import DATABASE

import test_atb as atb
from test_local_cart import cart, mutation
from test_providers import replay_json
from test_recipe_import import CONFIRM, IMPORT, PAGE, ROBOTS, URL, page, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_pantry import PANTRY, configure, lot, lot_change
from test_recipe_search import NOT_FOUND, finish, recipe_panel
from test_store_discovery import CENTER, body, drive

CALCULATE = "/recipes/calculate"
EXTRA_SERVINGS = "/recipes/extra-servings"


async def test_extra_servings_use_only_current_fixed_selection(recipe_panel, clock):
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
    inputs = {"recipes": [{"id": saved["id"], "servings": 4}], "include_cart": True}
    added = await cart(panel, mutation(0, "add", kind="need", query="борошно", quantity="75", unit="g"))

    async def calculate(**overrides):
        return await drive(clock, body(panel, "POST", CALCULATE, json=inputs | overrides))

    def request(calculated, **fields):
        return {"version": calculated["version"], "dish_id": saved["id"]} | fields

    await body(panel, "POST", EXTRA_SERVINGS, status=403, json=request(await calculate()))
    await configure(panel, recipe_extra_servings_enabled=True)
    calculated = await calculate()
    args = request(calculated, chain="atb")
    network_before = tuple(replay.requests)
    assert (await api.post(EXTRA_SERVINGS, json=args)).status == 404
    assert (await panel.post(EXTRA_SERVINGS, json=args, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    response = await panel.post(EXTRA_SERVINGS, json=args)
    assert response.status == 200, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    projected = await response.json()
    assert projected["servings"] == 1
    assert projected["limits"] == [{"product": "борошно", "unit": "g", "shortage": "25"}]
    calculator = panel.server.app[RECIPE_CALCULATOR]
    cached, _ = await calculator.require_result(calculated["version"], chain="atb")
    assert cached.payload == calculated
    assert calculated["combined"]["checkout_cents"] == 5000
    assert calculated["combined"]["dishes"][0]["servings"] == 4
    assert await cart(panel) == added
    assert tuple(replay.requests) == network_before

    await cart(panel, mutation(1, "update", line_id=added["lines"][0]["id"], quantity="25"))
    await body(panel, "POST", EXTRA_SERVINGS, status=409, json=args)
    no_stores = await calculate(criteria={"chains": []})
    assert (await body(panel, "POST", EXTRA_SERVINGS, json=request(no_stores)))["servings"] is None
    await configure(panel, recipe_pantry_enabled=True)
    ingredient_id = (await body(panel, "GET", f"/recipes/{saved['id']}"))["ingredients"][0]["id"]
    manual = await calculate(include_cart=False, recipes=[inputs["recipes"][0] | {"have": [ingredient_id]}])
    assert manual["combined"]["checkout_complete"] and not manual["combined"]["used_complete"]
    assert (await body(panel, "POST", EXTRA_SERVINGS, json=request(manual)))["servings"] == 0
    clock.advance(timedelta(hours=24))
    await body(panel, "POST", EXTRA_SERVINGS, status=409, json=request(manual))
    await configure(panel, recipe_extra_servings_enabled=False)
    await body(panel, "POST", EXTRA_SERVINGS, status=403, json=args)


async def test_extra_servings_respect_lot_reserve_and_local_midnight(recipe_panel, clock):
    midnight = datetime.combine(clock.today() + timedelta(days=1), time(), KYIV)
    clock.advance(midnight - clock.now() - timedelta(seconds=3))
    _, _, routes, stock = atb.replay(clock)
    routes.update({ROBOTS: NOT_FOUND, PAGE: page("300 г борошна"),
                   ("GET", atb.search_url("борошно")): listing(card("97606", "Борошно 500 г", 50)),
                   ("GET", stock): replay_json(200, [{"id": 1262}])})
    api, panel, _ = await recipe_panel(ReplayTransport(routes), settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    preview = await finish(clock, panel.post(IMPORT, json={"url": URL}))
    saved = await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_extra_servings_enabled=True)
    initial = await body(panel, "GET", PANTRY)
    await body(panel, "POST", f"{PANTRY}/confirm", json=lot_change(
        initial, lot(product="борошно", query="борошно", unit="g", acquired="600",
                     label_date=clock.today().isoformat(), date_kind="use_by")))
    before = await body(panel, "GET", PANTRY)

    calculated = await drive(clock, body(panel, "POST", CALCULATE,
                                         json={"recipes": [{"id": saved["id"], "servings": 4}]}))
    group, = calculated["combined"]["groups"]
    assert group["pantry_lots"][0]["leftover"] == "300"
    version = {"version": calculated["version"], "dish_id": saved["id"]}
    projected = await body(panel, "POST", EXTRA_SERVINGS, json=version)
    assert projected["servings"] == 0
    assert projected["limits"] == [{"product": "борошно", "unit": "g", "shortage": "75"}]
    valid_until = datetime.fromisoformat(calculated["valid_until"])
    assert valid_until.time() == time()
    assert projected["valid_for_ms"] == int((valid_until - clock.now()).total_seconds() * 1000)
    assert await body(panel, "GET", PANTRY) == before
    clock.advance(valid_until - clock.now())
    await body(panel, "POST", EXTRA_SERVINGS, status=409, json=version)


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


async def test_two_dishes_and_real_cart_share_a_head_without_writing(recipe_panel, clock):
    _, _, routes, stock = atb.replay(clock)
    query = ("GET", atb.search_url("часник"))
    other_url = URL.replace("id=42", "id=43")
    routes.update({ROBOTS: NOT_FOUND, PAGE: page("2 зубчики часнику"),
                   ("GET", other_url): page("2 зубчики часнику", canonical=other_url),
                   query: listing(card("97606", "Часник 1 голівка", 20)),
                   ("GET", stock): replay_json(200, [{"id": 1262}])})
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    preview = await finish(clock, panel.post(IMPORT, json={"url": URL}))
    a = await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))
    preview = await finish(clock, panel.post(IMPORT, json={"url": other_url}))
    b = await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))
    inputs = {"recipes": [{"id": a["id"], "servings": 4}, {"id": b["id"], "servings": 4}]}
    without = await drive(clock, body(panel, "POST", CALCULATE, json=inputs))
    assert without["combined"]["groups"][0]["leftover"] == "6"

    added = await cart(panel, mutation(0, "add", kind="need", query="часник", quantity="1", unit="clove"))
    args = inputs | {"include_cart": True}
    calculated = await drive(clock, body(panel, "POST", CALCULATE, json=args))
    result = calculated["combined"]
    assert calculated["cart_revision"] == 1
    assert result == calculated["by_chain"]["atb"]
    group, = result["groups"]
    purchase, = group["purchases"]
    assert (group["needed"], group["leftover"], purchase["quantity"]) == ("5", "5", "1")
    assert (result["checkout_cents"], result["used_cents"]) == (2000, 1000)
    assert [dish["checkout_cents"] for dish in result["dishes"]] == [800, 800]
    assert result["basket"]["checkout_cents"] == 400
    assert (await cart(panel)) == added
    cached = await body(panel, "POST", CALCULATE, json=args | {"version": calculated["version"]})
    assert cached["combined"] == result
    assert replay.requests.count(query) == 2
    await cart(panel, mutation(1, "update", line_id=added["lines"][0]["id"], quantity="2"))
    await body(panel, "POST", CALCULATE, status=409, json=args | {"version": calculated["version"]})
    calculator = panel.server.app[RECIPE_CALCULATOR]
    with pytest.raises(RecipeLibraryError, match="Дані калькуляції змінилися"):
        await calculator.require_result(calculated["version"])


async def test_real_cart_pin_is_reused_and_only_deficit_is_bought(recipe_panel, clock):
    _, _, routes, stock = atb.replay(clock)
    query = ("GET", atb.search_url("яйце"))
    routes.update({ROBOTS: NOT_FOUND, PAGE: page("2 яйця"),
                   query: listing(card("97606", "Яйце 1 шт", 7)),
                   ("GET", stock): replay_json(200, [{"id": 1262}])})
    api, panel, _ = await recipe_panel(ReplayTransport(routes), settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    now = clock.now()
    offer = Offer("atb", "1262", "store", "97606", "Яйце 1 шт", Decimal(7),
                  "https://www.atbmarket.com/product/97606", "in_stock", now, sale_kind="piece", pack_count=1)
    await api.app[DATABASE].record_observation(offer, now)
    added = await cart(panel, mutation(0, "add", kind="sku", chain=offer.chain, store_id=offer.store_id,
                                       product_key=offer.product_key, quantity="1", unit="piece"))
    preview = await finish(clock, panel.post(IMPORT, json={"url": URL}))
    saved = await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))
    args = {"recipes": [{"id": saved["id"], "servings": 4}], "include_cart": True}
    result = (await drive(clock, body(panel, "POST", CALCULATE, json=args)))["combined"]
    assert (result["checkout_cents"], result["used_cents"]) == (1400, 1400)
    assert result["checkout_complete"] and result["can_confirm"]
    dish, = result["dishes"]
    ingredient, = dish["ingredients"]
    assert (ingredient["cart_covered"], ingredient["needed"]) == ("1", "1")
    assert dish["checkout_cents"] == 1400 and result["basket"]["checkout_cents"] == 0
    extra, fixed = result["groups"]
    assert "fixed" not in extra and fixed["fixed"]["store_id"] == offer.store_id
    assert [group["purchases"][0]["quantity"] for group in (extra, fixed)] == ["1", "1"]
    assert fixed["purchases"][0]["sale_unit"] == "piece"
    assert await cart(panel) == added
