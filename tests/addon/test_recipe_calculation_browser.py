import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient

from price_radar.app.browser import AbHost
from price_radar.app.http import ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, LOGIN_MANAGER, MATCHING, RECIPE_POLICIES, RECIPE_SEARCH

import test_atb as atb
from test_local_cart import cart, mutation
from test_product_panel_browser import Ingress, Page, add_cart_grams, cart_count, open_cart
from test_providers import replay_json
from test_recipe_import import CONFIRM, PAGE, ROBOTS, URL, page as recipe_page, preview as import_preview, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_pantry import change, configure, line, lot, lot_change
from test_recipe_search import NOT_FOUND
from test_recipe_suggestions import product, publish
from test_store_discovery import CENTER, body, drive

pytestmark = pytest.mark.browser

CALCULATE = "/recipes/calculate"
PANTRY = "/recipes/pantry"
FLOUR = ("GET", atb.search_url("борошно"))
OIL = ("GET", atb.search_url("олія"))


class RecipeIngress(Ingress):
    def __init__(self):
        super().__init__()
        self.calculations = []
        self.hold = None
        self.failed_confirm = None
        self.held_sources = None
        self.held_library = None
        self.held_menu_preview = None

    async def forward(self, request):
        path = request.match_info["path"]
        if path == CONFIRM.lstrip("/") and self.failed_confirm:
            arrived, release = self.failed_confirm
            arrived.set()
            await release.wait()
            return web.json_response({"error": "Не вдалося зберегти рецепт."}, status=503)
        payload = None
        if request.method == "POST" and request.path == self.url.path.rstrip("/") + CALCULATE:
            payload = await request.json()
            self.calculations.append(payload)
        response = await super().forward(request)
        if path == "recipes/menu-preview" and self.held_menu_preview:
            arrived, release = self.held_menu_preview
            arrived.set()
            await release.wait()
        if path == "recipes" and request.method == "GET" and self.held_library:
            arrived, release = self.held_library
            arrived.set()
            await release.wait()
        if path == "recipes/sources" and self.held_sources:
            arrived, release = self.held_sources
            arrived.set()
            await release.wait()
        if payload is not None and self.hold and self.hold[0](payload):
            _, arrived, release = self.hold
            arrived.set()
            await release.wait()
        return response


@pytest.fixture
async def open_recipes(open_client, postgres_dsn, clock, abkit_host, tmp_path):
    @asynccontextmanager
    async def open_(*, deals=False, extra_servings=False):
        _, _, routes, stock = atb.replay(clock)
        routes.update({
            ROBOTS: NOT_FOUND,
            FLOUR: listing(card("97606", "Борошно 500 г", 50)), OIL: listing(),
            ("GET", stock): replay_json(200, [{"id": 1262}]),
        })
        first_page = recipe_page(("300 г борошна", "100 мл олії"))
        routes[PAGE] = replace(first_page, body=first_page.body.replace(rb"\u0421\u0442", rb"\u0410 \u0441\u0442"))
        second_url = URL.replace("id=42", "id=43")
        routes["GET", second_url] = recipe_page("300 г борошна", canonical=second_url)
        transport = ReplayTransport(routes)
        api = await open_client(postgres_dsn, transport=transport, panel_port=0,
                                data_dir=tmp_path, abkit_host=abkit_host, scan_times=("01:00",),
                                recipe_settings=settings)
        app = api.app
        async with asyncio.timeout(15):
            await app[DATABASE].wait_ready()
        panel = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], allowed_peer="127.0.0.1",
                             recipe_search=app[RECIPE_SEARCH], recipe_policies=app[RECIPE_POLICIES],
                             matching=app[MATCHING], discovery=app[DISCOVERY], clock=clock)
        ingress = RecipeIngress()
        async with ingress.serve(panel), TestClient(ingress.upstream) as panel_client:
            await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                                       "store_overrides": {"atb": "1262"}}))
            await configure(panel_client, recipe_servings=4, recipe_pantry_enabled=True,
                            recipe_have_by_default=["олія"], recipe_extra_servings_enabled=extra_servings)
            rows = []
            for url in (URL, second_url):
                preview = await drive(clock, import_preview(panel_client, clock, transport, url))
                rows.append(await body(panel_client, "POST", CONFIRM, status=201, json=selection(preview)))
            if deals:
                offer = product(clock, "97606", "Борошно 500 г", expiry=clock.now() + timedelta(minutes=2))
                await publish(app[DATABASE], clock, [(offer, "good")])
            async with asyncio.timeout(50):
                host = await AbHost.start(abkit_host, tmp_path / "recipe-calculation-browser")
                try:
                    opened = await host.call("open", width=320, height=720)
                    page = Page(host, opened["block"])
                    await page.call("goto", url=f"{ingress.url}#recipes")
                    await page.until("document.querySelectorAll('#recipes-list > li').length === 2")
                    yield page, ingress, panel_client, transport, rows
                finally:
                    if ingress.hold:
                        ingress.hold[2].set()
                    if ingress.held_menu_preview:
                        ingress.held_menu_preview[1].set()
                    if ingress.failed_confirm:
                        ingress.failed_confirm[1].set()
                    if ingress.held_sources:
                        ingress.held_sources[1].set()
                    if ingress.held_library:
                        ingress.held_library[1].set()
                    await host.close()

    return open_


