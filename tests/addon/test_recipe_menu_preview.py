import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction

import pytest

from price_radar.app.clock import KYIV
from price_radar.app.http import ReplayTransport
from price_radar.app.panel import RECIPE_CALCULATOR
from price_radar.app.planning import PlanStore
from price_radar.app.recipe_costing import DishPortions, PantryLot, PantryStock
from price_radar.app.recipe_menu_preview import Menu, compare, screen
from price_radar.app.recipe_optimizer import RecipeBudget
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE

import test_atb as atb
from test_local_cart import cart, mutation
from test_providers import replay_json
from test_recipe_costing import A, POLICY, dish, ingredient, offer, row, snapshot
from test_recipe_import import CONFIRM, IMPORT, PAGE, ROBOTS, URL, page, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_pantry import CONFIRM as PANTRY_CONFIRM
from test_recipe_pantry import PANTRY, configure, lot, lot_change
from test_recipe_search import NOT_FOUND, finish, recipe_panel
from test_store_discovery import CENTER, body, drive

PREVIEW = "/recipes/menu-preview"


async def pantry_stock(panel, clock, *, opened="opened", days=0, quantity="200"):
    pantry = await body(panel, "GET", PANTRY)
    item = lot(product="борошно", query="борошно", unit="g", acquired=quantity, opened=opened,
               label_date=(clock.today() + timedelta(days=days)).isoformat() if days is not None else None,
               date_kind="best_before" if days is not None else None)
    await body(panel, "POST", PANTRY_CONFIRM, json=lot_change(pantry, item))
    return await body(panel, "GET", PANTRY)


def add_recipes(routes, quantities):
    urls = [URL.replace("id=42", f"id={index}") for index in range(42, 42 + len(quantities))]
    routes[ROBOTS] = NOT_FOUND
    routes.update({("GET", url): page(f"{quantity} г борошна", canonical=url)
                   for url, quantity in zip(urls, quantities, strict=True)})
    return urls


async def save_recipes(panel, clock, urls):
    rows = []
    for url in urls:
        response = await finish(clock, panel.post(IMPORT, json={"url": url}))
        rows.append(await body(panel, "POST", CONFIRM, status=201, json=selection(await response.json())))
    return rows


