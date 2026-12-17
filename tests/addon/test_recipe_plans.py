import json
from datetime import datetime, time, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pytest

from price_radar.app.clock import KYIV
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.plan_inputs import SEARCH_LIMIT
from price_radar.app.providers.base import Offer
from price_radar.app.recipe_pantry import RecipePantry
from price_radar.app.server import ACCOUNTS, DATABASE, SILPO_OAUTH

import test_atb as atb
import test_silpo as silpo
from test_local_cart import cart, mutation
from test_providers import replay_json
from test_recipe_calculation import CALCULATE
from test_recipe_import import CONFIRM, IMPORT, PAGE, ROBOTS, URL, page, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_pantry import configure, lot, lot_change
from test_recipe_search import NOT_FOUND, finish, recipe_panel
from test_silpo_account import BONUSES, CHECKOUT, CREATE, REMOVE, UPSERT, VIEW, Shop
from test_store_discovery import CENTER, body, drive

PLAN = "/recipes/plan"
PREPARE = "/recipes/cart/prepare"
SKU = "silpo:101"


class CartReplay(ReplayTransport):
    def __init__(self, routes):
        super().__init__(routes)
        self.responses = routes
        self.shop = Shop()
        self.shop.cart_tools()
        self.shop.prices["101"] = 7
        self.resource = None
        self.calls = []
        self.uncertain = None
        self.changed_price_after_view = None

    async def request(self, method, url, *, headers, data=None, read_body=None):
        if (method, url) != ("POST", self.resource):
            return await super().request(method, url, headers=headers, data=data, read_body=read_body)
        message = json.loads(data)
        status = 200
        match message["method"]:
            case "initialize":
                result = {"protocolVersion": message["params"]["protocolVersion"]}
            case "notifications/initialized":
                status, result = 202, {}
            case "tools/list":
                result = {"tools": [{"name": name, "inputSchema": {"type": "object", "required": fields,
                          "properties": dict.fromkeys(fields, {})}} for name, fields in self.shop.tools.items()]}
            case "tools/call":
                name, args = message["params"]["name"], message["params"]["arguments"]
                assert name not in (CHECKOUT, BONUSES)
                self.calls.append((name, args))
                result = {"structuredContent": self.shop.cart_call(name, args)}
                if name == VIEW and self.changed_price_after_view is not None:
                    route = silpo.detail_route(silpo.LOCAL, 101)
                    self.responses[route] = replay_json(200, product(price=self.changed_price_after_view))
                if name == UPSERT and self.uncertain is not None:
                    status, self.uncertain = self.uncertain, None
            case _:
                pytest.fail(f"Unexpected MCP request: {message['method']}")
        reply = {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
        self.responses[method, url] = HttpResponse(status, json.dumps(reply).encode(),
                                                  {"Content-Type": "application/json", "MCP-Session-Id": "replay"})
        return await super().request(method, url, headers=headers, data=data, read_body=read_body)


def product(ref=101, **fields):
    return {**silpo.fixture("product"), "branchId": silpo.LOCAL, "externalProductId": ref,
            "title": "Яйце куряче", "displayRatio": "Поштучно", "ratio": "шт", "weighted": False,
            "price": 7, "oldPrice": None, "stock": 8, "specialPrices": [], **fields}


def silpo_routes(eggs=(), carrots=()):
    return {**silpo.catalog(), silpo.control(silpo.LOCAL): silpo.catalog_ready(silpo.LOCAL),
            silpo.search_route(silpo.LOCAL, "яйце", SEARCH_LIMIT): replay_json(200, {"items": eggs}),
            silpo.search_route(silpo.LOCAL, "морква", SEARCH_LIMIT): replay_json(200, {"items": carrots})}


async def import_recipe(panel, clock):
    preview = await finish(clock, panel.post(IMPORT, json={"url": URL}), timeout=8)
    return await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))