async def test_recipe_suggestions_show_only_current_deal_badge(open_recipes, clock):
    async with open_recipes(deals=True) as (page, _, _, replay, _):
        await page.until("document.querySelectorAll('#recipe-suggestions-list > li').length === 1")
        assert await page.js("() => document.querySelectorAll('#recipes-list strong:not([hidden])').length") == 1
        assert await page.js("() => document.querySelector('#recipe-suggestions-list a').href.includes('id=43')")
        assert await page.js("() => document.querySelector('#recipe-suggestions-list').textContent.includes('Використано')")
        before = replay.requests[:]
        clock.advance(timedelta(minutes=2))
        await page.click("#recipe-suggestions-refresh")
        await page.until("document.querySelector('#recipe-suggestions-status').textContent.includes('підтвердженою')")
        assert await page.js("() => document.querySelectorAll('#recipes-list strong:not([hidden])').length") == 0
        assert replay.requests == before


async def enter(page, selector, value):
    await page.click(selector)
    for key in ("End", "Backspace"):
        await page.key(key)
    await page.call("input", events=[{"type": "text", "text": value}])
    await page.key("Tab")


async def test_extra_servings_are_cleared_when_the_selected_basket_changes(open_recipes, clock):
    async with open_recipes(extra_servings=True) as (page, ingress, _, transport, _):
        await page.click("#recipes-list > li:nth-child(2) button", "Деталі")
        await page.shown(".recipe-calculation")
        await page.click(".recipe-calculation button", "Розрахувати")
        await drive(clock, page.until("document.querySelector('.recipe-calculation-result:not([hidden])')"
                                     "?.textContent.includes('Лишиться: 200 г')"))
        query_count = transport.requests.count(FLOUR)
        await page.click(".recipe-extra-servings button", "Оцінити додаткові порції")
        await page.until("document.querySelector('.recipe-extra-servings [role=status]').textContent"
                         ".includes('Додаткові порції: 2')")
        assert await page.js("() => document.querySelector('.recipe-extra-servings').textContent.includes('борошно: бракує 25 г')")
        assert await page.js("() => document.querySelector('.recipe-servings-number').value === '4'")
        assert await page.js("() => document.querySelector('.recipe-calculation-result').textContent.includes('50,00')")

        await page.choose(".recipe-calculation-result select:first-of-type", "atb", "Мережа")
        await page.until("!document.querySelector('.recipe-extra-servings').textContent.includes('Додаткові порції: 2')")
        await page.click(".recipe-extra-servings button", "Оцінити додаткові порції")
        await page.until("document.querySelector('.recipe-extra-servings').textContent.includes('Додаткові порції: 2')")
        clock.advance(timedelta(hours=24))
        await page.click(".recipe-extra-servings button", "Оцінити додаткові порції")
        await page.until("document.querySelector('.recipe-extra-servings [role=status]').textContent.includes('змінилися')")
        assert len(ingress.calculations) == 1 and transport.requests.count(FLOUR) == query_count