async def test_preview_reserves_menu_cart_once_and_reuses_same_lot_for_each_candidate(recipe_panel, clock):
    _, _, routes, stock_url = atb.replay(clock)
    query = ("GET", atb.search_url("борошно"))
    routes.update({query: listing(card("97606", "Борошно 500 г", 50)),
                   ("GET", stock_url): replay_json(200, [{"id": 1262}])})
    urls = add_recipes(routes, (75, 75, 75))
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                              "store_overrides": {"atb": "1262"}}))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_menu_preview_enabled=True)
    current = await pantry_stock(panel, clock)
    recipes = await save_recipes(panel, clock, urls)
    cart_before = await cart(panel, mutation(0, "add", kind="need", query="борошно", quantity="150", unit="g"))
    data = {"include_cart": True}
    assert (await api.post(PREVIEW, json=data)).status == 404
    assert (await panel.post(PREVIEW, json=data, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    recorded = len(replay.requests)
    response = await drive(clock, panel.post(PREVIEW, json=data))
    assert response.status == 200, await response.text()
    assert response.headers["Cache-Control"] == "no-store"
    preview = await response.json()
    assert preview["cart_revision"] == 1
    assert preview["screened"] == preview["eligible"] == 3
    assert [row["id"] for row in preview["candidates"]] == sorted(recipe["id"] for recipe in recipes)
    for row in preview["candidates"]:
        recipe = next(recipe for recipe in recipes if recipe["id"] == row["id"])
        assert (row["title"], row["site_name"], row["source_url"]) == (
            recipe["title"], recipe["site_name"], recipe["source_url"])
        assert (row["before"]["checkout_cents"], row["after"]["checkout_cents"], row["delta_cents"]) == (0, 5000, 5000)
        used, = row["lots"]
        assert (used["id"], used["used"], used["leftover"], used["date_kind"]) == (
            current["entries"][0]["id"], "50", "0", "best_before")
        assert row["needs"] == [{"product": "борошно", "unit": "g", "quantity": "25"}]
    assert replay.requests[recorded:].count(query) == 1
    assert not set(replay.requests[recorded:]) & ({ROBOTS, PAGE} | {("GET", url) for url in urls})
    assert await body(panel, "GET", PANTRY) == current
    assert await cart(panel) == cart_before
    await configure(panel, recipe_suggestion_count=1)
    limited = await drive(clock, body(panel, "POST", PREVIEW, json=data))
    assert (limited["screened"], limited["eligible"]) == (1, 3)
    assert [row["id"] for row in limited["candidates"]] == [min(recipe["id"] for recipe in recipes)]


@pytest.mark.parametrize(("opened", "days"), [("opened", -1), ("opened", None), ("closed", 0)])
async def test_preview_does_not_recommend_ineligible_lots(recipe_panel, clock, opened, days):
    routes = {}
    urls = add_recipes(routes, (75,))
    replay = ReplayTransport(routes)
    _, panel, _ = await recipe_panel(replay, settings=settings)
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_menu_preview_enabled=True)
    current = await pantry_stock(panel, clock, opened=opened, days=days)
    await save_recipes(panel, clock, urls)
    await cart(panel, mutation(0, "add", kind="need", query="борошно", quantity="150", unit="g"))
    observed = tuple(replay.requests)
    result = await body(panel, "POST", PREVIEW, json={"include_cart": True})
    assert result["reason"] == "no_eligible_lots" and result["candidates"] == []
    assert tuple(replay.requests) == observed
    assert await body(panel, "GET", PANTRY) == current
    for flag in ("recipe_pantry_enabled", "recipe_pantry_lots_enabled", "recipe_menu_preview_enabled"):
        await configure(panel, **{flag: False})
        await body(panel, "POST", PREVIEW, status=403, json={"include_cart": True})
        await configure(panel, **{flag: True})


@pytest.mark.parametrize("invalidation", ["local day", "cart revision", "policy"])
async def test_preview_rejects_changes_during_the_shared_price_collection(recipe_panel, clock, invalidation):
    _, _, routes, stock_url = atb.replay(clock)
    price = asyncio.get_running_loop().create_future()
    query = ("GET", atb.search_url("борошно"))
    routes[query] = price
    routes["GET", stock_url] = replay_json(200, [{"id": 1262}])
    urls = add_recipes(routes, (75,))
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                              "store_overrides": {"atb": "1262"}}))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_menu_preview_enabled=True)
    await pantry_stock(panel, clock)
    await save_recipes(panel, clock, urls)
    started = await cart(panel, mutation(0, "add", kind="need", query="борошно", quantity="150", unit="g"))
    preview = asyncio.ensure_future(panel.post(PREVIEW, json={"include_cart": True}))
    try:
        async with asyncio.timeout(4):
            while query not in replay.requests:
                await asyncio.sleep(0.001)
                clock.advance(timedelta(milliseconds=100))
        if invalidation == "local day":
            midnight = datetime.combine(clock.today() + timedelta(days=1), time(), KYIV)
            clock.advance(midnight - clock.now())
        elif invalidation == "cart revision":
            await cart(panel, mutation(started["cart_revision"], "update", line_id=started["lines"][0]["id"],
                                       quantity="151"))
        else:
            await configure(panel, recipe_menu_preview_enabled=False)
        if invalidation != "policy":
            price.set_result(listing(card("97606", "Борошно 500 г", 50)))
        response = await asyncio.wait_for(drive(clock, preview), timeout=4)
        assert response.status == 409, await response.text()
        assert (await response.json())["error"] == "preview_expired"
        if invalidation == "policy":
            await body(panel, "POST", PREVIEW, status=403, json={"include_cart": True})
            assert price.cancelled()
    finally:
        if not price.done():
            price.cancel()
        preview.cancel()
        await asyncio.gather(preview, return_exceptions=True)


