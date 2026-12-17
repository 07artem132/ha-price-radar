import asyncio
import json
from contextlib import asynccontextmanager
from datetime import timedelta

import pytest
from aiohttp.test_utils import TestClient

from price_radar.app.accounts.silpo_oauth import SILPO_BASE_URL
from price_radar.app.browser import AbHost
from price_radar.app.http import ReplayTransport
from price_radar.app.matching import SEARCH_LIMIT
from price_radar.app.panel import create_panel
from price_radar.app.server import (
    ACCOUNTS, CART, DATABASE, DISCOVERY, LOGIN_MANAGER, MATCHING, RECIPE_COMMANDS,
    RECIPE_PLANS, RECIPE_POLICIES, RECIPE_SEARCH,
)

import test_atb as atb
import test_silpo as silpo
from test_local_cart import cart
from test_product_panel_browser import Ingress, Page, add_cart_grams, cart_count, open_cart
from test_providers import replay_json
from test_recipe_calculation_browser import enter
from test_recipe_import import CONFIRM, PAGE, ROBOTS, page as recipe_page, preview as import_preview, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_pantry import configure
from test_recipe_search import NOT_FOUND
from test_recipe_todo import COMMANDS, advertise
from test_silpo_account import CHECKOUT_URL, REMOVE, UPSERT, VIEW
from test_store_discovery import CENTER, body, drive

pytestmark = pytest.mark.browser

CALCULATE = "/recipes/calculate"
PLAN = "/recipes/plan"
PREPARE = "/recipes/cart/prepare"
MCP = ("POST", f"{SILPO_BASE_URL}/mcp")
STATUS = "document.querySelector('.recipe-plan [role=status]')?.textContent"
SAVE = "Підтвердити й зберегти план"
PREPARE_BUTTON = "Підтвердити підготовку кошика Сільпо"


class PlanIngress(Ingress):
    def __init__(self):
        super().__init__()
        self.posted = {path: [] for path in (CALCULATE, PLAN, PREPARE, COMMANDS + "/confirm")}
        self.returned = {path: [] for path in self.posted}

    async def forward(self, request):
        path = "/" + request.match_info["path"]
        if request.method != "POST" or path not in self.posted:
            return await super().forward(request)
        self.posted[path].append(await request.json())
        response = await super().forward(request)
        self.returned[path].append(json.loads(response.body))
        return response