async def test_recipe_calculation_latest_response_reuses_snapshot_and_requires_explicit_refresh(open_recipes, clock):
    async with open_recipes() as (page, ingress, panel_client, transport, _):
        await page.click("#recipes-list > li:first-child button", "Деталі")
        await page.shown(".recipe-calculation")
        await page.until("[...document.querySelectorAll('.recipe-have')].some(i => i.checked)")
        assert not ingress.calculations
        await page.click(".recipe-calculation button", "Розрахувати")
        await drive(clock, page.until("document.querySelector('.recipe-calculation-result').textContent.includes('Борошно 500 г')",
                                      timeout=8))
        for amount in ("50,00", "30,00"):
            assert await page.js("(amount) => document.querySelector('.recipe-calculation-result').textContent.includes(amount)",
                                 amount)
        assert await page.js("() => document.querySelector('.recipe-calculation-result').textContent.includes('Лишиться: 200 г')")
        assert await page.js("() => document.querySelector('.recipe-extra-servings').hidden")
        await page.choose(".recipe-calculation-result select", "atb", "Мережа")
        await page.click(".recipe-per-serving")
        assert await page.js("() => document.querySelector('.recipe-calculation-result').textContent.includes('7,50')")
        arrived, release = asyncio.Event(), asyncio.Event()
        ingress.hold = lambda args: args["recipes"][0]["servings"] == 2, arrived, release
        await enter(page, ".recipe-servings-number", "2")
        async with asyncio.timeout(3):
            await arrived.wait()
        try:
            await enter(page, ".recipe-servings-number", "6")
            await page.until("document.querySelector('.recipe-calculation-result:not([hidden])')?.textContent.includes('8,33')")
        finally:
            release.set()
        await page.until("document.querySelector('.recipe-servings-range').value === '6'")
        await page.click(".recipe-have:checked")
        await page.until("document.querySelector('.recipe-calculation-result:not([hidden])')?.textContent.includes('частково')")
        assert "version" not in ingress.calculations[0] and all("version" in item for item in ingress.calculations[1:])
        assert transport.requests.count(FLOUR) == 1
        assert ingress.calculations[-1]["recipes"][0]["need"]

        await configure(panel_client, recipe_chains=[])
        await enter(page, ".recipe-servings-number", "5")
        await page.until("document.querySelector('.recipe-calculation-status').textContent.includes('змінилися')")
        count = len(ingress.calculations)
        assert await page.js("() => document.querySelector('.recipe-servings-number').value") == "5"
        await page.click(".recipe-calculation button", "Оновити ціни")
        await page.until("document.querySelector('.recipe-calculation-result').textContent.includes('Виберіть магазини')")
        assert len(ingress.calculations) == count + 1 and "version" not in ingress.calculations[-1]
        assert await page.js("() => document.documentElement.scrollWidth === innerWidth")
        await page.click("details[data-ingredient-id] summary")
        await page.click("details[data-ingredient-id] button", "Виправити тут")
        await page.until("document.querySelector('.recipe-calculation-status').textContent.includes('відповідник змінився')")
        assert await page.js("() => document.querySelector('.recipe-calculation-result').hidden")