async def test_preview_checks_current_fixed_cart_and_never_uses_an_old_total(recipe_panel, clock):
    _, _, routes, stock_url = atb.replay(clock)
    candidate_url, = add_recipes(routes, (75,))
    query = ("GET", atb.search_url("борошно"))
    routes[query] = listing(card("97606", "Борошно 500 г", 50))
    routes["GET", stock_url] = replay_json(200, [{"id": 1262}])
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                              "store_overrides": {"atb": "1262"}}))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_menu_preview_enabled=True)
    await pantry_stock(panel, clock)
    await save_recipes(panel, clock, (candidate_url,))
    now = clock.now()
    offer = Offer("atb", "1262", "store", "97606", "Борошно 500 г", Decimal(50),
                  "https://www.atbmarket.com/product/97606", "in_stock", now, sale_kind="packaged",
                  pack_count=1, size_value=500, size_unit="g")
    await api.app[DATABASE].record_observation(offer, now)
    tracked = await cart(panel, mutation(0, "add", kind="sku", chain="atb", store_id="1262",
                                        product_key=offer.product_key, quantity="1", unit="pack"))
    data = {"include_cart": True}
    error = await body(panel, "POST", PREVIEW, status=409, json=data)
    assert error["error"] == "calculation_required"
    base = await drive(clock, body(panel, "POST", "/recipes/calculate", json=data))
    data["version"] = base["version"]
    # Раніше закріплена пачка покриває кандидата лише якщо свіжа видача підтверджує відповідник.
    result = await drive(clock, body(panel, "POST", PREVIEW, json=data))
    assert result["cart_revision"] == tracked["cart_revision"]
    assert result["candidates"] == [] and result["reason"] == "no_eligible_lots"
    assert replay.requests.count(query) == 1
    await cart(panel, mutation(tracked["cart_revision"], "update", line_id=tracked["lines"][0]["id"],
                               quantity="2"))
    expired = await body(panel, "POST", PREVIEW, status=409, json=data)
    assert expired["error"] == "preview_expired"


async def test_preview_budget_does_not_publish_partial_rank(recipe_panel, clock):
    routes = {}
    urls = add_recipes(routes, (75,))
    _, panel, _ = await recipe_panel(ReplayTransport(routes), settings=settings)
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_menu_preview_enabled=True)
    await pantry_stock(panel, clock)
    await save_recipes(panel, clock, urls)
    calculator = panel.server.app[RECIPE_CALCULATOR]
    calculator._budget = RecipeBudget(max_bytes=1)
    result = await body(panel, "POST", PREVIEW, json={"include_cart": True})
    assert result["status"] == "limited" and result["reason"] == "memory"
    assert result["candidates"] == []


def test_preview_same_optimizer_keeps_signed_fee_delta_and_unknown_home_cost(clock):
    day = clock.today()
    policy = replace(POLICY, pantry_enabled=True, criterion="unit_with_pantry")
    pantry = (PantryStock("сіль", "сіль", Fraction(15), "g", None,
                          PantryLot("open", "opened", day, "use_by")),)
    a = dish("a", ingredient("f1", "борошно", "100"))
    b = dish("b", ingredient("s1", "сіль", "10"), ingredient("c1", "цукор", "100")) | {
        "title": "Страва B", "site_name": "Джерело", "source_url": "https://example.org/recipe"}
    menu = Menu((a,), (DishPortions("a", 4),), (), (), pantry, day, policy, 1)
    candidates, eligible, requires_prices, limit = screen(
        menu, [(b, DishPortions("b", 4))], None, deadline=float("inf"), cancelled=lambda: False)
    assert (eligible, requires_prices, limit) == (1, True, None)
    now = clock.now()
    shop = PlanStore(A, 0, "https://example.org", Decimal(10), Decimal(45))
    flour = row(now, "борошно", A, (offer(now, A, "flour", "Борошно 100 г", 40, 100),))
    sugar = row(now, "цукор", A, (offer(now, A, "sugar", "Цукор 100 г", 6, 100),))
    salt = row(now, "сіль", A, reasons=("no_price",))
    rows, _ = compare(menu, candidates, snapshot(now, (shop,), (flour, sugar, salt)),
                      store_penalty_cents=6000, budget=RecipeBudget(), cancelled=lambda: False)
    preview, = rows
    assert preview["delta_cents"] == -400
    assert (preview["before"]["checkout_cents"], preview["after"]["checkout_cents"]) == (5000, 4600)
    assert (preview["before"]["fee_cents"], preview["after"]["fee_cents"]) == (1000, 0)
    assert [line["title"] for line in preview["after"]["purchases"]] == ["Борошно 100 г", "Цукор 100 г"]

    rows, _ = compare(menu, candidates, snapshot(now, (shop,), (flour, salt, replace(sugar, candidates=()))),
                      store_penalty_cents=6000, budget=RecipeBudget(), cancelled=lambda: False)
    preview, = rows
    assert preview["before"] is None and preview["after"] is None and preview["delta_cents"] is None
    assert "shortage" in preview["reasons"]


