import asyncio
from datetime import timedelta

import pytest

from test_local_cart import cart
from test_recipe_calculation_browser import add_cart_grams, cart_count, enter, open_cart, open_recipes
from test_recipe_pantry import PANTRY, configure, lot, lot_change
from test_store_discovery import body, drive

pytestmark = pytest.mark.browser

MENU = "/recipes/menu-preview"
PREVIEW = "#recipes-list > li:first-child .recipe-menu-preview"
RUN = f"{PREVIEW} button"
RESULT = f"{PREVIEW} .recipe-menu-preview-result"


async def test_menu_preview_reserves_base_and_compares_without_writes(open_recipes, clock):
    async with open_recipes() as (page, ingress, panel, transport, rows):
        await configure(panel, recipe_menu_preview_enabled=True)
        await page.click("#recipes-list > li:first-child button", "Деталі")
        await page.shown("#recipes-list > li:first-child .recipe-calculation")
        assert not await page.js(f"() => document.querySelector({PREVIEW!r}).checkVisibility()")

        await configure(panel, recipe_pantry_lots_enabled=True, recipe_pantry_enabled=False)
        await page.click("#recipe-settings-open")
        await page.shown("#recipe-setting-menu-preview")
        assert await page.js("() => document.querySelector('#recipe-setting-menu-preview').checked")
        await page.click("#recipe-settings-back")
        await page.shown("#recipes-list > li:first-child .recipe-calculation")
        assert not await page.js(f"() => document.querySelector({PREVIEW!r}).checkVisibility()")

        await configure(panel, recipe_pantry_enabled=True)
        initial = await body(panel, "GET", PANTRY)
        await body(panel, "POST", PANTRY + "/confirm", json=lot_change(initial, lot(
            product="борошно", query="борошно", unit="g", acquired="350", cost=350,
            opened="opened", date_kind="best_before", label_date=(clock.today() + timedelta(days=1)).isoformat(),
        )))
        stocked = await body(panel, "GET", PANTRY)
        draft = await cart(panel)
        await page.click("#recipe-settings-open")
        await page.shown("#recipe-setting-menu-preview")
        await page.click("#recipe-settings-back")
        await page.shown(RUN)
        assert ("POST", MENU) not in ingress.requests

        await page.click("#recipes-list > li:first-child .recipe-calculation button", "Розрахувати")
        await drive(clock, page.until(
            "document.querySelector('#recipes-list > li:first-child .recipe-calculation-result').checkVisibility()",
            timeout=8,
        ))
        await page.click(f"{PREVIEW} summary")
        await enter(page, f"{PREVIEW} fieldset .recipe-servings-number", "1")
        assert ("POST", MENU) not in ingress.requests
        assert len(ingress.calculations) == 1
        start = len(ingress.requests)
        network = len(transport.requests)
        await page.focused(RUN)
        await page.key("Enter")
        await drive(clock, page.until(
            f"document.querySelector({RESULT!r}).innerText.includes('зміна чека: +50,00')", timeout=8,
        ))
        await page.focused(RUN)
        text = await page.js(f"() => document.querySelector({RESULT!r}).innerText")
        for label in ("Порції: 1", "Краще спожити до", "використано б 50 г", "лишилося б 0 г",
                      "борошно: 25 г", "Повний чек: 0,00", "Видача:", "Борошно 500 г"):
            assert label in text
        assert await page.js(f"() => document.querySelector({RESULT!r} + ' a').href") == rows[1]["source_url"]
        assert await page.js("() => document.documentElement.scrollWidth <= innerWidth")
        assert [(method, path) for method, path in ingress.requests[start:] if method == "POST"] == [("POST", MENU)]
        assert (MENU, 200, "no-store") in ingress.responses
        assert not any("smachno.in.ua" in url for _, url in transport.requests[network:])
        assert await body(panel, "GET", PANTRY) == stocked
        assert await cart(panel) == draft

        arrived, release = ingress.held_menu_preview = asyncio.Event(), asyncio.Event()
        after = (await page.call("events", after=0))["next"]
        await page.click(RUN)
        await drive(clock, arrived.wait())
        await enter(page, f"{PREVIEW} fieldset .recipe-servings-number", "2")
        await page.until(f"document.querySelector({PREVIEW!r}).innerText.includes('Порції змінено')")
        release.set()
        async with asyncio.timeout(3):
            request_id = None
            finished = False
            while not finished:
                events = await page.call("events", after=after, wait=True)
                after = events["next"]
                for event in events["events"]:
                    if event["type"] == "request" and event["url"].endswith(MENU):
                        request_id = event["id"]
                    if event["type"] in ("requestFinished", "requestFailed") and event["id"] == request_id:
                        finished = True
                        break
        assert not await page.js(f"() => document.querySelector({RESULT!r}).hasChildNodes()")

        await page.click("#recipe-settings-open")
        await page.shown("#recipe-setting-menu-preview:checked")
        await page.click("#recipe-settings-back")
        await page.shown(RUN)
        assert not await page.js(f"() => document.querySelector({RESULT!r}).hasChildNodes()")
        await page.click("#recipe-settings-open")
        await page.shown("#recipe-setting-menu-preview:checked")
        await page.click("#recipe-setting-menu-preview:checked")
        await page.click("#recipe-settings-save")
        await page.until("document.querySelector('#recipe-settings-status').innerText === 'Налаштування збережено.'")
        await page.shown("#recipe-setting-menu-preview:not(:checked)")
        await page.click("#recipe-settings-back")
        await page.shown("#recipe-title")
        await page.shown("#recipes-list > li:first-child > button")
        await page.click("#recipes-list > li:first-child button", "Деталі")
        await page.shown("#recipes-list > li:first-child .recipe-calculation")
        assert not await page.js(f"() => document.querySelector({PREVIEW!r}).checkVisibility()")
        assert ingress.requests.count(("POST", MENU)) == 2


async def test_menu_preview_portions_appear_when_library_finishes_loading(open_recipes):
    async with open_recipes() as (page, ingress, panel, _, _):
        await configure(panel, recipe_menu_preview_enabled=True, recipe_pantry_lots_enabled=True)
        await open_cart(page)
        await add_cart_grams(page, "борошно", "350")
        await cart_count(page, 1)

        arrived, release = ingress.held_library = asyncio.Event(), asyncio.Event()
        await page.call("goto", url=f"{ingress.url}?reload=1#cart")
        await page.until("location.search === '?reload=1'")
        await page.shown("#cart-calculate:not(:disabled)")
        await page.js("() => document.querySelector('#cart-calculate').focus()")
        await page.key("Enter")
        await asyncio.wait_for(arrived.wait(), timeout=3)
        await page.click("#recipe-shared .recipe-menu-preview summary")
        await page.shown("#recipe-shared .recipe-menu-preview details[open]")
        release.set()
        await page.shown("#recipe-shared .recipe-menu-preview details[open] fieldset .recipe-servings-number")
