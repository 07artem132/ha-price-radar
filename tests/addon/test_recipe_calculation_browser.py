import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

import pytest
from aiohttp.test_utils import TestClient

from price_radar.app.browser import AbHost
from price_radar.app.http import ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, LOGIN_MANAGER, MATCHING, RECIPE_POLICIES, RECIPE_SEARCH

import test_atb as atb
from test_product_panel_browser import Ingress, Page
from test_providers import replay_json
from test_recipe_import import CONFIRM, PAGE, ROBOTS, URL, page as recipe_page, preview as import_preview, selection, settings
from test_recipe_inputs import card, listing
from test_recipe_pantry import change, configure, line
from test_recipe_search import NOT_FOUND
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

    async def forward(self, request):
        payload = None
        if request.method == "POST" and request.path == self.url.path.rstrip("/") + CALCULATE:
            payload = await request.json()
            self.calculations.append(payload)
        response = await super().forward(request)
        if payload is not None and self.hold and payload["recipes"][0]["servings"] == 2:
            arrived, release = self.hold
            arrived.set()
            await release.wait()
        return response


@pytest.fixture
async def open_recipes(open_client, postgres_dsn, clock, abkit_host, tmp_path):
    @asynccontextmanager
    async def open_(*, extra_servings=False):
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
                        ingress.hold[1].set()
                    await host.close()

    return open_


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
        await drive(clock, page.until("document.querySelector('.recipe-calculation-result').textContent.includes('Борошно 500 г')"))
        for amount in ("50,00", "30,00"):
            assert await page.js("(amount) => document.querySelector('.recipe-calculation-result').textContent.includes(amount)",
                                 amount)
        assert await page.js("() => document.querySelector('.recipe-calculation-result').textContent.includes('Лишиться: 200 г')")
        assert await page.js("() => document.querySelector('.recipe-extra-servings').hidden")
        await page.choose(".recipe-calculation-result select", "atb", "Мережа")
        await page.click(".recipe-per-serving")
        assert await page.js("() => document.querySelector('.recipe-calculation-result').textContent.includes('7,50')")
        ingress.hold = asyncio.Event(), asyncio.Event()
        arrived, release = ingress.hold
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
        await drive(clock, page.until("document.querySelector('#recipe-shared-result').textContent.includes('Борошно 500 г')"))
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