@pytest.fixture
async def open_plan(open_client, postgres_dsn, clock, abkit_host, tmp_path):
    @asynccontextmanager
    async def open_(*, connected=False, outcome=None, open_details=True, todo_status=None):
        _, _, routes, stock = atb.replay(clock)
        flour = card("97606", "Борошно 500 г", 50)
        egg = {**silpo.fixture("product"), "externalProductId": 101, "title": "Яйце куряче 1 шт",
               "stock": 8, "displayRatio": "1 шт", "price": 5, "slug": "yaitse-101",
               "barcodes": [], "sectionSlug": "yaitsia", "brandTitle": None}
        detail_route = silpo.detail_route(silpo.LOCAL, 101)
        routes.update({
            **silpo.catalog(), silpo.control(silpo.LOCAL): silpo.catalog_ready(silpo.LOCAL),
            silpo.search_route(silpo.LOCAL, "яйце", SEARCH_LIMIT): replay_json(200, {"items": [egg]}),
            detail_route: replay_json(200, egg),
            silpo.search_route(silpo.LOCAL, "борошно", SEARCH_LIMIT): replay_json(200, {"items": []}),
            ("GET", atb.search_url("яйце")): listing(),
            ("GET", atb.search_url("борошно")): listing(flour),
            ("GET", stock): replay_json(200, [{"id": 1262}]),
            ROBOTS: NOT_FOUND, PAGE: recipe_page(("12 яєць", "300 г борошна")),
        })
        transport = ReplayTransport(routes)
        cart_calls = []
        existing = {"productId": "900", "name": "Товар у кошику", "quantity": 1, "price": 25}
        products = [existing]
        slot = {"start": (clock.now() + timedelta(hours=1)).isoformat(),
                "end": (clock.now() + timedelta(hours=2)).isoformat()}
        tool_fields = {VIEW: [], UPSERT: ["cartId", "products"], REMOVE: ["cartId", "productIds"]}

        async def mcp_response():
            message = json.loads(transport.request_data[-1])
            method = message["method"]
            if method == "notifications/initialized":
                return replay_json(202, {})
            if method == "initialize":
                result = {"protocolVersion": "2025-03-26"}
            elif method == "tools/list":
                result = {"tools": [{"name": name, "inputSchema": {
                    "type": "object", "required": fields, "properties": dict.fromkeys(fields, {}),
                }} for name, fields in tool_fields.items()]}
            else:
                assert method == "tools/call"
                name, args = (message["params"][key] for key in ("name", "arguments"))
                cart_calls.append((name, args))
                validations = []
                if name == REMOVE:
                    products.clear()
                elif name == UPSERT:
                    products.append({"productId": "101", "name": "Яйце куряче", "quantity": 7, "price": 5})
                    if outcome == "uncertain":
                        return replay_json(502, {})
                    validations.append({"productId": "101", "reason": "Недоступна потрібна кількість"})
                else:
                    assert name == VIEW
                    if outcome == "stale":
                        routes[detail_route] = replay_json(200, {**egg, "price": 6})
                result = {"structuredContent": {"id": "fixture-cart", "branchId": silpo.LOCAL,
                    "deliveryType": "SelfPickup", "timeslot": slot, "products": products,
                    "calculation": {"totalAfterDiscounts": sum(row["quantity"] * row["price"] for row in products)},
                    "checkoutWebLink": CHECKOUT_URL, "validations": validations}}
            return replay_json(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})

        class CartReplay:
            def __await__(self):
                return mcp_response().__await__()

        routes[MCP] = CartReplay()
        api = await open_client(postgres_dsn, transport=transport, panel_port=0, data_dir=tmp_path,
                                abkit_host=abkit_host, scan_times=("01:00",), recipe_settings=settings)
        app = api.app
        async with asyncio.timeout(15):
            await app[DATABASE].wait_ready()
        await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb", "silpo"],
            "store_overrides": {"atb": "1262", "silpo": silpo.LOCAL}}))
        if connected:
            await app[ACCOUNTS].connect("silpo", {"access_token": "fixture-access"}, "Картка Сільпо",
                                          clock.now() + timedelta(hours=2))
        panel = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], allowed_peer="127.0.0.1",
                             recipe_search=app[RECIPE_SEARCH], recipe_policies=app[RECIPE_POLICIES],
                             matching=app[MATCHING], discovery=app[DISCOVERY], clock=clock,
                             cart_api=app[CART], recipe_plans=app[RECIPE_PLANS], recipe_commands=app[RECIPE_COMMANDS])
        ingress = PlanIngress()
        async with ingress.serve(panel), TestClient(ingress.upstream) as panel_client:
            await configure(panel_client, recipe_servings=4)
            preview = await drive(clock, import_preview(panel_client, clock, transport))
            await body(panel_client, "POST", CONFIRM, status=201, json=selection(preview))
            async with asyncio.timeout(45):
                host = await AbHost.start(abkit_host, tmp_path / "recipe-plan-browser")
                try:
                    opened = await host.call("open", width=320, height=720)
                    page = Page(host, opened["block"])
                    await page.call("goto", url=f"{ingress.url}#recipes")
                    await page.shown("#recipes-list > li button")
                    if open_details:
                        await page.click("#recipes-list > li button", "Деталі")
                        await page.shown(".recipe-calculation")
                    if todo_status is not None:
                        await advertise(api, clock, status=todo_status)
                    yield page, ingress, panel_client, cart_calls
                finally:
                    await host.close()

    return open_


async def calculate(page, clock, label="Розрахувати"):
    await page.click(".recipe-calculation button", label)
    await drive(clock, page.shown(".recipe-calculation-result:not([hidden])"))


async def save_plan(page):
    assert await page.js("""() => [...document.querySelectorAll('.recipe-plan button')]
        .find(button => button.textContent === 'Підтвердити й зберегти план').disabled""")
    await page.click(".recipe-plan-shortage")
    await page.click(".recipe-plan button", SAVE)


async def test_incompatible_todo_shows_local_todo_hint_but_still_saves_plan(open_plan, clock):
    async with open_plan(todo_status="unsupported_platform") as (page, ingress, _, cart_calls):
        await calculate(page, clock)
        await page.click(".recipe-calculation-result button", "Переглянути список покупок HA")
        await page.until("document.querySelector('.recipe-calculation-result').textContent.includes('Це не список Local to-do')")
        await save_plan(page)
        await page.until(f"{STATUS}?.includes('План самовивозу збережено')")
        await page.click(".recipe-plan button", "Переглянути список самовивозу HA")
        await page.until("""[...document.querySelectorAll('.recipe-plan [role=status]')].some(
            row => row.textContent.includes('Виберіть Local to-do'))""")
        assert not ingress.posted[COMMANDS + "/confirm"] and not cart_calls