async def test_recipe_shared_calculation_and_pantry_conflict_keep_explicit_confirmation(open_recipes, clock):
    async with open_recipes(extra_servings=True) as (page, ingress, panel_client, _, rows):
        for index in (1, 2):
            await page.click(f"#recipes-list > li:nth-child({index}) button", "Деталі")
            await page.shown(f"#recipes-list > li:nth-child({index}) .recipe-combine-choice")
            await page.click(f"#recipes-list > li:nth-child({index}) .recipe-combine-choice")
        await page.click("#recipe-combine")
        await drive(clock, page.until("document.querySelector('#recipe-shared-result').textContent.includes('Борошно 500 г')",
                                      timeout=8))
        assert {item["id"] for item in ingress.calculations[-1]["recipes"]} == {row["id"] for row in rows}
        extra = "#recipe-shared-result .recipe-extra-servings"
        await page.choose(f"{extra} select", rows[1]["id"], "Страва для додаткових порцій")
        await page.click(f"{extra} button", "Оцінити додаткові порції")
        await page.until(f"document.querySelector('{extra} [role=status]').textContent.includes('Додаткові порції: 5')")
        await page.choose(f"{extra} select", rows[0]["id"], "Страва для додаткових порцій")
        assert await page.js("(s) => !document.querySelector(s).textContent.includes('Додаткові порції: 5')", extra)
        await page.click(f"{extra} button", "Оцінити додаткові порції")
        await page.until(f"document.querySelector('{extra} [role=status]').textContent.includes('Додаткові порції: 0')")
        assert await page.js("(s) => document.querySelector(s).textContent.includes('олія: бракує 25 мл')", extra)
        assert len(ingress.calculations) == 1
        await page.click("#recipe-pantry-open")
        await page.until("!document.querySelector('#recipe-pantry-form').hidden")
        await enter(page, ".recipe-pantry-product", "часник")
        await enter(page, ".recipe-pantry-query", "часник")
        await page.choose(".recipe-pantry-unit", "clove", "Міра")
        await enter(page, ".recipe-pantry-acquired", "9")
        await enter(page, ".recipe-pantry-used", "3")
        await page.click("#recipe-pantry-preview")
        await page.until("document.querySelector('#recipe-pantry-movements').textContent.includes('0 + 9 − 3 = 6')")
        original = await body(panel_client, "GET", PANTRY)
        assert original["entries"] == []
        await body(panel_client, "POST", PANTRY + "/confirm", json=change(original["revision"], line(acquired="1")))
        await page.click("#recipe-pantry-confirm")
        await page.until("document.querySelector('#recipe-pantry-status').textContent.includes('змінилася')")
        assert await page.js("() => document.querySelector('.recipe-pantry-acquired').value") == "9"
        assert (await body(panel_client, "GET", PANTRY))["entries"][0]["quantity"] == "1"
        await page.click("#recipe-pantry-preview")
        await page.until("document.querySelector('#recipe-pantry-movements').textContent.includes('1 + 9 − 3 = 7')")
        await page.click("#recipe-pantry-confirm")
        await page.until("document.querySelector('#recipe-pantry-status').textContent.includes('Збережено')")
        entries = (await body(panel_client, "GET", PANTRY))["entries"]
        assert [(item["quantity"], item["cost_cents"]) for item in entries] == [("7", None)]
        await page.click("#recipe-pantry-stock button", "Записати рух")
        await enter(page, ".recipe-pantry-used", "2")
        await page.click(".recipe-pantry-correct")
        await enter(page, ".recipe-pantry-corrected-cost", "350")
        await page.click("#recipe-pantry-preview")
        await page.until("document.querySelector('#recipe-pantry-movements').textContent.includes('3,50')")
        await page.click("#recipe-pantry-confirm")
        await page.until("document.querySelector('#recipe-pantry-status').textContent.includes('Збережено')")
        entries = (await body(panel_client, "GET", PANTRY))["entries"]
        assert [(item["quantity"], item["cost_cents"]) for item in entries] == [("5", 350)]
        assert not any(method == "POST" and path.startswith("/products/cart") for method, path in ingress.requests)