async def basket_setup(recipe_panel, clock, *, connected=True, existing=False):
    egg = product()
    detail = silpo.detail_route(silpo.LOCAL, 101)
    routes = {**silpo_routes([egg]), ROBOTS: NOT_FOUND, PAGE: page("7 яєць"), detail: replay_json(200, egg)}
    replay = CartReplay(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    replay.resource = api.app[SILPO_OAUTH].resource
    if connected:
        await api.app[ACCOUNTS].connect("silpo", {"access_token": "synthetic-recipe-replay"}, "Сільпо", None)
    slot = {"start": (clock.now() + timedelta(hours=1)).isoformat(),
            "end": (clock.now() + timedelta(hours=2)).isoformat(), "available": True}
    replay.shop.slots = [slot]
    if existing:
        replay.shop.cart = {"id": "fixture-cart", "branchId": silpo.LOCAL, "deliveryType": "SelfPickup",
                            "timeslot": slot, "products": [{"productId": "900", "quantity": 1, "name": "Товар 900", "price": 25}]}
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["silpo"],
                                                               "store_overrides": {"silpo": silpo.LOCAL}}))
    dish = await import_recipe(panel, clock)
    draft = await cart(panel, mutation(0, "add", kind="need", query="яйце", quantity="5", unit="pcs"))
    args = {"recipes": [{"id": dish["id"], "servings": 4}], "include_cart": True}
    result = await drive(clock, body(panel, "POST", CALCULATE, json=args))
    group, = result["combined"]["groups"]
    assert (group["needed"], group["shortage"], result["cart_revision"]) == ("12", "4", 1)
    return api, panel, replay, draft, args, {"version": result["version"]}


async def save(panel, request):
    return await body(panel, "POST", PLAN, status=201, json=request | {"allow_partial": True})


async def prepare(panel, clock, plan, status=200, **fields):
    return await drive(clock, body(panel, "POST", PREPARE, status=status, json={"plan_id": plan["plan_id"], **fields}))