async def test_pickup_preview_requires_explicit_confirmation_in_ingress(open_plan, clock):
    async with open_plan(todo_status="ready") as (page, ingress, _, cart_calls):
        await calculate(page, clock)
        await save_plan(page)
        await page.until(f"{STATUS}?.includes('План самовивозу збережено')")
        await page.click(".recipe-plan button", "Переглянути список самовивозу HA")
        await page.until("""[...document.querySelectorAll('.recipe-plan [role=status]')].some(
            row => row.textContent.includes('Мій список: Сумісний Local to-do'))""")
        assert not ingress.posted[COMMANDS + "/confirm"] and not cart_calls
        await page.click(".recipe-plan button", "Підтвердити додавання до HA")
        await page.until("""[...document.querySelectorAll('.recipe-plan [role=status]')].some(
            row => row.textContent.includes('Очікує Home Assistant'))""")
        request, = ingress.posted[COMMANDS + "/confirm"]
        assert set(request) == {"preview_id", "selected"} and request["selected"]
        assert not cart_calls


async def test_recipe_plan_latest_scope_explicit_shortage_and_stale_recovery(open_plan, clock):
    async with open_plan() as (page, ingress, panel, cart_calls):
        await calculate(page, clock)
        await page.choose(".recipe-calculation-result select", "silpo", "Мережа")
        await enter(page, ".recipe-servings-number", "5")
        await page.until("document.querySelector('.recipe-calculation-result:not([hidden])')?.textContent.includes('Порцій: 5')")
        version = ingress.returned[CALCULATE][-1]["version"]
        assert not ingress.posted[PLAN] and not ingress.posted[PREPARE]
        assert await page.js("() => document.querySelector('.recipe-plan').textContent.includes('7 шт.')")
        await configure(panel, recipe_servings=6)
        await save_plan(page)
        await page.until("document.querySelector('.recipe-calculation-status').textContent.includes('підтвердьте новий план')")
        assert ingress.posted[PLAN] == [{"version": version, "chain": "silpo", "allow_partial": True}]
        assert not await page.js("() => document.querySelector('.recipe-plan') !== null")

        await calculate(page, clock, "Оновити ціни")
        assert await page.js("() => document.querySelector('.recipe-servings-number').value") == "5"
        assert ingress.returned[CALCULATE][-1]["version"] != version
        await save_plan(page)
        await page.until(f"{STATUS}?.includes('План самовивозу збережено')")
        assert await page.js("() => document.querySelector('.recipe-plan code')?.textContent") == (
            ingress.returned[PLAN][-1]["plan_id"])
        assert ingress.posted[PLAN][-1] == {"version": ingress.returned[CALCULATE][-1]["version"],
                                             "chain": "silpo", "allow_partial": True}
        assert await page.js("() => document.querySelector('.recipe-plan').textContent.includes('підключіть акаунт')")
        assert not ingress.posted[PREPARE] and not cart_calls
        await page.choose(".recipe-calculation-result select", "atb", "Мережа")
        await save_plan(page)
        await page.until("document.querySelector('.recipe-plan').textContent.includes('У плані немає товарів Сільпо')")
        assert not ingress.posted[PREPARE] and not cart_calls
        assert not any(method == "POST" and path.startswith("/products/cart") for method, path in ingress.requests)