async def test_pantry_lots_accessible_preview_and_forecast_on_narrow_screen(open_recipes, clock):
    async with open_recipes() as (page, ingress, panel, _, _):
        await configure(panel, recipe_pantry_lots_enabled=True, recipe_pantry_reminders_enabled=True,
                        recipe_pantry_reminder_days=0)
        stock = await body(panel, "GET", PANTRY)
        flour = {"product": "борошно", "query": "борошно", "unit": "g"}
        today = clock.today().isoformat()
        past = (clock.today() - timedelta(days=1)).isoformat()
        await body(panel, "POST", PANTRY + "/confirm", json=lot_change(
            stock, lot(**flour, acquired="400", cost=400, opened="closed", label_date=today, date_kind="use_by"),
            lot(**flour, acquired="500", label_date=past, date_kind="best_before"), lot(**flour, acquired="10")))
        initial = await body(panel, "GET", PANTRY)
        await page.click("#recipe-pantry-open")
        await page.focused("#recipe-pantry-title")
        await page.shown("#recipe-pantry-stock button")
        assert await page.js("""() => {
            const stock = document.querySelector('#recipe-pantry-stock');
            return [...stock.querySelectorAll('h5')].map(heading => heading.textContent);
        }""") == ["Загальний залишок", "Використати спершу", "Дата невідома", "Дата минула"]
        assert await page.js("() => document.querySelector('#recipe-pantry-stock ul').textContent.includes('910 г')")
        await page.until("document.querySelector('#recipe-pantry-stock').textContent.includes('дата на етикетці сьогодні')")
        assert await page.js("() => document.documentElement.scrollWidth <= innerWidth")
        await page.key("Tab")
        await page.focused("#recipe-pantry-stock button")
        await page.key("Enter")
        await page.focused("#recipe-pantry-lines select:not(:disabled)")
        await page.choose("#recipe-pantry-lines select:not(:disabled)", "opened", "Стан відкриття")
        await page.click("#recipe-pantry-preview")
        await page.focused("#recipe-pantry-confirm")
        await page.until("document.querySelector('#recipe-pantry-movements').textContent.includes('Відкрито')")
        assert await body(panel, "GET", PANTRY) == initial
        await page.key("Enter")
        await page.until("document.querySelector('#recipe-pantry-stock').textContent.includes('Відкрито')")
        after = await body(panel, "GET", PANTRY)
        assert after["entries"][0]["opened"] == "opened"
        assert after["entries"][0]["quantity"] == "400"
        await page.click("#recipe-pantry-close")
        await page.focused("#recipe-pantry-open")
        await page.click("#recipes-list > li:first-child button", "Деталі")
        await page.shown(".recipe-calculation")
        await page.click(".recipe-calculation button", "Розрахувати")
        await drive(clock, page.until("""document.querySelector('.recipe-calculation-result').textContent
             .includes('використано б 300 г · лишилося б 100 г')""", timeout=8))
        assert await body(panel, "GET", PANTRY) == after
        assert [(path, status, cache) for path, status, cache in ingress.responses if path.startswith(PANTRY)] == [
            (PANTRY, 200, "no-store"), (PANTRY + "/preview", 200, "no-store"),
            (PANTRY + "/confirm", 200, "no-store"), (PANTRY, 200, "no-store"),
        ]


async def test_cart_opens_shared_calculation_and_never_reprices_a_changed_draft(open_recipes, clock):
    async with open_recipes() as (page, ingress, panel, _, rows):
        await open_cart(page)
        await add_cart_grams(page, "борошно", "350")
        await cart_count(page, 1)
        saved = await cart(panel)
        before = await body(panel, "GET", PANTRY)
        await body(panel, "POST", PANTRY + "/confirm", json=change(before["revision"],
                   line(product="борошно", query="борошно", unit="g", acquired="100", cost=1000)))
        stocked = await body(panel, "GET", PANTRY)

        assert not ingress.calculations
        start = len(ingress.requests)
        await page.click("#cart-calculate")
        await page.focused("#recipe-shared-title")
        await drive(clock, page.until("document.querySelector('#recipe-shared-result').innerText.includes('Із комори: 100 г')"))
        assert ingress.calculations == [{"recipes": [], "include_cart": True}]
        assert await page.js("() => !document.querySelector('#cart-section').checkVisibility()")

        await page.click("#recipes-list > li:first-child button", "Деталі")
        await page.shown("#recipes-list > li:first-child .recipe-combine-choice")
        await page.click("#recipes-list > li:first-child .recipe-combine-choice")
        await page.click("#recipe-shared-result button", "Оновити ціни")
        await drive(clock, page.until("""document.querySelector('#recipe-shared-result').innerText.includes('100,00') &&
            document.querySelector('#recipe-shared-result').innerText.includes('Вже є · купувати не потрібно')"""))
        assert ingress.calculations[-1]["include_cart"]
        assert len(ingress.calculations[-1]["recipes"]) == 1
        assert ingress.calculations[-1]["recipes"][0]["id"] in {row["id"] for row in rows}
        assert await page.js("""() => {
            const result = document.querySelector('#recipe-shared-result');
            return result.innerText.includes('65,00') && result.innerText.match(/Із комори: 100 г/g)?.length === 1;
        }""")

        await page.click("#recipes-list > li:first-child .recipe-have:checked")
        await drive(clock, page.until("""document.querySelector('#recipe-shared-result').innerText.includes('частково') &&
            document.querySelector('#recipe-shared-result').innerText.includes('Не знайдено товар')"""))
        assert "version" in ingress.calculations[-1]
        assert await page.js("() => document.documentElement.scrollWidth === innerWidth")
        assert await body(panel, "GET", PANTRY) == stocked
        assert await cart(panel) == saved
        assert [(method, path) for method, path in ingress.requests[start:] if method != "GET"] == [
            ("POST", CALCULATE), ("POST", CALCULATE), ("POST", CALCULATE),
        ]
        assert not any(path.startswith(("/api/accounts", "/recipes/pantry", "/recipes/commands", "/recipes/cart"))
                       for _, path in ingress.requests[start:])

        newer = await cart(panel, mutation(saved["cart_revision"], "update",
                                          line_id=saved["lines"][0]["id"], quantity="450"))
        await page.call("nav", go="back")
        await page.focused("#cart-calculate")
        await page.until("document.querySelector('#cart-lines input').value === '450'")
        await page.call("nav", go="forward")
        await page.until("document.querySelector('#recipe-shared-result .recipe-calculation-status').innerText.includes('Кошик змінився')")
        assert len(ingress.calculations) == 3
        assert await page.js("() => document.querySelector('#recipe-shared-result .recipe-calculation-result').hidden")
        await page.click("#recipe-shared-result button", "Оновити ціни")
        await drive(clock, page.until("document.querySelector('#recipe-shared-result').innerText.includes('450 г')"))
        assert "version" not in ingress.calculations[-1]
        assert await cart(panel) == newer
        assert await body(panel, "GET", PANTRY) == stocked