def test_preview_ranks_by_used_date_then_signed_delta_then_id(clock):
    day, now = clock.today(), clock.now()
    pantry = (
        PantryStock("сіль", "сіль", Fraction(20), "g", None, PantryLot("salt", "opened", day, "use_by")),
        PantryStock("цукор", "цукор", Fraction(20), "g", None,
                    PantryLot("sugar", "opened", day + timedelta(days=1), "use_by")),
    )
    policy = replace(POLICY, pantry_enabled=True, suggestion_count=4)
    menu = Menu((), (), (), (), pantry, day, policy, 1)
    recipes = []
    for key, product, buy in (("d", "цукор", False), ("c", "сіль", False),
                              ("a", "сіль", True), ("b", "сіль", False)):
        ingredients = [ingredient(f"{key}1", product, "5")]
        if buy:
            ingredients.append(ingredient(f"{key}2", "борошно", "100"))
        recipe = dish(key, *ingredients) | {
            "title": key, "site_name": "Джерело", "source_url": "https://example.org/recipe"
        }
        recipes.append((recipe, DishPortions(key, 4)))
    candidates, _, _, _ = screen(menu, recipes, None, deadline=float("inf"), cancelled=lambda: False)
    flour = row(now, "борошно", A, (offer(now, A, "flour", "Борошно 100 г", 40, 100),))
    inputs = snapshot(now, (PlanStore(A, 0, "https://example.org"),), (flour,))
    rows, limit = compare(menu, candidates, inputs, store_penalty_cents=0,
                          budget=RecipeBudget(), cancelled=lambda: False)
    assert limit is None
    assert [(row["id"], row["delta_cents"]) for row in rows] == [("b", 0), ("c", 0), ("a", 4000), ("d", 0)]


def test_preview_shared_pack_and_no_purchase_are_known_zero_changes(clock):
    day, now = clock.today(), clock.now()
    pantry = (PantryStock("сіль", "сіль", Fraction(15), "g", None,
                          PantryLot("open", "opened", day, "use_by")),)
    a = dish("a", ingredient("f1", "борошно", "100"))
    b = dish("b", ingredient("s1", "сіль", "10"), ingredient("f2", "борошно", "50")) | {
        "title": "Страва B", "site_name": "Джерело", "source_url": "https://example.org/recipe"}
    policy = replace(POLICY, pantry_enabled=True)
    for stock, inputs, total in (
        (pantry, snapshot(now, (PlanStore(A, 0, "https://example.org"),), (
            row(now, "борошно", A, (offer(now, A, "flour", "Борошно 200 г", 40, 200),)),)), 4000),
        ((*pantry, PantryStock("борошно", "борошно", Fraction(150), "g", None,
                               PantryLot("flour", "unknown", None, None))),
         replace(snapshot(now, (), ()), valid_until=None), 0),
    ):
        menu = Menu((a,), (DishPortions("a", 4),), (), (), stock, day, policy, 1)
        candidates, eligible, requires_prices, limit = screen(
            menu, [(b, DishPortions("b", 4))], None, deadline=float("inf"), cancelled=lambda: False)
        assert (eligible, requires_prices, limit) == (1, bool(total), None)
        rows, _ = compare(menu, candidates, inputs, store_penalty_cents=0, budget=RecipeBudget(), cancelled=lambda: False)
        result, = rows
        assert result["delta_cents"] == 0
        assert result["before"]["checkout_cents"] == result["after"]["checkout_cents"] == total