async def test_local_cart_through_recipe_checkout_keeps_the_same_draft(open_plan, clock):
    async with open_plan(connected=True, open_details=False) as (page, ingress, panel, cart_calls):
        await open_cart(page)
        await add_cart_grams(page, "борошно", "350")
        await cart_count(page, 1)
        draft = await cart(panel)
        await page.click("#cart-calculate")
        await page.focused("#recipe-shared-title")
        await drive(clock, page.shown("#recipe-shared-result .recipe-calculation-result:not([hidden])"))
        await page.click("#recipes-list > li:first-child button", "Деталі")
        await page.shown("#recipes-list > li:first-child .recipe-combine-choice")
        await page.click("#recipes-list > li:first-child .recipe-combine-choice")
        await page.click("#recipe-shared-result button", "Оновити ціни")
        await drive(clock, page.shown("#recipe-shared-result .recipe-plan"))
        assert ingress.posted[CALCULATE][-1]["include_cart"]
        assert len(ingress.posted[CALCULATE][-1]["recipes"]) == 1

        await save_plan(page)
        await page.until(f"{STATUS}?.includes('План самовивозу збережено')")
        saved = ingress.returned[PLAN][-1]
        pickups = {group["store"]["chain"]: group["items"][0] for group in saved["stores"]}
        assert [(pickups[chain]["packs"], pickups[chain]["quantity"]) for chain in ("atb", "silpo")] == [(2, 2), (8, 8)]
        assert saved["recipe"]["cart_revision"] == draft["cart_revision"]
        assert saved["recipe"]["shortages"][0]["shortage"] == "4"
        assert not cart_calls

        await page.click(".recipe-plan button", PREPARE_BUTTON)
        await drive(clock, page.until(f"{STATUS}?.includes('не порожній')"))
        await page.click(".recipe-plan button", "Додати")
        await drive(clock, page.until(f"{STATUS}?.includes('завершено')"))
        assert cart_calls[-1][1]["products"] == [{"productId": "101", "quantity": 8}]
        assert await cart(panel) == draft


@pytest.mark.parametrize(
    "choice,mode,outcome",
    [("Додати", "merge", None), ("Замінити", "replace", None), ("Скасувати", None, None),
     ("Додати", "merge", "uncertain"), ("Замінити", "replace", "stale")],
    ids=["merge", "replace", "cancel", "uncertain", "stale"],
)
async def test_recipe_cart_requires_explicit_conflict_resolution(open_plan, clock, choice, mode, outcome):
    async with open_plan(connected=True, outcome=outcome) as (page, ingress, _, cart_calls):
        await calculate(page, clock)
        await save_plan(page)
        await page.until(f"{STATUS}?.includes('План самовивозу збережено')")
        plan = ingress.returned[PLAN][-1]
        assert {group["store"]["chain"] for group in plan["stores"]} == {"silpo", "atb"}
        assert await page.js("() => document.querySelector('.recipe-plan').textContent.includes('Поза кошиком Сільпо залишаться: АТБ')")
        assert not cart_calls and not ingress.posted[PREPARE]
        payload = {"plan_id": plan["plan_id"]}
        await page.click(".recipe-plan button", PREPARE_BUTTON)
        await drive(clock, page.until(f"{STATUS}?.includes('не порожній')"))
        assert ingress.posted[PREPARE] == [payload]
        assert [name for name, _ in cart_calls] == [VIEW]
        assert await page.js("() => document.querySelector('.recipe-plan').textContent.includes('Товар у кошику')")
        await page.click(".recipe-plan button", choice)
        if mode is None:
            await page.until(f"{STATUS}?.includes('скасовано')")
            assert ingress.posted[PREPARE] == [payload]
            assert [name for name, _ in cart_calls] == [VIEW]
        elif outcome == "stale":
            await drive(clock, page.until("document.querySelector('.recipe-calculation-status').textContent.includes('підтвердьте новий план')"))
            assert ingress.posted[PREPARE] == [payload, {**payload, "mode": mode}]
            assert [name for name, _ in cart_calls] == [VIEW]
            assert not await page.js("() => document.querySelector('.recipe-plan') !== null")
        else:
            completion = "невідомий" if outcome == "uncertain" else "завершено"
            await drive(clock, page.until(f"{STATUS}?.includes({completion!r})"))
            assert ingress.posted[PREPARE] == [payload, {**payload, "mode": mode}]
            assert [name for name, _ in cart_calls] == [VIEW, VIEW, *([REMOVE] if mode == "replace" else []), UPSERT]
            assert cart_calls[-1][1]["products"] == [{"productId": "101", "quantity": 8}]
            if outcome == "uncertain":
                await page.shown(".recipe-plan a[href='https://silpo.ua/']")
                assert not await page.js("() => document.querySelector('.recipe-plan .recipe-tools button') !== null")
                await page.shown(".recipe-plan section button")
            else:
                await page.shown(f".recipe-plan a[href='{CHECKOUT_URL}']")
                for text in ("Яйце куряче — 7", "Недоступна потрібна кількість", "35,00" if mode == "replace" else "60,00"):
                    assert await page.js("(text) => document.querySelector('.recipe-plan').textContent.includes(text)", text)
        assert not any(method == "POST" and path.startswith("/products/cart") for method, path in ingress.requests)