async def test_cart_waits_for_recipe_sources_refreshed_after_failed_save(open_recipes, clock):
    async with open_recipes() as (page, ingress, _, _, _):
        await open_cart(page)
        await add_cart_grams(page, "борошно", "350")
        await cart_count(page, 1)
        await page.call("nav", go="back")
        await page.shown("#recipe-paste")
        await page.js(f"""() => {{
            document.querySelector('#recipe-url').value = {URL!r};
            document.querySelector('#recipe-paste').requestSubmit();
        }}""")
        await drive(clock, page.shown("#recipe-preview"))
        ingress.failed_confirm = confirm_arrived, release_confirm = asyncio.Event(), asyncio.Event()
        await page.click("#recipe-preview button", "Зберегти цю страву")
        await drive(clock, confirm_arrived.wait())
        await open_cart(page)

        ingress.held_sources = sources_arrived, release_sources = asyncio.Event(), asyncio.Event()
        release_confirm.set()
        await drive(clock, sources_arrived.wait())
        await page.click("#cart-calculate")
        await page.focused("#recipe-title")
        assert not ingress.calculations
        release_sources.set()
        await drive(clock, page.until("document.querySelector('#recipe-shared-result').innerText.includes('Борошно 500 г')"))
        assert ingress.calculations == [{"recipes": [], "include_cart": True}]


async def test_cart_revision_beats_in_flight_calculation_response(open_recipes, clock):
    async with open_recipes() as (page, ingress, panel, _, _):
        await open_cart(page)
        await add_cart_grams(page, "борошно", "350")
        await cart_count(page, 1)
        before = await cart(panel)
        arrived, release = asyncio.Event(), asyncio.Event()
        ingress.hold = lambda args: args["include_cart"], arrived, release
        await page.click("#cart-calculate")
        await drive(clock, arrived.wait())

        await cart(panel, mutation(before["cart_revision"], "update",
                                  line_id=before["lines"][0]["id"], quantity="450"))
        await page.call("nav", go="back")
        await page.until("document.querySelector('#cart-lines input').value === '450'")
        await page.call("nav", go="forward")
        release.set()
        await page.until("document.querySelector('#recipe-shared-result .recipe-calculation-status').innerText.includes('Кошик змінився')")
        assert len(ingress.calculations) == 1
        assert await page.js("() => document.querySelector('#recipe-shared-result .recipe-calculation-result').hidden")