async def test_recipe_and_local_need_shortage_only_buys_eight(recipe_panel, clock):
    api, panel, replay, draft, args, request = await basket_setup(recipe_panel, clock)
    assert (await api.post(PLAN, json=request)).status == 404
    assert (await api.post(PREPARE, json={})).status == 404
    assert (await panel.post(PLAN, json=request, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    assert (await panel.post(PREPARE, json={}, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    assert (await panel.post(PLAN, data="version=forged")).status == 415
    before = list(replay.requests)
    pantry = RecipePantry(api.app[DATABASE])
    revision = await pantry.revision()
    missing = await body(panel, "POST", PLAN, status=409, json=request)
    assert missing["error"] == "shortage_confirmation_required"
    saved = await save(panel, request)
    row, = saved["stores"][0]["items"]
    assert (row["product_key"], row["packs"], row["quantity"], row["sum_cents"]) == (SKU, 8, 8, 5600)
    shortage, = saved["recipe"]["shortages"]
    assert (shortage["needed"], shortage["shortage"], shortage["unit"]) == ("12", "4", "pcs")
    read = await body(api, "GET", f"/api/plan/{saved['plan_id']}")
    assert read["stores"] == saved["stores"] and read["recipe"] == saved["recipe"]
    assert "_recipe_inputs" not in read and replay.requests == before
    confirmed = await prepare(panel, clock, saved)
    assert confirmed["added"][0]["quantity"] == 8 and confirmed["total"] == 56
    write, = [args for name, args in replay.calls if name == UPSERT]
    assert write["products"] == [{"productId": "101", "quantity": 8}]
    assert (await cart(panel)) == draft and await pantry.revision() == revision

    changed = await cart(panel, mutation(1, "update", line_id=draft["lines"][0]["id"], quantity="6"))
    stale = await body(panel, "POST", PLAN, status=409, json=request | {"allow_partial": True})
    assert stale["error"] == "recipe_changed" and await cart(panel) == changed
    stale = await prepare(panel, clock, saved, 409)
    assert stale["error"] == "recipe_changed"
    assert any(change["field"] == "cart_revision" for change in stale["changes"])
    result = await drive(clock, body(panel, "POST", CALCULATE, json=args))
    assert result["cart_revision"] == 2 and result["combined"]["groups"][0]["shortage"] == "5"


async def test_saved_plan_using_pantry_lot_expires_at_local_midnight(recipe_panel, clock):
    api, panel, replay, draft, args, _ = await basket_setup(recipe_panel, clock)
    midnight = datetime.combine(clock.today() + timedelta(days=1), time(), KYIV)
    clock.advance(midnight - clock.now() - timedelta(minutes=10))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True)
    stock = await body(panel, "GET", "/recipes/pantry")
    await body(panel, "POST", "/recipes/pantry/confirm", json=lot_change(
        stock, lot(product="яйце", query="яйце", unit="pcs", acquired="1", cost=700,
                   label_date=clock.today().isoformat(), date_kind="use_by")))
    stocked = await body(panel, "GET", "/recipes/pantry")
    result = await drive(clock, body(panel, "POST", CALCULATE, json=args))
    group, = result["combined"]["groups"]
    assert group["pantry_lots"][0]["used"] == "1"
    saved = await save(panel, {"version": result["version"]})
    assert datetime.fromisoformat(saved["recipe"]["valid_until"]) == midnight

    clock.advance(midnight - clock.now())
    stale = await prepare(panel, clock, saved, 409)
    assert stale["error"] == "recipe_changed"
    assert any(change["field"] == "valid_until" for change in stale["changes"])
    assert not replay.calls
    await configure(panel, recipe_pantry_lots_enabled=False)
    read = await body(api, "GET", f"/api/plan/{saved['plan_id']}")
    assert read["stores"] == saved["stores"] and read["recipe"] == saved["recipe"]
    assert (await body(panel, "GET", "/recipes/pantry"))["revision"] == stocked["revision"]
    assert await cart(panel) == draft


async def test_changed_packaging_requires_new_confirmation_before_save(recipe_panel, clock):
    api, panel, replay, _, _, request = await basket_setup(recipe_panel, clock)
    now = clock.now()
    packaged = Offer("silpo", silpo.LOCAL, "store", "101", "Яйця курячі 6 шт", Decimal(7),
                     "https://silpo.ua/product/yaitse", "in_stock", now, sale_kind="packaged", pack_count=6)
    await api.app[DATABASE].record_observation(packaged, now)
    rejected = await body(panel, "POST", PLAN, status=409, json=request | {"allow_partial": True})
    assert rejected["error"] == "recipe_changed" and not replay.calls


async def test_plan_preserves_two_pack_sizes_and_confirmed_weight(recipe_panel, clock):
    _, _, routes, stock = atb.replay(clock)
    egg = product()
    bag = product(103, title="Яйце куряче 10 шт", displayRatio="10 шт", price=50)
    carrot = product(102, title="Морква", ratio="кг", displayRatio="100 г", weighted=True, price=40, stock=20)
    routes.update({**silpo_routes([egg, bag], [carrot]), ROBOTS: NOT_FOUND,
                   PAGE: page(["12 яєць", "150 г моркви", "300 г борошна"]),
                   silpo.search_route(silpo.LOCAL, "борошно", SEARCH_LIMIT): replay_json(200, {"items": []}),
                   ("GET", atb.search_url("яйце")): listing(), ("GET", atb.search_url("морква")): listing(),
                   ("GET", atb.search_url("борошно")): listing(card("97606", "Борошно 500 г", 25)),
                   ("GET", stock): replay_json(200, [{"id": 1262}]),
                   **{silpo.detail_route(silpo.LOCAL, row["externalProductId"]): replay_json(200, row)
                      for row in (egg, bag, carrot)}})
    replay = CartReplay(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    replay.resource = api.app[SILPO_OAUTH].resource
    replay.shop.prices.update({"102": 40, "103": 50})
    replay.shop.slots = [{"start": (clock.now() + timedelta(hours=1)).isoformat(),
                          "end": (clock.now() + timedelta(hours=2)).isoformat(), "available": True}]
    await api.app[ACCOUNTS].connect("silpo", {"access_token": "synthetic-recipe-replay"}, "Сільпо", None)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb", "silpo"],
                            "store_overrides": {"atb": "1262", "silpo": silpo.LOCAL}}))
    dish = await import_recipe(panel, clock)
    result = await drive(clock, body(panel, "POST", CALCULATE, json={
        "recipes": [{"id": dish["id"], "servings": 4}], "criteria": {"max_stores": 2},
    }))
    saved = await body(panel, "POST", PLAN, status=201, json={"version": result["version"]})
    groups = {group["store"]["chain"]: group["items"] for group in saved["stores"]}
    flour, = groups["atb"]
    assert (flour["product_key"], flour["packs"], flour["quantity"]) == ("atb:97606", 1, 1)
    egg_row, weight, pack_row = groups["silpo"]
    assert [(row["product_key"], row["packs"], row["quantity"], row["sale_unit"])
            for row in (egg_row, pack_row)] == [
        ("silpo:101", 2, 2, "piece"), ("silpo:103", 1, 1, "pack"),
    ]
    assert (weight["sale_unit"], weight["packs"], weight["confirmed_quantity"], weight["sum_cents"]) == (
        "kg", .24, "6/25", 960)
    confirmed = await prepare(panel, clock, saved)
    assert confirmed["excluded_chains"] == ["atb"]
    upsert, = [args for name, args in replay.calls if name == UPSERT]
    assert upsert["products"] == [{"productId": "101", "quantity": 2}, {"productId": "102", "quantity": .24},
                                  {"productId": "103", "quantity": 1}]


@pytest.mark.parametrize("mode", ["merge", "replace"])
async def test_existing_cart_requires_explicit_choice_for_same_plan(recipe_panel, clock, mode):
    _, panel, replay, _, _, request = await basket_setup(recipe_panel, clock, existing=True)
    saved = await save(panel, request)
    another = await save(panel, request)
    assert (await prepare(panel, clock, saved, 409, mode=mode))["error"] == "cart_confirmation_required"
    conflict = await prepare(panel, clock, saved, 409)
    assert conflict["error"] == "cart_not_empty" and conflict["items"][0]["product_id"] == "900"
    assert [name for name, _ in replay.calls] == [VIEW]  # Скасування не надсилає нової дії.
    assert (await prepare(panel, clock, another, 409, mode=mode))["error"] == "cart_confirmation_required"
    result = await prepare(panel, clock, saved, mode=mode)
    assert {row["product_id"] for row in result["items"]} == ({"101", "900"} if mode == "merge" else {"101"})
    assert [name for name, _ in replay.calls if name != VIEW] == ([UPSERT] if mode == "merge" else [REMOVE, UPSERT])


@pytest.mark.parametrize("field,value", [("price", 9), ("stock", 2)])
async def test_prepare_rechecks_exact_price_and_stock_before_cart(recipe_panel, clock, field, value):
    _, panel, replay, _, _, request = await basket_setup(recipe_panel, clock)
    saved = await save(panel, request)
    replay.responses[silpo.detail_route(silpo.LOCAL, 101)] = replay_json(200, product(**{field: value}))
    problem = await prepare(panel, clock, saved, 409)
    assert problem["error"] == "recipe_changed"
    assert problem["changes"] == [{"product_key": SKU, "field": field, "before": "7" if field == "price" else "8",
                                   "after": str(value)}]
    assert not replay.calls


async def test_price_changes_between_confirmed_validation_and_first_write(recipe_panel, clock):
    _, panel, replay, _, _, request = await basket_setup(recipe_panel, clock, existing=True)
    saved = await save(panel, request)
    assert (await prepare(panel, clock, saved, 409))["error"] == "cart_not_empty"
    replay.changed_price_after_view = 9
    conflict = await prepare(panel, clock, saved, 409, mode="replace")
    assert conflict["error"] == "recipe_changed" and conflict["changes"] == [
        {"field": "price", "product_key": SKU, "before": "7", "after": "9"},
    ]
    assert [name for name, _ in replay.calls] == [VIEW, VIEW]


async def test_prepare_rejects_two_pickups_before_network(recipe_panel, clock):
    api, panel, replay, _, _, request = await basket_setup(recipe_panel, clock)
    saved = await save(panel, request)
    db, plan_id = api.app[DATABASE], UUID(saved["plan_id"])
    stored = await db.saved_plan(plan_id, clock.now(), include_recipe_inputs=True)
    group, = stored["stores"]
    duplicate_id = uuid4()
    stored["stores"].append({**group, "store": {**group["store"], "store_id": silpo.OTHER}})
    await db.save_plan(duplicate_id, stored, clock.now())
    before = list(replay.requests)
    result = await prepare(panel, clock, {"plan_id": str(duplicate_id)}, 400)
    assert result["error"] == "multiple_pickup_stores" and replay.requests == before


@pytest.mark.parametrize(("change", "code"), [("account", "account_not_connected"), ("expiry", "plan_stale")])
async def test_conflict_does_not_authorize_after_account_or_plan_expiry(recipe_panel, clock, change, code):
    api, panel, replay, _, _, request = await basket_setup(recipe_panel, clock, existing=True)
    saved = await save(panel, request)
    assert (await prepare(panel, clock, saved, 409))["error"] == "cart_not_empty"
    if change == "account":
        await api.app[ACCOUNTS].logout("silpo")
    else:
        clock.advance(timedelta(days=1))
    before = list(replay.calls)
    assert (await prepare(panel, clock, saved, 409, mode="replace"))["error"] == code
    assert replay.calls == before and replay.shop.cart["products"][0]["productId"] == "900"


@pytest.mark.parametrize("status", [404, 502, None])
async def test_cart_acknowledges_unavailable_or_uncertain_write_without_replay(recipe_panel, clock, status):
    api, panel, replay, draft, _, request = await basket_setup(recipe_panel, clock)
    saved = await save(panel, request)
    replay.uncertain = status
    if status is None:
        replay.shop.sold_out.add("101")
        result = await prepare(panel, clock, saved)
        assert not result["added"] and result["unavailable"] == [{"product_id": "101", "reason": "Немає в наявності"}]
    else:
        result = await prepare(panel, clock, saved, 502)
        assert result["error"] == "prepare_uncertain"
        assert (await prepare(panel, clock, saved, 409))["error"] == "prepare_uncertain"
        assert len(replay.shop.cart["products"]) == 1
    assert [name for name, _ in replay.calls] == [VIEW, "silpo_get_time_slots", CREATE, UPSERT]
    assert await cart(panel) == draft and replay.shop.applied == 0
