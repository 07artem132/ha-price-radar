import asyncio
import os
from base64 import b64decode
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

import pytest
from aiohttp import ClientSession, WSMsgType, web
from aiohttp.test_utils import TestServer

from price_radar.app.browser import AbHost, BrowserCallError
from price_radar.app.catalog.food_contracts import FoodEvidence
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.listex import Listex
from price_radar.app.matching import SEARCH_LIMIT
from price_radar.app.panel import create_panel
from price_radar.app.planning import PlanCriteria, PlanInputs, plan
from price_radar.app.providers.base import Offer, ReviewAggregate
from price_radar.app.quantity_offers import PublicQuantityOffer, QuantityTerm
from price_radar.app.recipe_search import SHUBA, RecipeSearchSettings
from price_radar.app.server import (
    ACCOUNT_SYNC, ACCOUNTS, DATABASE, DISCOVERY, HTTP, IMAGES, LOGIN_MANAGER, MATCHING, RECIPE_POLICIES, RECIPE_SEARCH,
    SCHEDULER,
)

import test_silpo as silpo
from test_listex import listex_responses
from test_media import IMAGE, png
from test_product_panel_photos import SOURCE as METRO_IMAGE
from test_plan_api import set_quantity_explanations
from test_planning import _offer, _position, _store
from test_price_collection import METRO, Catalogue, request, wait_for_scan
from test_providers import ROOT, replay_json
from test_recipe_search import NOT_FOUND, QUERY, RESULTS, ROBOTS, SEARCH
from test_silpo_account import serve_silpo
from test_storage import DatabaseProxy
from test_store_discovery import drive

pytestmark = pytest.mark.browser
PREFIX = "/api/hassio_ingress/panel-test"
SETTINGS = "/config/integrations/integration/price_radar"
PRODUCTS = "/products"
CATALOG_QUERY = PRODUCTS + "/catalog/query"
BOOTSTRAP_STATUS = PRODUCTS + "/bootstrap"
PRODUCT_SEARCH = PRODUCTS + "/search"
PRIORITIES = PRODUCTS + "/priorities"
BOOKMARKS = PRODUCTS + "/bookmarks"
CART = PRODUCTS + "/cart"
MILK = "молоко"
ACCOUNT_LIST = "/api/accounts"
LOGIN = ACCOUNT_LIST + "/silpo/login"


class Ingress:
    """Loopback ingress: forward the real panel with a path prefix and its login WebSocket."""

    def __init__(self):
        self.requests = []
        self.responses = []
        self.hold_products = None
        self.held_cart_read = None
        self.held_searches = {}
        self.search_queries = []
        self.catalog_queries = []
        self.priority_writes = []
        self.login_closed = asyncio.Event()
        self.user_id = "a" * 32

    @asynccontextmanager
    async def hold_search(self, query):
        arrived, release = self.held_searches[query] = asyncio.Event(), asyncio.Event()
        try:
            yield arrived, release
        finally:
            self.held_searches.pop(query)
            release.set()

    @asynccontextmanager
    async def hold_cart_read(self):
        arrived, release = self.held_cart_read = asyncio.Event(), asyncio.Event()
        try:
            yield arrived, release
        finally:
            self.held_cart_read = None
            release.set()

    async def forward(self, request):
        if request.path == SETTINGS:
            self.requests.append((request.method, request.path))
            return web.Response(status=204)
        path = request.match_info["path"]
        self.requests.append((request.method, f"/{path}"))
        url = self.upstream.make_url(f"/{path}").with_query(request.query)
        headers = {"X-Ingress-Path": f"/api/hassio_ingress/{request.match_info['panel']}"}
        if self.user_id:
            headers["X-Remote-User-Id"] = self.user_id
        for name in ("Content-Type", "Sec-Fetch-Site", "Origin"):
            if name in request.headers:
                headers[name] = request.headers[name]
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self.websocket(request, url, headers)
        search = None
        if request.method == "POST":
            if path == PRODUCT_SEARCH[1:]:
                query = (await request.json())["query"]
                self.search_queries.append(query)
                search = self.held_searches.get(query)
            elif path == CATALOG_QUERY[1:]:
                self.catalog_queries.append(await request.json())
            elif path == PRIORITIES[1:]:
                self.priority_writes.append(await request.json())
        async with self.session.request(request.method, url, headers=headers, data=await request.read(),
                                        allow_redirects=False) as response:
            result = web.Response(
                status=response.status, body=await response.read(),
                headers={name: response.headers[name] for name in ("Content-Type", "Cache-Control")
                         if name in response.headers},
            )
        self.responses.append((f"/{path}", result.status, result.headers.get("Cache-Control")))
        if path == CATALOG_QUERY[1:] and self.hold_products is not None:
            await self.hold_products.wait()
        if path == "products/cart" and request.method == "GET" and self.held_cart_read is not None:
            arrived, release = self.held_cart_read
            arrived.set()
            await release.wait()
        if search:
            arrived, release = search
            arrived.set()
            await release.wait()
        return result

    async def websocket(self, request, url, headers):
        async def relay(source, target):
            async for message in source:
                if message.type == WSMsgType.TEXT:
                    await target.send_str(message.data)
                elif message.type == WSMsgType.BINARY:
                    await target.send_bytes(message.data)
            if source is client:
                self.login_closed.set()

        async with self.session.ws_connect(url, headers=headers) as upstream:
            client = web.WebSocketResponse()
            await client.prepare(request)
            self.responses.append((LOGIN, 101, None))
            tasks = [asyncio.create_task(relay(client, upstream)), asyncio.create_task(relay(upstream, client))]
            try:
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        return client

    @asynccontextmanager
    async def serve(self, panel):
        proxy = web.Application()
        proxy.router.add_get(SETTINGS, self.forward)
        proxy.router.add_route("*", r"/api/hassio_ingress/{panel:panel-test(?:-other)?}/{path:.*}", self.forward)
        async with TestServer(panel) as self.upstream, ClientSession() as self.session, TestServer(proxy) as server:
            self.url = server.make_url(PREFIX + "/")
            try:
                yield self
            finally:
                if self.hold_products is not None:
                    self.hold_products.set()
                await self.session.close()


class Page:
    def __init__(self, host, block):
        self.host = host
        self.block = block

    async def call(self, op, **kwargs):
        return await self.host.call(op, block=self.block, **kwargs)

    async def js(self, function, *args):
        return (await self.call("eval", function=function, args=args, world="page")).get("value")

    async def until(self, expression, *, timeout=3):
        try:
            async with asyncio.timeout(timeout):
                while True:
                    try:
                        value = await self.js(f"() => ({expression})")
                    except BrowserCallError as error:
                        # ABKit's goto acknowledges the command before the next document commits.
                        if error.kind != "failed" or error.message != "eval: the page navigated away before the function returned":
                            raise
                    else:
                        if value:
                            return value
                    await asyncio.sleep(0.01)
        except TimeoutError:
            pytest.fail(f"Панель не виконала умову: {expression}")

    async def shown(self, selector):
        await self.until(f"document.querySelector({selector!r})?.getClientRects().length")

    async def focused(self, selector):
        await self.until(f"document.activeElement.matches({selector!r})")

    async def key(self, key):
        await self.call("input", events=[{"type": "key", "action": action, "key": key, "code": key}
                                         for action in ("down", "up")])

    async def click(self, selector, text=None):
        point = await self.js("""(selector, text) => {
            const element = [...document.querySelectorAll(selector)].find(e =>
                e.getClientRects().length && !e.disabled && (text === null || e.textContent.trim() === text));
            if (!element) return null;
            const hit = () => {
                const rect = element.getBoundingClientRect();
                const x = rect.left + rect.width / 2, y = rect.top + rect.height / 2;
                return element.contains(document.elementFromPoint(x, y)) ? {x, y} : null;
            };
            const current = hit();
            if (current) return current;
            element.scrollIntoView({block: 'center'});
            return hit();
        }""", selector, text)
        assert point is not None, (selector, text)
        await self.call("input", events=[{"type": "mouse", "action": action, "button": "left", "clicks": 1, **point}
                                         for action in ("down", "up")])

    async def back(self):
        await self.call("nav", go="back")

    async def type_query(self, text):
        await self.shown("#product-search")
        await self.click("#product-query")
        await self.key("End")
        await self.call("input", events=[{"type": "text", "text": text}])

    async def choose(self, selector, value, label):
        await self.shown(selector)
        assert await self.js("""(selector, value, label) => {
            const select = document.querySelector(selector);
            if (!(select instanceof HTMLSelectElement) ||
                !Array.from(select.labels).some(node => {
                    const copy = node.cloneNode(true);
                    copy.querySelector('select')?.remove();
                    return copy.textContent.trim() === label;
                }) ||
                !Array.from(select.options).some(option => option.value === value && !option.disabled)) return false;
            select.value = value;
            select.dispatchEvent(new Event('change', {bubbles: true}));
            return true;
        }""", selector, value, label), (selector, value, label)

    async def search_finished(self, after):
        async with asyncio.timeout(3):
            request_id = None
            while True:
                batch = await self.call("events", after=after, wait=True)
                after = batch["next"]
                for event in batch["events"]:
                    if request_id is None and event["type"] == "request" and urlsplit(event["url"]).path == PREFIX + PRODUCT_SEARCH:
                        request_id = event["id"]
                    if event["type"] in {"requestFinished", "requestFailed"} and event["id"] == request_id:
                        return event["type"]

    async def capture(self, name, width, height, *, slice_="pp1"):
        if directory := os.environ.get("PRICE_RADAR_PANEL_SCREENSHOTS"):
            image = await self.call("capture", format="png")
            assert (image["width"], image["height"]) == (width, height)
            path = Path(directory)
            path.mkdir(parents=True, exist_ok=True)
            (path / f"{slice_}-{name}-{width}x{height}.png").write_bytes(b64decode(image["data"]))


@pytest.fixture
async def open_panel(open_client, clock, abkit_host, tmp_path):
    @asynccontextmanager
    async def open_(dsn, catalog, *, width=1280, silpo_base_url=None, hold_products=False, panel_options=None,
                    api=None, bootstrap=None):
        if api is None:
            extra = {} if silpo_base_url is None else {"silpo_base_url": silpo_base_url}
            api = await open_client(dsn, transport=catalog.transport, panel_port=0,
                                    data_dir=tmp_path, abkit_host=abkit_host, scan_times=("01:00",),
                                    recipe_settings=lambda: RecipeSearchSettings(profiles=(SHUBA,)), **extra)
        app = api.app
        async with asyncio.timeout(15):
            await app[DATABASE].wait_ready()
        roles = ReplayTransport({
            ("POST", "http://supervisor/core/api/price_radar/catalog/access"): HttpResponse(204, b"", {}),
        })
        options = {"catalog_access": CatalogAccess(roles, "test-supervisor-token")}
        if panel_options:
            options.update(panel_options(app))
        panel = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], allowed_peer="127.0.0.1",
                             recipe_search=app[RECIPE_SEARCH], recipe_policies=app[RECIPE_POLICIES],
                             matching=app[MATCHING], discovery=app[DISCOVERY], clock=clock, images=app[IMAGES],
                             listex=Listex(app[HTTP], clock), bootstrap=bootstrap, account_sync=app[ACCOUNT_SYNC],
                             receipt_http=app[HTTP], **options)
        ingress = Ingress()
        if hold_products:
            ingress.hold_products = asyncio.Event()
        async with ingress.serve(panel):
            async with asyncio.timeout(50):
                host = await AbHost.start(abkit_host, tmp_path / "product-panel-browser")
                try:
                    opened = await host.call("open", width=width, height=720)
                    yield api, ingress, Page(host, opened["block"])
                finally:
                    await host.close()

    return open_


async def collect(api, clock, catalog, *, count=1):
    items = [{**catalog.product, "ean": f"48200000000{i:02d}", "title": f"Крупа гречана добірна, зразок {i:02d}",
              "verbose_stock": "in_stock"} for i in range(count)]
    for item in items:
        catalog.responses["GET", f"{ROOT}{METRO}/products/{item['ean']}/"] = replay_json(200, {"product": item})

    async def finish_scan():
        async with asyncio.timeout(15):
            while api.app[SCHEDULER].running:
                await asyncio.sleep(0.02)
                clock.advance(timedelta(seconds=1))

    settings = await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    store, = settings["stores"]
    await finish_scan()
    for start in range(0, count, 13):
        query = f"гречка {start}"
        url = f"{ROOT}{METRO}/products/search/?{urlencode({'q': query})}"
        batch = items[start:start + 13]
        catalog.responses["GET", url] = replay_json(200, {"results": batch})
        result = await drive(clock, request(api, "GET", "/api/search", params={"q": query, "chain": "metro"}))
        assert len(result["offers"]) == len(batch)
        for offer in result["offers"]:
            await request(api, "POST", "/api/watchlist", json={"kind": "product", "product_key": offer["product_key"]})
    clock.advance(timedelta(seconds=1))
    assert await request(api, "POST", "/api/scan") == {"started": True}
    await finish_scan()
    return store, {item["title"] for item in items}


async def test_price_target_forms_preserve_draft_and_switch_live(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=390) as (api, ingress, page):
        await catalog.settings(api)
        last = await wait_for_scan(api, clock=clock, timeout=15)
        watch = await catalog.watch(api, clock)
        await page.call("goto", url=str(ingress.url))
        await page.until("location.hash === '#products'")
        await page.click("#show-more")
        await page.shown("#show-targets")
        await page.click("#show-targets")
        await page.shown("#target-section")
        await page.focused("#target-title")
        await page.until("!document.querySelector('#targets-switch').disabled")
        await page.click("#targets-switch")
        await page.until("document.querySelector('#targets-switch').getAttribute('aria-checked') === 'true'")

        async def enter(selector, text):
            await page.click(selector)
            await page.call("input", events=[{"type": "text", "text": text}])

        async def name_and_limit(name, limit):
            await enter("#targets-editor input[name=name]", name)
            await enter("#targets-editor input[name=threshold]", limit)
            await page.click("#targets-stores input[type=checkbox]")

        await page.click("#targets-new")
        await name_and_limit("Межа за кілограм", "700")
        await page.click("#targets-items select[data-watch]")
        await page.key("ArrowDown")
        await page.key("Enter")
        await page.click("#targets-editor button[type=submit]")
        await page.until("document.querySelector('#targets-list').innerText.includes('Неповно · Межа 700,00 ₴ за кг')")
        catalog.offer(METRO, price=160000, weight=2500)
        clock.advance(timedelta(seconds=5))
        await request(api, "POST", "/api/scan")
        await wait_for_scan(api, last, clock=clock, timeout=15)
        await page.click("#targets-reload")
        await page.until("document.querySelector('#targets-list').innerText.includes('початкову ціну зафіксовано')")
        candidates = await request(api, "GET", "/api/price-targets", params={"projection": "candidates"})
        assert not candidates["candidates"]

        plan = await drive(clock, request(api, "POST", "/api/plan", json={"items": [
            {"product_key": watch["product_key"], "unit": "kg", "amount": 0.375},
        ]}))
        url = ingress.url.with_query(tab="targets", plan_id=plan["plan_id"])
        await page.call("goto", url=str(url))
        await page.until("location.hash === '#targets' && location.search.includes('plan_id=')")
        draft_status = await page.until("document.querySelector('#targets-status').textContent")
        assert draft_status.startswith("Чернетку завантажено"), (draft_status, ingress.responses[-6:])
        await page.shown("#targets-confirm-import")
        assert await page.js("() => document.querySelector('#targets-items input').value") == "0.375"
        await name_and_limit("Фіксований список", "600")
        await page.click("#targets-editor button[type=submit]")
        await page.until("document.querySelector('#targets-editor-status').textContent.includes('Підтвердьте')")
        await page.click("#targets-confirm-import input")
        await page.click("#targets-editor button[type=submit]")
        await page.until("document.querySelector('#targets-list').innerText.includes('Межа 600,00 ₴ за список')")
        await page.click("#targets-switch")
        await page.until("document.querySelector('#targets-list').innerText.match(/Вимкнено · Межа/g)?.length === 2")


async def open_products(page, ingress, count):
    await page.call("goto", url=str(ingress.url))
    # Статичний HTML уже має видимий порожній список, але ще не має обробників навігації.
    await page.until("location.hash === '#products' && !document.querySelector('#product-list').hasAttribute('aria-busy')")
    await page.shown("#product-section")
    await page.until(f"""document.querySelector('[data-route=products]').getAttribute('aria-current') === 'page' &&
        !document.querySelector('#product-list').hasAttribute('aria-busy') &&
        document.querySelector('#product-status').innerText.trim().length &&
        document.querySelectorAll('#product-list > li').length === {count}""")


async def test_storage_reserve_survives_reopening_the_panel_at_320px(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        await collect(api, clock, catalog)
        before = list(catalog.transport.requests)
        for first in (True, False):
            if not first:
                # ABKit підтверджує goto ще до заміни документа. Не натискаємо на стару панель.
                await page.call("goto", url="about:blank")
                await page.until("document.URL === 'about:blank'")
            await open_products(page, ingress, 1)
            await page.click("#catalog-admin > summary")
            await page.until("document.querySelector('#catalog-admin').open")
            await page.until("""!document.querySelector('#catalog-storage fieldset').disabled ||
                /не вдалося|перевірте|хтось|не підтвердив/i.test(document.querySelector('#catalog-admin-status').innerText)""",
                timeout=10)
            assert not await page.js("() => document.querySelector('#catalog-storage fieldset').disabled"), (
                first, [r for r in ingress.responses if '/catalog/' in r[0]],
            )
            await page.click("#catalog-storage > summary")
            await page.shown("#catalog-storage input[name=quota]")
            if first:
                await page.until("document.querySelector('#catalog-storage-note').innerText.includes('до підтвердження')")
                for name, value in (("quota", "1048576"), ("reserve", "32")):
                    await page.click(f"#catalog-storage input[name={name}]")
                    await page.call("input", events=[{"type": "text", "text": value}])
                await page.click("#catalog-storage button[type=submit]")
            await page.until("document.querySelector('#catalog-storage-note').innerText.includes('Запас підтверджено')")
            assert await page.js("""() => {
                const form = document.querySelector('#catalog-storage form');
                return form.elements.quota.value === '1048576' && form.elements.reserve.value === '32' &&
                    document.documentElement.scrollWidth <= innerWidth;
            }""")
        await page.capture("quota", 320, 720, slice_="catalog")


async def test_coverage_periods_distinguish_unknown_days_from_missed_nights(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        await collect(api, clock, catalog)
        before = list(catalog.transport.requests)
        await open_products(page, ingress, 1)
        await page.click("#catalog-admin > summary")
        await page.until("!document.querySelector('#catalog-storage fieldset').disabled")
        await page.click("#catalog-coverage > summary")
        await page.until("document.querySelector('#catalog-coverage-note').innerText.includes('розкладу — 6')")
        await page.choose("#catalog-coverage-days", "30", "Період")
        await page.until("document.querySelector('#catalog-coverage-note').innerText.includes('розкладу — 29')")
        assert await page.js("() => document.querySelector('#catalog-coverage-note').innerText.includes('без запуску — 0')")
        assert await page.js("() => document.documentElement.scrollWidth <= innerWidth")
        assert catalog.transport.requests == before
        await page.js("() => document.getElementById('catalog-coverage').scrollIntoView({block: 'start'})")
        await page.capture("coverage", 320, 720, slice_="catalog")
        assert catalog.transport.requests == before


async def test_product_details_history_and_explicit_compare_at_320px(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    catalog.offer(METRO, price=8500, verbose_stock="in_stock")
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
        await wait_for_scan(api, clock=clock)
        db = api.app[DATABASE]
        now = clock.now()
        offer = Offer("metro", METRO, "store", catalog.ean, "Гречка для порівняння", Decimal(85),
                      "https://example.invalid/product", "in_stock", now, ean=catalog.ean)
        for days, price in ((1_100, 123), *((day, 100) for day in range(40, 130)),
                            (20, 105), (5, 90), (2, 95), (0, 85)):
            seen = now - timedelta(days=days)
            await db.record_observation(replace(offer, price=Decimal(price), seen_at=seen), seen)
        baseline = len(catalog.transport.requests)

        await open_products(page, ingress, 1)
        await page.click("#product-list button", offer.title)
        await page.focused("#product-detail-heading")
        assert catalog.transport.requests[baseline:] == []
        assert ("POST", "/products/compare") not in ingress.requests
        assert ("GET", "/products/history") not in ingress.requests

        await page.click("#product-history-toggle", "Історія ціни")
        await page.until("document.querySelectorAll('#product-history tbody tr').length === 3")
        await page.focused("#product-history-toggle")
        assert await page.js("""() => {
            const section = document.querySelector('#product-history');
            const table = section.querySelector('table');
            return table.caption.textContent.includes('14') &&
              /прогалин/i.test(section.innerText) &&
              table.innerText.includes('₴') && !table.innerText.includes('105,00');
        }""")
        await page.choose("#product-history-days", "30", "Період")
        await page.until("document.querySelectorAll('#product-history tbody tr').length === 4")
        assert await page.js("() => document.querySelector('#product-history table').innerText.includes('105,00')")
        await page.choose("#product-history-days", "all", "Період")
        await page.until("document.querySelectorAll('#product-history tbody tr').length === 90")
        assert await page.js("""() => {
            const section = document.querySelector('#product-history');
            return section.querySelector('table').innerText.includes('123,00') &&
              section.innerText.includes('без обмеження строку');
        }""")
        await page.click("#product-history button", "Наступна сторінка")
        await page.until("document.querySelectorAll('#product-history tbody tr').length === 5")
        assert await page.js("() => document.querySelector('#product-history table').innerText.includes('85,00')")
        await page.click("#product-history button", "Попередня сторінка")
        await page.until("document.querySelector('#product-history table').innerText.includes('123,00')")
        assert catalog.transport.requests[baseline:] == []

        await page.click("#product-compare-button", "Порівняти в магазинах")
        await drive(clock, page.until("""document.querySelector('#product-compare-results')?.innerText
            .includes('Вибраний товар')"""))
        await page.focused("#product-compare-button")
        assert catalog.detail_route(METRO) in catalog.transport.requests[baseline:]
        assert ingress.requests.count(("POST", "/products/compare")) == 1
        assert await page.js("() => document.documentElement.scrollWidth === innerWidth")
        await page.capture("history-compare", 320, 720, slice_="pp4")
        await page.back()
        await page.focused("#product-list button")
        assert not await page.js("() => document.querySelector('#product-history')?.getClientRects().length")


async def test_saved_plan_keyboard_explanation_and_live_switch(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        now = clock.now()
        store = _store("silpo")
        offer = _offer(store, "20", qty=10, public_quantity=PublicQuantityOffer(
            "Купуєте дві одиниці, третя така сама безплатно",
            (QuantityTerm("two_plus_one", "piece", now + timedelta(hours=1)),),
        ))
        offer = replace(offer, offer=replace(offer.offer, seen_at=now))
        payload = plan(PlanInputs(now, (_position(offer, amount="5"),), (store,)), PlanCriteria())
        pid = uuid4()
        await api.app[DATABASE].save_plan(pid, {**payload, "plan_id": str(pid)}, now)
        await set_quantity_explanations(api, True)
        calls = list(catalog.transport.requests)

        await open_products(page, ingress, 0)
        await page.until("document.querySelector('#product-status').textContent.length > 0")
        await page.click("#show-more")
        await page.shown("#show-plans")
        await page.click("#show-plans")
        await page.shown("#plan-id")
        assert await page.js("() => document.documentElement.scrollWidth === innerWidth")
        await page.click("#plan-id")
        await page.call("input", events=[{"type": "text", "text": str(pid)}])
        await page.key("Enter")
        await page.focused("#plan-result h3")
        await page.key("Tab")
        await page.focused(".plan-conditions summary")
        await page.key("Enter")
        await page.until("document.querySelector('.plan-conditions[open]')?.innerText.includes('Повних комплектів: 1; поза ними: 2')")
        total = await page.js("() => document.querySelector('#plan-result h3').textContent")
        path = f"/api/plans/{pid}"
        assert (path, 200, "no-store") in ingress.responses
        async with ClientSession() as session:
            response = await session.get(ingress.upstream.make_url(path), headers={
                "X-Ingress-Path": PREFIX, "Sec-Fetch-Site": "cross-site",
            })
            assert response.status == 403

        before = ingress.responses.count((path, 200, "no-store"))
        await set_quantity_explanations(api, False)
        async with asyncio.timeout(8):
            while ingress.responses.count((path, 200, "no-store")) == before:
                await asyncio.sleep(0.02)
        await page.until("!document.querySelector('.plan-conditions')")
        assert await page.js("() => document.querySelector('#plan-result h3').textContent") == total

        await page.click("#plan-id")
        unknown = uuid4()
        await page.js("() => document.querySelector('#plan-id').select()")
        await page.call("input", events=[{"type": "text", "text": str(unknown)}])
        await page.key("Enter")
        await page.until("document.querySelector('#plan-status').textContent.includes('План не знайдено')")
        assert (f"/api/plans/{unknown}", 404, "no-store") in ingress.responses
        assert catalog.transport.requests == calls


@pytest.mark.parametrize("width", [320, 1280])
async def test_products_start_with_only_ready_routes_and_fit_viewport(open_panel, postgres_dsn, clock, width):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        store, titles = await collect(api, clock, catalog)
        title, = titles
        collected = list(catalog.transport.requests)
        await open_products(page, ingress, 1)
        assert ingress.requests.count(("POST", CATALOG_QUERY)) == 1
        assert all((method, path) == ("POST", CATALOG_QUERY) or
                   method == "GET" and (path in {"/", CART, PRIORITIES, BOOTSTRAP_STATUS} or
                                        path.startswith(PRODUCTS + "/photo/")
                                        or path.endswith((".js", ".css")))
                   for method, path in ingress.requests)
        assert (CATALOG_QUERY, 200, "private, no-store") in ingress.responses
        assert await page.js("() => document.baseURI") == str(ingress.url)
        assert await page.js("() => document.querySelector('[data-route=products]').getAttribute('aria-current')") == "page"
        assert await page.js("""() => [...document.querySelectorAll('nav :is(button, a):not(#show-cart)')]
            .filter(e => e.getClientRects().length).map(e => e.textContent.trim())""") == ["Товари", "Збережене", "Рецепти"]
        assert await page.js("() => document.querySelector('header #show-more').textContent.trim()") == "Ще"
        assert await page.js("""() => !document.querySelector('#product-more').getClientRects().length &&
            document.querySelector('#product-section').innerText.includes('Не повний каталог')""")
        await page.capture("list", width, 720)
        assert await page.js("""(width, title, store) => {
            const row = document.querySelector('#product-list li');
            const controls = ['[data-route=products]', '#show-recipes', '#show-more']
                .map(selector => document.querySelector(selector).getBoundingClientRect());
            if (!controls.every(r => r.width >= 44 && r.height >= 44 && r.left >= 0 && r.right <= width)) return false;
            const [products, recipes, more] = controls;
            if (more.top < 0 || more.bottom > innerHeight) return false;
            if (width === 320) {
                const [local, network] = [...document.querySelectorAll('#product-search button')]
                    .map(button => button.getBoundingClientRect());
                if (local.top !== network.top || local.width < 100 || network.width < 100) return false;
            }
            if (width === 320 ? !([products, recipes].every(r => r.bottom <= innerHeight && r.top >= innerHeight - 100) &&
                products.right <= recipes.left) :
                !(products.bottom <= recipes.top && recipes.right <= row.getBoundingClientRect().left)) return false;
            const walker = document.createTreeWalker(row, NodeFilter.SHOW_TEXT);
            let price;
            for (let text; (text = walker.nextNode());) {
                if (!text.data.includes('₴')) continue;
                if (!text.data.includes('109')) continue;
                const range = document.createRange();
                range.selectNodeContents(text);
                price = range.getBoundingClientRect();
                break;
            }
            return innerWidth === width && document.documentElement.scrollWidth === width &&
                row.querySelector('button').textContent.trim() === title && row.innerText.includes(store) &&
                /1[\\s\\u00a0\\u202f]*000\\s*г|1\\s*кг/.test(row.innerText) &&
                /в наявності/i.test(row.innerText) && !!row.querySelector('time[datetime]')?.innerText &&
                price?.width > 0 && price.left >= 0 && price.right <= width &&
                (width !== 320 || price.bottom <= controls[0].top) &&
                !!document.elementFromPoint(price.x + price.width / 2, price.y + price.height / 2)?.closest('#product-list');
        }""", width, title, store["name"]), await page.js("""() => {
            const row = document.querySelector('#product-list li');
            return [row.innerText, row.getBoundingClientRect().toJSON(), document.documentElement.scrollWidth];
        }""")
        await page.click("#product-list li button")
        await page.focused("#product-detail-heading")
        assert await page.js("""(title, store) => {
            const details = document.querySelector('#product-details');
            return document.activeElement.textContent.trim() === title && details.innerText.includes(store) &&
                !!details.querySelector('time[datetime]') && details.innerText.includes('₴');
        }""", title, store["name"])
        await page.capture("details", width, 720)
        assert catalog.transport.requests == collected


async def test_details_restore_page_scroll_and_focus_through_both_back_actions(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        _, titles = await collect(api, clock, catalog, count=26)
        collected = list(catalog.transport.requests)
        await open_products(page, ingress, 24)
        await page.click("#product-filter-toggle")
        await page.choose("#product-stock", "in_stock", "Наявність")
        await page.until("!document.querySelector('#product-list').hasAttribute('aria-busy')")
        await page.click("#product-more")
        await page.until("document.querySelectorAll('#product-list li').length === 26")
        assert set(await page.js("() => Array.from(document.querySelectorAll('#product-list li button'), b => b.textContent.trim())")) == titles
        target = "#product-list li:nth-child(25) button"
        title = await page.js("selector => document.querySelector(selector).textContent.trim()", target)
        for width, go_back in ((320, lambda: page.click("#product-back")), (1280, page.back)):
            await page.call("viewport", width=width, height=600)
            await page.until(f"innerWidth === {width}")
            # Real browser scrolling, not restoration by the test: capture the position before opening.
            scroll = await page.js("""selector => {
                document.querySelector(selector).scrollIntoView({block: 'center'});
                return scrollY;
            }""", target)
            assert scroll > 0
            await page.click(target)
            await page.focused("#product-detail-heading")
            assert await page.js("() => document.activeElement.textContent.trim()") == title
            assert await page.js("""width => {
                const details = document.querySelector('#product-details').getBoundingClientRect();
                const list = document.querySelector('#product-list').getBoundingClientRect();
                return details.width > 0 && details.right <= innerWidth &&
                    (width === 320 ? list.width === 0 : list.width > 0 && list.right <= details.left);
            }""", width)
            await go_back()
            await page.focused(target)
            assert await page.js("() => document.activeElement.textContent.trim()") == title
            await page.until(f"Math.abs(scrollY - {scroll}) <= 2")
            assert await page.js("() => document.querySelectorAll('#product-list li').length") == 26
        await page.click(target)
        await page.focused("#product-detail-heading")
        await page.call("viewport", width=320, height=600)
        await page.until("innerWidth === 320")
        assert await page.js("() => document.activeElement.textContent.trim()") == title
        assert catalog.transport.requests == collected
        # Stop refreshing this row in the next scheduled scan without removing its observation.
        watch, = [watch for watch in await request(api, "GET", "/api/watchlist") if watch["best"]["title"] == title]
        await request(api, "DELETE", f"/api/watchlist/{watch['id']}", status=204)
        clock.advance(timedelta(hours=24, minutes=5))
        await page.back()
        await page.focused("#product-heading")
        assert await page.js("""title => !document.querySelector('#product-list').innerText.includes(title) &&
            [...document.querySelectorAll('#product-section [role=status]')].some(node =>
                node.getClientRects().length && /попередн|зник|неактуаль|не актуаль/i.test(node.textContent))""", title)


async def test_more_keyboard_back_and_existing_account_recipe_settings_actions(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    catalog.responses.update({ROBOTS: NOT_FOUND, SEARCH: RESULTS})
    async with serve_silpo() as (shop, base), open_panel(postgres_dsn, catalog, silpo_base_url=base) as (
        api, ingress, page,
    ):
        shop.authorize_with_click = True
        metadata = ("GET", base + "/.well-known/oauth-authorization-server")
        registration = ("POST", base + "/register")
        catalog.responses[metadata] = replay_json(200, {"issuer": base, "authorization_endpoint": base + "/authorize",
                                                       "token_endpoint": base + "/token", "registration_endpoint": base + "/register"})
        catalog.responses[registration] = replay_json(201, {"client_id": "local-browser-fixture"})
        await collect(api, clock, catalog)
        collected = len(catalog.transport.requests)
        await open_products(page, ingress, 1)
        history_length = await page.js("() => history.length")
        for _ in range(10):
            await page.key("Tab")
            if await page.js("() => document.activeElement.id === 'show-more'"):
                break
        await page.focused("#show-more")
        assert await page.js("""() => {
            const e = document.activeElement, style = getComputedStyle(e);
            return e.matches(':focus-visible') && (parseFloat(style.outlineWidth) > 0 || style.boxShadow !== 'none');
        }""")
        await page.key("Enter")
        await page.shown("#show-accounts")
        await page.key("Escape")
        await page.focused("#show-more")
        assert await page.js("() => !document.querySelector('#show-accounts').getClientRects().length && document.activeElement.getAttribute('aria-expanded') === 'false'")
        assert await page.js("() => history.length") == history_length
        assert not any(path.startswith(("/recipes", ACCOUNT_LIST)) for _, path in ingress.requests)

        await page.key("Enter")
        await page.click("#show-accounts")
        await page.until("Array.from(document.querySelectorAll('#accounts button')).some(b => b.textContent === 'Увійти' && !b.disabled)")
        assert not any(path.startswith("/recipes") or path == LOGIN for _, path in ingress.requests)
        await page.click("#accounts button", "Увійти")
        await page.shown("#browser")
        await drive(clock, page.until("document.querySelector('#status').textContent === ''"))
        assert (LOGIN, 101, None) in ingress.responses
        assert shop.authorization and not shop.tokens
        assert catalog.transport.requests[collected:] == [metadata, registration]
        await page.click("#screen")
        await page.focused("#keyboard")
        await page.back()
        await page.shown("#product-section")
        await page.until("document.activeElement.id !== 'keyboard' && !document.querySelector('#browser').getClientRects().length")
        async with asyncio.timeout(3):
            await ingress.login_closed.wait()
        assert not shop.tokens

        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        source = '#recipe-search input[value="shuba.life"]'
        await page.shown(source)
        await page.js("""selector => {
            const checkbox = document.querySelector(selector);
            if (!checkbox.checked) checkbox.click();
        }""", source)
        await page.until(f"document.querySelector({source!r}).checked")
        await page.js("() => document.querySelector('#recipe-query').focus()")
        await page.call("input", events=[{"type": "text", "text": QUERY}])
        await page.until(f"document.querySelector('#recipe-query').value === {QUERY!r}")
        assert catalog.transport.requests[collected:] == [metadata, registration]
        await page.key("Enter")
        await drive(clock, page.until("document.querySelector('#recipe-results a')?.textContent === '<Test>'"))
        await page.back()
        await page.shown("#product-section")
        assert catalog.transport.requests[collected:] == [metadata, registration, ROBOTS, SEARCH]
        await page.click("#show-more")
        await page.shown(f'a[href="{SETTINGS}"]')
        await page.click(f'a[href="{SETTINGS}"]')
        async with asyncio.timeout(3):
            after = 0
            while ("GET", SETTINGS) not in ingress.requests:
                batch = await page.call("events", after=after, wait=True)
                if any(event["type"] == "newWindow" and urlsplit(event["url"]).path == SETTINGS
                       for event in batch["events"]):
                    break
                after = batch["next"]

        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        policy = (await request(api, "GET", "/api/settings"))["policy"]
        await request(api, "POST", "/api/settings", json={"policy": {
            "schema_version": 1, "revision": policy["revision"], "values": {"products_enabled": False},
        }})
        await page.back()
        await page.until("!document.querySelector('[data-route=products]').getClientRects().length")
        assert not await page.js("() => document.querySelector('#product-section').getClientRects().length")
        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        await page.click("#show-more")
        await page.shown(f'a[href="{SETTINGS}"]')
        await page.click("#show-accounts")
        await page.shown("#account-section #accounts button")
        policy = (await request(api, "GET", "/api/settings"))["policy"]
        await request(api, "POST", "/api/settings", json={"policy": {
            "schema_version": 1, "revision": policy["revision"], "values": {"products_enabled": True},
        }})
        await page.call("goto", url=str(ingress.url))
        await page.until("document.querySelector('#product-section')?.getClientRects().length && document.querySelectorAll('#product-list li').length === 1")
        assert catalog.transport.requests[collected:] == [metadata, registration, ROBOTS, SEARCH]


async def test_late_product_read_cannot_replace_recipes(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, hold_products=True) as (api, ingress, page):
        await collect(api, clock, catalog)
        collected = list(catalog.transport.requests)
        await page.call("goto", url=str(ingress.url))
        await page.shown("#show-recipes")
        async with asyncio.timeout(3):
            while not any(path == CATALOG_QUERY and status == 200 for path, status, _ in ingress.responses):
                await asyncio.sleep(0.01)
        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        # Set the focus to preserve without racing the layout of the saved recipes above it.
        await page.js("() => document.getElementById('recipe-query').focus()")
        await page.focused("#recipe-query")
        ingress.hold_products.set()
        async with asyncio.timeout(3):
            after, product_request = 0, None
            while True:
                batch = await page.call("events", after=after, wait=True)
                after = batch["next"]
                for event in batch["events"]:
                    if event["type"] == "request" and urlsplit(event["url"]).path == PREFIX + CATALOG_QUERY:
                        product_request = event["id"]
                    if event["type"] in {"requestFinished", "requestFailed"} and event["id"] == product_request:
                        break
                else:
                    continue
                break
        assert await page.js("""() => document.activeElement.id === 'recipe-query' &&
            !document.querySelector('#product-section').getClientRects().length""")
        assert not any(path.startswith(ACCOUNT_LIST) for _, path in ingress.requests)
        assert catalog.transport.requests == collected
        await page.back()
        await page.until("document.querySelector('#product-section').getClientRects().length && document.querySelectorAll('#product-list li').length === 1")


async def test_local_failure_retries_to_distinct_empty_coverage(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        async with open_panel(proxy.dsn, catalog) as (api, ingress, page):
            await proxy.disconnect()
            await page.call("goto", url=str(ingress.url))
            await page.shown("#product-retry")
            assert (CATALOG_QUERY, 503, "private, no-store") in ingress.responses
            assert not catalog.transport.requests
            proxy.available = True
            async with asyncio.timeout(15):
                await drive(clock, api.app[DATABASE].wait_ready())
            await page.click("#product-retry")
            await page.shown(f'#product-section a[href="{SETTINGS}"]')
            assert (CATALOG_QUERY, 200, "private, no-store") in ingress.responses
            assert not catalog.transport.requests
            await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
            await page.call("nav", go="reload")
            await page.until(
                "document.querySelector('#product-section')?.innerText.includes('Не повний каталог') && "
                "/немає.*актуаль|свіж|відомих/i.test(document.querySelector('#product-status[role=status]')?.innerText)",
                timeout=8,
            )
            assert not await page.js(f"() => document.querySelector('#product-section a[href=\"{SETTINGS}\"]')?.getClientRects().length")


def zakaz_search(store, query):
    return "GET", f"{ROOT}{store}/products/search/?{urlencode({'q': query})}"


def silpo_search(query):
    return silpo.search_route(silpo.LOCAL, query, SEARCH_LIMIT)


def milk_catalogue():
    catalog = Catalogue()
    catalog.responses.update({**silpo.catalog(), silpo.control(silpo.LOCAL): silpo.catalog_ready(silpo.LOCAL)})
    return catalog


async def select_search_stores(api, clock, catalog, chains):
    settings = await drive(clock, catalog.settings(api, chains=chains))
    await wait_for_scan(api, clock=clock, timeout=15)
    assert {store["chain"] for store in settings["stores"]} == set(chains)
    return {store["chain"]: store for store in settings["stores"]}


def milk_rows():
    rows = silpo.fixture("search-milk")["items"]
    rows[0].pop("stock")
    return rows


async def result_titles(page):
    return await page.js("""() => [...document.querySelectorAll('#product-list li button')]
        .map(button => button.textContent.trim())""")


@pytest.mark.parametrize("width", [320, 1280])
async def test_explicit_milk_search_distinguishes_store_outcomes_and_restores_view(open_panel, postgres_dsn, clock, width):
    catalog = milk_catalogue()
    milk = milk_rows()[0]
    milk["icon"] = IMAGE.rsplit("/", 1)[1]
    milk.update(guestProductRating=4.8, guestProductRatingCount=176)
    items = [milk, *({**milk, "externalProductId": 990000 + i, "stock": 2, "icon": None,
                      "title": f"Молоко фасоване 900 г, зразок {i:02d}"} for i in range(1, 13))]
    titles = {item["title"] for item in items}
    catalog.responses[silpo_search(MILK)] = replay_json(200, {"items": items})
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["metro", "megamarket", "silpo"])
        empty = zakaz_search(stores["metro"]["store_id"], MILK)
        failed = zakaz_search(stores["megamarket"]["store_id"], MILK)
        image_request = "GET", IMAGE
        catalog.responses.update({empty: replay_json(200, {"results": []}),
                                  failed: HttpResponse(400, b"", {}),
                                  image_request: HttpResponse(404, b"", {})})
        baseline = len(catalog.transport.requests)
        await open_products(page, ingress, 0)
        await page.until("/немає.*актуаль/i.test(document.querySelector('#product-status')?.innerText)")
        await page.type_query(MILK)
        assert await page.js("() => document.querySelector('#product-query').value") == MILK
        assert not ingress.search_queries
        assert catalog.transport.requests[baseline:] == []

        await page.click("#product-search-submit")
        await drive(clock, page.until("""!document.querySelector('#product-list').hasAttribute('aria-busy') &&
            (document.querySelector('#product-return-local').getClientRects().length ||
             /не вдалося виконати/i.test(document.querySelector('#product-status').innerText))""", timeout=8))
        assert set(await result_titles(page)) == titles, (await visible_search_state(page), ingress.responses)
        assert await page.js("""() => {
            const rating = document.querySelector('#product-list .product-rating')?.innerText;
            return rating?.includes('4,8 / 5') && rating.includes('176') && rating.includes('Сільпо');
        }""")
        assert await page.js("""title => [...document.querySelectorAll('#product-list li')].some(row =>
            row.innerText.includes(title) && /наявність не підтверджено/i.test(row.innerText) &&
            row.innerText.includes('₴') && row.querySelector('time[datetime]')?.innerText)""", milk["title"])
        assert await page.js("""(empty, failed) => {
            const rows = [...document.querySelectorAll('#product-stores li')];
            const status = (name, pattern) => rows.some(row =>
                row.getClientRects().length && row.innerText.includes(name) && pattern.test(row.innerText));
            return status(empty, /не знайден|немає збіг|без збіг|0\\s+збіг/i) &&
                status(failed, /збій|помилк|недоступ|не вдалося|пауз/i);
        }""", stores["metro"]["name"], stores["megamarket"]["name"])
        assert await page.js("""() => /не повний каталог/i.test(document.querySelector('#product-section').innerText) &&
            /не всі|частин/i.test(document.querySelector('#product-warning').innerText) &&
            !document.querySelector('#account-section').getClientRects().length""")
        await page.shown("#product-return-local")
        assert await page.js("() => document.documentElement.scrollWidth === innerWidth")
        assert ingress.search_queries == [MILK]
        expected = Counter([silpo_search(MILK), empty, failed])
        assert Counter(catalog.transport.requests[baseline:]) == expected
        await page.capture("search", width, 720, slice_="pp2")

        await page.until("document.querySelector('#product-list img')?.complete")
        assert await page.js("""() => {
            const image = document.querySelector('#product-list img');
            return !image.naturalWidth && image.getBoundingClientRect().height <= 1;
        }""")
        await page.click("#product-list li button", milk["title"])
        await page.focused("#product-detail-heading")
        assert await page.js("() => document.activeElement.textContent.trim()") == milk["title"]
        assert Counter(catalog.transport.requests[baseline:]) == expected
        photo = await page.js("""() => {
            const image = document.querySelector('#product-list img');
            return image?.loading === 'lazy' && new URL(image.src).origin === location.origin
                ? new URL(image.src).pathname : null;
        }""")
        assert photo is not None and photo.startswith(PREFIX + PRODUCTS + "/photo/")
        photo = photo.removeprefix(PREFIX)
        await page.click("#product-details button", "Завантажити фото")
        await drive(clock, page.until("""/фото недоступне/i.test(document.querySelector('#product-details').innerText)"""))
        assert await page.js("""title => document.querySelector('#product-detail-heading').innerText === title &&
            document.querySelector('#product-details').innerText.includes('₴') &&
            !document.querySelector('#product-details img')""", milk["title"])
        assert ingress.requests.count(("POST", photo)) == 1
        expected[image_request] += 1
        assert Counter(catalog.transport.requests[baseline:]) == expected
        catalog.responses[image_request] = png("red")

        await page.click("#product-details button", "Завантажити фото")
        await drive(clock, page.until("""document.querySelector('#product-details img')?.complete ||
            (document.querySelector('#product-details button[aria-disabled]') === null &&
             /фото недоступне/i.test(document.querySelector('#product-details').innerText))""", timeout=8))
        assert ingress.requests.count(("POST", photo)) == 2
        assert (photo, 200, "no-store") in ingress.responses, catalog.transport.requests[baseline:]
        assert await page.js("""title => {
            const image = document.querySelector('#product-details img');
            return image?.alt === title && image.getClientRects().length && image.naturalWidth > 0;
        }""", milk["title"])
        expected[image_request] += 1
        await page.capture("details-photo", width, 720, slice_="pp2")
        await page.click("#product-back")
        await page.until("document.activeElement.closest('#product-list') && "
                         f"document.activeElement.textContent.trim() === {milk['title']!r}")
        await page.until("document.querySelector('#product-list img')?.naturalWidth > 0")

        target = "#product-list li:last-child button"
        scroll = await page.js("""selector => {
            document.querySelector(selector).scrollIntoView({block: 'center'});
            return scrollY;
        }""", target)
        assert scroll > 0
        await page.click(target)
        await page.focused("#product-detail-heading")
        detail = await page.js("() => document.activeElement.textContent.trim()")
        assert detail in titles - {milk["title"]}
        assert not await page.js("""() => [...document.querySelectorAll('#product-details button, #product-details img')]
            .some(node => node.getClientRects().length && (node.matches('img') || /завантажити фото/i.test(node.innerText)))""")
        await page.back()
        await page.focused(target)
        await page.until(f"Math.abs(scrollY - {scroll}) <= 2")
        assert await page.js("() => document.activeElement.textContent.trim()") == detail
        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        await page.back()
        await page.focused("#show-recipes")
        await page.until(f"Math.abs(scrollY - {scroll}) <= 2")
        assert set(await result_titles(page)) == titles
        assert await page.js("""query => document.querySelector('#product-query').value === query &&
            !decodeURIComponent(location.href).includes(query) &&
            !JSON.stringify(history.state).includes(query)""", MILK)
        assert ingress.search_queries == [MILK]
        assert Counter(catalog.transport.requests[baseline:]) == expected

        local_reads = ingress.requests.count(("POST", CATALOG_QUERY))
        await page.call("nav", go="reload")
        await page.until("""document.querySelector('#product-section')?.getClientRects().length &&
            document.querySelector('#product-query')?.value === '' &&
            !document.querySelector('#product-list li') &&
            !document.querySelector('#product-return-local')?.getClientRects().length &&
            /немає.*актуаль/i.test(document.querySelector('#product-status')?.innerText)""")
        assert ingress.requests.count(("POST", CATALOG_QUERY)) > local_reads
        assert ingress.search_queries == [MILK]
        assert Counter(catalog.transport.requests[baseline:]) == expected


async def visible_search_state(page):
    return await page.js("""() => [
        document.activeElement.id,
        ...['#product-list', '#product-status', '#product-warning', '#product-stores'].map(selector => {
            const node = document.querySelector(selector);
            return node?.getClientRects().length ? node.innerText : null;
        }),
    ]""")


@pytest.mark.parametrize("superseded_by", ["editing", "submit", "section"])
async def test_late_product_search_cannot_replace_current_view(open_panel, postgres_dsn, clock, superseded_by):
    catalog = milk_catalogue()
    original, late, current = milk_rows()
    late_query = MILK + " прострочене"
    current_suffix = " інше"
    current_query = late_query + current_suffix
    catalog.responses.update({
        silpo_search(MILK): replay_json(200, {"items": [original]}),
        silpo_search(late_query): replay_json(200, {"items": [late]}),
        silpo_search(current_query): replay_json(200, {"items": [current]}),
    })
    async with open_panel(postgres_dsn, catalog) as (api, ingress, page):
        await select_search_stores(api, clock, catalog, ["silpo"])
        baseline = len(catalog.transport.requests)
        await open_products(page, ingress, 0)
        await page.until("/немає.*актуаль/i.test(document.querySelector('#product-status')?.innerText)")
        await page.type_query(MILK)
        await page.click("#product-search-submit")
        await drive(clock, page.until("document.querySelectorAll('#product-list li button').length === 1", timeout=8))
        assert await result_titles(page) == [original["title"]]

        after = (await page.call("events", after=0))["next"]
        async with ingress.hold_search(late_query) as (arrived, release):
            await page.type_query(" прострочене")
            await page.click("#product-search-submit")
            async with asyncio.timeout(3):
                await drive(clock, arrived.wait())
            if superseded_by == "section":
                await page.click("#show-recipes")
                await page.shown("#recipe-search")
                await page.js("() => document.querySelector('#recipe-query').focus()")
            else:
                await page.type_query(current_suffix)
                if superseded_by == "submit":
                    await page.click("#product-search-submit")
                    await drive(clock, page.until(
                        f"document.querySelector('#product-list li button')?.textContent.trim() === {current['title']!r}"
                    ))
                else:
                    assert await page.search_finished(after) == "requestFailed"
                assert await page.js("() => document.querySelector('#product-query').value") == current_query
            view = await visible_search_state(page)
            release.set()
            await page.search_finished(after)
            assert await visible_search_state(page) == view

        if superseded_by == "section":
            await page.focused("#recipe-query")
            assert not await page.js("() => document.querySelector('#product-section').getClientRects().length")
            await page.back()
            await page.shown("#product-section")
            assert await result_titles(page) == [original["title"]]
        elif superseded_by == "submit":
            assert await result_titles(page) == [current["title"]]
        else:
            await page.focused("#product-query")
            assert late["title"] not in await result_titles(page)

        queries = [MILK, late_query] + ([current_query] if superseded_by == "submit" else [])
        assert ingress.search_queries == queries
        assert catalog.transport.requests[baseline:] == [silpo_search(query) for query in queries]
        if superseded_by == "submit":
            await page.click("#product-return-local")
            await page.until("!document.querySelector('#product-list li') && "
                             "/немає.*актуаль/i.test(document.querySelector('#product-status')?.innerText)")
            assert catalog.transport.requests[baseline:] == [silpo_search(query) for query in queries]


@pytest.mark.parametrize("width", [320, 1280])
async def test_catalog_attribute_filter_keyboard_and_explicit_network(open_panel, postgres_dsn, clock, width):
    catalog = milk_catalogue()
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["silpo"])
        db, now = api.app[DATABASE], clock.now()
        titles = ["Сир Вершина молодий 200 г", "Сир Вершина витриманий 250 г"]
        for sku, title, days, price, weight in zip(
            ("451800", "451801"), titles, (0, 60), (50, 100), (200, 250), strict=True,
        ):
            offer = replace(
                local_offer(stores["silpo"], sku, title, now, price=price,
                            category="vytrymani-parmezan-gauda-chedder-inshi-5011"),
                sale_kind="packaged", size_value=Decimal(weight), size_unit="g",
                unit_price=Decimal(price * 1000) / Decimal(weight), unit_price_unit="kg",
                food_evidence=(FoodEvidence("cheese_aging_days", days, f"{days} днів", "label", "photo/front"),),
            )
            await db.record_observation(offer, now)
        network_query = "Вершина"
        catalog.responses[silpo_search(network_query)] = replay_json(200, {"items": []})
        baseline = len(catalog.transport.requests)

        await page.call("goto", url=str(ingress.url))
        await wait_for_titles(page, titles)
        if width == 320:
            await page.click("#product-filter-toggle")
        await page.choose("#product-category", "hard_cheese", "Категорія")
        days = "#product-attributes fieldset:has(input[type=number])"
        await page.until(f"""Array.from(document.querySelectorAll('{days}'))
            .some(f => /визріван|витрим/iu.test(f.querySelector('legend').innerText))""")
        selector = await page.js("""() => Array.from(document.querySelectorAll('#product-attributes fieldset'))
            .map((f, n) => [f, n + 1])
            .filter(([f]) => /визріван|витрим/iu.test(f.querySelector('legend').innerText))
            .map(([, n]) => `#product-attributes li:nth-child(${n}) input[type=number]`)[0]""")
        await page.click(selector)
        await page.call("input", events=[{"type": "text", "text": "0"}])
        await page.key("Tab")
        await wait_for_titles(page, [titles[0]])
        assert ingress.catalog_queries[-1]["filters"] == [{"key": "cheese_aging_days", "op": "eq", "value": "0"}]
        after_attribute = len(ingress.catalog_queries)
        await page.type_query(network_query)
        await page.key("Enter")
        await page.until("!document.querySelector('#product-list').hasAttribute('aria-busy')")
        await wait_for_titles(page, [titles[0]])
        assert len(ingress.catalog_queries) > after_attribute
        assert ingress.catalog_queries[-1]["mode"] == "search"
        assert not ingress.search_queries and catalog.transport.requests[baseline:] == []

        target = "#product-list .product-variant h3 button"
        await page.js("selector => document.querySelector(selector).focus()", target)
        await page.key("Enter")
        await page.focused("#product-detail-heading")
        assert await page.js("""() => {
            const text = document.querySelector('#product-details').innerText;
            return text.includes('50,00') && text.includes('250,00') && text.includes('/ кг') &&
                document.documentElement.scrollWidth === innerWidth;
        }""")
        await page.back()
        await page.focused(target)
        assert await page.js("selector => document.querySelector(selector).value", selector) == "0"
        await page.capture("local-filters-keyboard", width, 720, slice_="catalog")
        await page.click("#product-search-submit")
        await drive(clock, page.shown("#product-return-local"))
        assert ingress.search_queries == [network_query]
        assert catalog.transport.requests[baseline:] == [silpo_search(network_query), silpo.control(silpo.LOCAL)]
        await page.click("#product-return-local")
        await wait_for_titles(page, [titles[0]])


@pytest.mark.parametrize("change", ["offer", "clock"])
async def test_catalog_cursor_conflict_replaces_old_page_under_same_query(open_panel, postgres_dsn, clock, change):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["metro"])
        db, now = api.app[DATABASE], clock.now()
        for index in range(25):
            observed = now - timedelta(hours=23, minutes=45) if index == 24 else now
            offer = local_offer(stores["metro"], f"tea-{index:02d}", f"Чай добірний {index:02d}", observed)
            await db.record_observation(offer, observed)
        await open_products(page, ingress, 24)
        await page.choose("#product-stock", "in_stock", "Наявність")
        await page.type_query("Чай")
        await page.key("Enter")
        await page.until("!document.querySelector('#product-list').hasAttribute('aria-busy')")
        await page.shown("#product-more")

        title = "Чай нової поставки"
        if change == "offer":
            clock.advance(timedelta(seconds=1))
            later = clock.now()
            await db.record_observation(local_offer(stores["metro"], "tea-new", title, later), later)
        else:
            # Candidate #25 expires without a write, including when it was absent from page one.
            clock.advance(timedelta(minutes=15, seconds=1))
        baseline = list(catalog.transport.requests)
        await page.js("() => document.querySelector('#product-more').focus()")
        await page.key("Enter")
        await page.until("""!document.querySelector('#product-list').hasAttribute('aria-busy') &&
            document.querySelector('#product-warning').innerText.includes('Вибірка змінилася')""")
        await page.focused("#product-heading")
        assert (CATALOG_QUERY, 409, "private, no-store") in ingress.responses
        stale, first = ingress.catalog_queries[-2:]
        assert stale.get("cursor")
        assert {key: value for key, value in stale.items() if key != "cursor"} == first
        assert first["mode"] == "search" and first["text"] == "Чай"
        titles = await result_titles(page)
        assert len(titles) == 24
        if change == "offer":
            assert title in titles
            await page.js("() => document.querySelector('#product-more').focus()")
            await page.key("Enter")
            await page.until("document.querySelectorAll('#product-list > li').length === 26")
            await page.focused("#product-list > li:nth-child(25) button")
        else:
            assert "Чай добірний 24" not in titles
            assert not await page.js("() => document.querySelector('#product-more').getClientRects().length")
        assert catalog.transport.requests == baseline


async def test_catalog_cached_photo_after_shop_refusal_with_provenance_and_no_extra_requests(
        open_panel, open_client, postgres_dsn, clock, tmp_path):
    from price_radar.app.reference.storage import ReferencePoint, VerifiedFact, apply_release
    from price_radar.app.server import REFERENCE_SESSION
    from test_catalog_enrichment import _card, _EAN, _expect, _facts, _jpeg, _lookup, _OFF_PHOTO, _SHOP_PHOTO
    from test_catalog_worker import enable, page as catalog_page, route, setup

    lookup = _lookup(_EAN)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): catalog_page(_card(777, icon='honey.jpg', price=80, stock=5, oldPrice=None)),
        lookup: _facts(image_front_small_url=_OFF_PHOTO[1]),
        _SHOP_PHOTO: HttpResponse(403, b'', {}), _OFF_PHOTO: _jpeg(),
    }, panel_port=0)
    await enable(api, catalog_enrichment_enabled=True)
    await _expect(api, clock, "SELECT source FROM catalog_enrichment_evidence WHERE field='photo'", [('open_food_facts',)])
    assert transport.requests.count(_SHOP_PHOTO) == transport.requests.count(_OFF_PHOTO) == 1
    point = ReferencePoint('minfin', 'silpo', _EAN, f'retailer_branch:{silpo.LOCAL}', 'retail', clock.today(),
                           Decimal('79.95'), promo='no', source_url='https://index.minfin.com.ua/synthetic/honey',
                           fetched_at=clock.now())
    async with api.app[DATABASE].acquire() as conn:
        await apply_release(conn, 'minfin', 1, [VerifiedFact(point, 1, 'R1')], current_session=api.app[REFERENCE_SESSION])
    baseline = list(transport.requests)
    async with open_panel(postgres_dsn, None, width=320, api=api, panel_options=lambda app: {
            'enrichment': app[SCHEDULER].catalog.enrichment, 'reference_session': app[REFERENCE_SESSION],
    }) as (_, ingress, page):
        await open_products(page, ingress, 1)
        await page.until("document.querySelector('#product-list img.ready')?.naturalWidth > 0")
        assert await page.js("""() => {
            const src = new URL(document.querySelector('#product-list img').src);
            return src.origin === location.origin && src.pathname.endsWith('/enrichment/photo');
        }""")
        await page.click('#product-list li button')
        await page.until("""document.querySelector('#product-details').innerText.includes('Липовий мед') &&
            document.querySelector('#product-details').innerText.includes('молоко') &&
            document.querySelector('#product-details').innerText.includes('Open Food Facts')""")
        assert await page.js("""() => {
            const text = document.querySelector('#product-details').innerText;
            return text.includes('Ціни різняться') && text.includes('79,95') && text.includes('80,00');
        }""")
        await page.capture('price-check', 320, 720, slice_='catalog')
        await page.click('#product-details button', 'Переглянути кешоване фото')
        await page.until("document.querySelector('#product-details img')?.naturalWidth > 0")
        assert await page.js("() => document.documentElement.scrollWidth <= innerWidth")
        await page.capture('evidence', 320, 720, slice_='catalog')
        await page.click('#product-back')
        await page.focused('#product-list li button')
        assert transport.requests == baseline


async def test_catalog_personal_exclusions_in_published_catalog(open_panel, open_client, postgres_dsn, clock, tmp_path):
    from test_catalog_worker import enable, page as catalog_page, product, route, setup, until

    honey = "Мед квітковий 500 г"
    butter = "Масло вершкове 200 г"
    rows = catalog_page(
        product(4451, title=honey, stock=7, price=82, oldPrice=None),
        product(4452, "maslo-4980", title=butter, stock=8, price=60, oldPrice=None),
    )
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): rows}, panel_port=0)
    await enable(api)
    generation = await until(api, clock, lambda item: item["state"] == "complete")
    assert generation["accepted"] == 2

    async with open_panel(postgres_dsn, None, api=api) as (_, ingress, page):
        baseline = list(transport.requests)
        await open_products(page, ingress, 2)
        await wait_for_titles(page, [honey, butter])
        await page.click("#product-priorities > summary")
        await page.click("#product-ignored > summary")
        await page.choose("#product-ignore-choice", "pantry", "Категорія для ігнорування")
        await page.click("#product-ignore-action summary", "Ігнорувати категорію «Бакалія»")
        await page.until("document.querySelector('#product-ignore-action').innerText.includes('Мед')")
        await wait_for_titles(page, [honey, butter])
        assert not ingress.priority_writes
        await page.click("#product-ignore-action button", "Підтвердити ігнорування")
        await wait_for_titles(page, [butter])
        assert ingress.priority_writes[-1]["category"] == "pantry"
        assert ingress.priority_writes[-1]["hidden"] is True
        await page.type_query("Мед")
        await page.key("Enter")
        await wait_for_titles(page, [])
        assert ingress.catalog_queries[-1]["mode"] == "search"
        await page.click("#product-show-hidden")
        await wait_for_titles(page, [honey])
        await page.click("#product-show-hidden")
        await wait_for_titles(page, [])
        await page.click("#product-query")
        await page.key("Home")
        for _ in "Мед":
            await page.key("Delete")
        await page.key("Enter")
        await wait_for_titles(page, [butter])
        await page.choose("#product-mode", "recommendations", "Перегляд")
        await wait_for_titles(page, [butter])
        await page.click("#product-show-hidden")
        await wait_for_titles(page, [honey, butter])
        assert len(ingress.priority_writes) == 1 and ingress.catalog_queries[-1]["show_hidden"] is True
        await page.click("#show-recipes")
        await page.shown("#recipe-section")
        await page.back()
        await page.shown("#product-section")
        await wait_for_titles(page, [butter])
        assert not ingress.catalog_queries[-1]["show_hidden"]

        owner = ingress.user_id
        ingress.user_id = "b" * 32
        await page.call("nav", go="reload")
        await wait_for_titles(page, [honey, butter])
        ingress.user_id = owner
        await page.call("nav", go="reload")
        await wait_for_titles(page, [butter])
        await page.click("#product-priorities > summary")
        await page.click("#product-ignored > summary")
        await page.click("#product-ignored-list button", "Повернути «Бакалія»")
        await wait_for_titles(page, [honey, butter])
        assert ingress.priority_writes[-1]["hidden"] is False
        assert not any(method == "POST" and path.startswith("/products/catalog/") and path != CATALOG_QUERY
                       for method, path in ingress.requests)
        assert not ingress.search_queries and transport.requests == baseline


async def test_catalog_archive_card_and_import_without_live_price(open_panel, open_client, postgres_dsn, clock, tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from test_bootstrap_consumer import _DAY, _card, _consumer, _price, _release
    from test_catalog_worker import choose, page as catalog_page, route, setup

    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): catalog_page()}, panel_port=0)
    await choose(api, clock, tmp_path, ["honey"])
    key = Ed25519PrivateKey.generate()
    directory = tmp_path / "release"
    title = "Мед квітковий з архіву"
    card = _card("archive-honey", "honey")
    card["record"]["title"] = title
    _release(directory, key, [card, _price("archive-honey", "honey")])
    service = _consumer(api, clock, directory, key, tmp_path / "archive-staging")
    try:
        await service.start(priority_days=45, since=_DAY)
        await service.refresh()
        baseline = list(transport.requests)
        async with open_panel(postgres_dsn, None, api=api, bootstrap=service, width=320) as (_, ingress, page):
            ingress.user_id = None
            await page.call("goto", url=str(ingress.url))
            await wait_for_titles(page, [title])
            assert not await page.js("() => document.querySelector('#product-search-submit').getClientRects().length")
            await page.click("#product-bootstrap > summary")
            await page.until("""document.querySelector('#product-bootstrap-status').innerText
                .includes('Імпорт архіву завершено')""")
            assert (BOOTSTRAP_STATUS, 200, "no-store") in ingress.responses
            await page.type_query("Мед")
            await page.key("Enter")
            await wait_for_titles(page, [title])
            assert ingress.catalog_queries[-1]["include_archive"] is True
            target = "#product-list .product-variant h3 button"
            await page.js("selector => document.querySelector(selector).focus()", target)
            await page.key("Enter")
            await page.focused("#product-detail-heading")
            assert await page.js("""() => {
                const details = document.querySelector('#product-details');
                return details.innerText.includes('Архів') && details.innerText.includes('Немає чинної ціни') &&
                    !details.innerText.includes('₴') && !details.querySelector('#product-compare-button') &&
                    document.documentElement.scrollWidth === innerWidth;
            }""")
            await page.click("#product-history-toggle")
            await page.until("""document.querySelector('#product-history tbody')?.innerText
                .includes('Архів публічних цін · test-catalog')""")
            await page.capture("archive-history", 320, 720, slice_="catalog")
            await page.back()
            await page.focused(target)
            assert not ingress.search_queries and transport.requests == baseline
    finally:
        await service.close()


async def wait_for_titles(page, titles):
    await page.shown("#product-section")
    await page.until(f"""!document.querySelector('#product-list').hasAttribute('aria-busy') &&
        JSON.stringify([...document.querySelectorAll('#product-list li button')]
            .filter(button => button.getClientRects().length)
            .map(button => button.textContent.trim()).sort()) === JSON.stringify({sorted(titles)!r})""")


def local_offer(store, sku, title, at, *, category=None, price=100, old_price=None):
    return Offer(store["chain"], store["store_id"], "store", sku, title, Decimal(price),
                 "https://example.invalid/synthetic", "in_stock", at, category=category,
                 old_price=Decimal(old_price) if old_price is not None else None)


@pytest.mark.parametrize("width", [320, 1280])
async def test_brand_cards_keep_each_store_price_and_fetch_visible_photo_on_request(
    open_panel, postgres_dsn, clock, width,
):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["metro", "megamarket"])
        now = clock.now()
        title = "Молоко ультрапастеризоване Левада 2,5%"
        first = replace(local_offer(stores["metro"], "one", title, now, price=49),
                        ean="4006381333931", brand="Левада", size_value=Decimal(900), size_unit="g",
                        unit_price=Decimal("54.44"), unit_price_unit="kg", image=METRO_IMAGE)
        second = replace(first, chain="megamarket", store_id=stores["megamarket"]["store_id"],
                         product_id="two", price=Decimal(43), unit_price=Decimal("47.78"), image=None)
        other = replace(first, product_id="three", title=title.replace("Левада", "Долина"),
                        brand="Долина", ean="5901234123457", image=None)
        for offer in (first, second, other):
            await api.app[DATABASE].record_observation(offer, now)
        catalog.responses["GET", METRO_IMAGE] = png("green")
        await page.call("goto", url=str(ingress.url))
        await page.until("document.querySelectorAll('#product-list .product-variant').length === 2")
        assert await page.js("""() => {
            const variants = [...document.querySelectorAll('.product-variant')];
            const a = variants.find(v => v.innerText.includes('Левада'));
            const b = variants.find(v => v.innerText.includes('Долина'));
            return a?.innerText.includes('49,00') && a.innerText.includes('43,00') &&
                a.innerText.includes('54,44') && a.innerText.includes('47,78') && a.innerText.includes('/ кг') &&
                a.querySelectorAll('button').length === 2 && b?.querySelectorAll('button').length === 1 &&
                !b.innerText.includes('43,00') && document.documentElement.scrollWidth === innerWidth;
        }""")
        assert ("GET", METRO_IMAGE) not in catalog.transport.requests
        await page.click("#product-photos")
        await page.js("() => document.querySelector('#product-list .product-variant:has(img)').scrollIntoView({block: 'center'})")
        await drive(clock, page.until("document.querySelector('#product-list img.ready')?.naturalWidth > 0"))
        assert catalog.transport.requests.count(("GET", METRO_IMAGE)) == 1
        await page.js("() => document.querySelector('.product-family').scrollIntoView({block: 'center'})")
        await page.capture("brands", width, 720, slice_="cards")
        target = "#product-list .product-variant .product-offer:nth-of-type(2) button"
        await page.js("selector => document.querySelector(selector).focus()", target)
        await page.key("Enter")
        await page.focused("#product-detail-heading")
        assert await page.js("""store => {
            const details = document.querySelector('#product-details').innerText;
            return details.includes(store) && details.includes('49,00') && !details.includes('43,00');
        }""", stores["metro"]["name"])
        await page.back()
        await page.focused(target)
        if width == 320:
            await page.click("#product-filter-toggle")
        await page.choose("#product-chain", "megamarket", "Мережа")
        await page.until("document.querySelectorAll('#product-list button').length === 1")
        assert await page.js("""() => {
            const text = document.querySelector('#product-list').innerText;
            return text.includes('43,00') && !text.includes('49,00') && !text.includes('Долина');
        }""")


async def test_product_priorities_rank_known_variants_and_restore_ha_choices(open_panel, postgres_dsn, clock):
    catalog = milk_catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["silpo"])
        titles = {}
        evidence = (
            FoodEvidence("cheese_kind", "hard", "твердий", "label", "photo/front"),
            FoodEvidence("cheese_milk", ["cow"], "коров’яче молоко", "label", "photo/front"),
            FoodEvidence("cheese_aging_days", 60, "визрівання 60 днів", "label", "photo/front"),
            FoodEvidence("cheese_fat_product_pct", Decimal(32), "32% жиру у продукті", "label", "photo/front"),
        )
        for i, (variant, price, mean, count) in enumerate((
            ("Долина", 60, "5", 1), ("Левада", 70, "4.7", 300), ("Ферма", 50, None, None),
        )):
            observed = clock.now() - timedelta(seconds=i)
            title = titles[variant] = f"Сир твердий Вершина, серія {variant}, 200 г"
            offer = local_offer(stores["silpo"], str(451810 + i), title, observed, price=price,
                                category="vytrymani-parmezan-gauda-chedder-inshi-5011")
            await api.app[DATABASE].record_observation(replace(
                offer, brand="Вершина", sale_kind="packaged", size_value=Decimal(200), size_unit="g",
                unit_price=Decimal(price * 5), unit_price_unit="kg", food_evidence=evidence,
                review=ReviewAggregate(Decimal(mean), count) if mean is not None else None,
            ), observed)

        visible = """[...document.querySelectorAll('.product-variant h3 button')].map(b => b.textContent)"""

        async def order(*variants, timeout=3):
            await page.until(f"JSON.stringify({visible}) === JSON.stringify({[titles[v] for v in variants]!r})",
                             timeout=timeout)

        await page.call("goto", url=str(ingress.url))
        await order("Долина", "Левада", "Ферма", timeout=8)

        async def weight(criterion, value):
            selector = f"#priority-{criterion}"
            await page.shown(selector)
            await page.js("""(selector, value) => {
                const input = document.querySelector(selector);
                input.valueAsNumber = value;
                input.dispatchEvent(new Event('input', {bubbles: true}));
            }""", selector, value)

        await page.click("#product-priorities summary")
        await page.choose("#product-order", "priorities", "Порядок товарів")
        await order("Ферма", "Долина", "Левада")
        await page.until("document.querySelector('.product-variant').innerText.includes('Ціна:')")
        await page.until("document.querySelector('.product-family').innerText.includes('Поза спільним розрахунком')")
        await weight("price", 0)
        await order("Левада", "Долина", "Ферма")
        await page.until("document.querySelector('.product-family').innerText.includes('Немає публічної оцінки')")
        await page.until("document.querySelector('.product-variant').innerText.includes('300')")

        async def record(variant, experience, composition, note):
            await page.click(".product-variant h3 button", titles[variant])
            await page.focused("#product-detail-heading")
            assert await page.js("() => document.activeElement.textContent.trim()") == titles[variant]
            await page.click("#product-personal summary")
            await page.choose("#product-experience", experience, "Власний досвід")
            await page.choose("#product-composition", composition, "Оцінка складу з етикетки")
            await page.click("#product-ingredients")
            await page.call("input", events=[{"type": "text", "text": note}])
            await page.click("#product-save-personal")
            await page.until("document.getElementById('product-personal-status').textContent.includes('Збережено')")
            ingress.hold_products = asyncio.Event()
            try:
                await page.click("#product-back")
                await page.until("document.getElementById('product-details').hidden && "
                                 "document.getElementById('product-list').hasAttribute('aria-busy')")
                # Не можна відкрити сусідній товар за старими координатами, поки порядок змінюється.
                assert await page.js("""() => {
                    const old = document.querySelector('.product-variant h3 button');
                    old.scrollIntoView({block: 'center'});
                    old.focus({preventScroll: true});
                    const {left, top, width, height} = old.getBoundingClientRect();
                    const hit = document.elementFromPoint(left + width / 2, top + height / 2);
                    return document.activeElement !== old && !old.contains(hit);
                }""")
            finally:
                ingress.hold_products.set()
            await page.until("document.activeElement.closest('#product-list') && "
                             f"document.activeElement.textContent.trim() === {titles[variant]!r}")

        await record("Долина", "5", "1", "молоко, закваска")
        await record("Левада", "1", "5", "молоко")
        await weight("public", 0)
        await weight("composition", 0)
        await order("Долина", "Левада", "Ферма")
        await page.until("document.querySelector('.product-variant').innerText.includes('Власний досвід: 5/5')")
        await weight("experience", 0)
        await weight("composition", 1)
        await order("Левада", "Долина", "Ферма")
        await page.until("document.querySelector('.product-variant').innerText.includes('Моя оцінка складу з етикетки: 5/5')")
        if os.environ.get("PRICE_RADAR_PANEL_SCREENSHOTS"):
            await page.capture("controls", 320, 720, slice_="priorities")
            await page.js("() => document.querySelector('.product-family').scrollIntoView()")
            await page.capture("ranking", 320, 720, slice_="priorities")
        assert await page.js("() => document.documentElement.scrollWidth === innerWidth")
        assert all(method == "GET" or (method == "POST" and path in {PRIORITIES, CATALOG_QUERY})
                   for method, path in ingress.requests)
        await page.choose("#product-order", "default", "Порядок товарів")
        await order("Долина", "Левада", "Ферма")
        await page.choose("#product-order", "priorities", "Порядок товарів")
        await order("Левада", "Долина", "Ферма")

        await page.until("document.querySelector('#product-priority-status').textContent.includes('Збережено')")
        assert not await page.js("() => Object.keys(localStorage).some(k => k.startsWith('price-radar:priorities:'))")
        other = ingress.url.with_path(PREFIX + "-other/")
        await page.call("goto", url=str(other))
        await page.until("document.baseURI.endsWith('/panel-test-other/') && "
                         "document.getElementById('product-priorities')?.open === false")
        await order("Левада", "Долина", "Ферма")
        await page.click(".product-variant h3 button", titles["Долина"])
        await page.click("#product-personal summary")
        assert await page.js("() => document.getElementById('product-ingredients').value") == "молоко, закваска"
        await page.choose("#product-composition", "", "Оцінка складу з етикетки")
        await page.click("#product-save-personal")
        await page.until("document.getElementById('product-personal-status').textContent.includes('Збережено')")
        await page.click("#product-back")
        await order("Долина", "Левада", "Ферма")
        await page.click("#product-priorities summary")
        await weight("composition", 0)
        await page.until("document.querySelector('#product-priority-status').textContent.includes('Усі ваги')")

        await page.until("document.querySelector('#product-priority-status').textContent.includes('Збережено')")
        ingress.user_id = "b" * 32
        await page.call("goto", url=str(ingress.url))
        await page.until("document.baseURI.endsWith('/panel-test/')")
        await order("Долина", "Левада", "Ферма", timeout=8)
        assert await page.js("() => document.getElementById('product-order').value") == "default"
        await page.click(".product-variant h3 button", titles["Долина"])
        await page.click("#product-personal summary")
        assert await page.js("() => document.getElementById('product-ingredients').value") == ""


async def test_product_priorities_import_only_after_consent(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        await collect(api, clock, catalog)
        await open_products(page, ingress, 1)
        other = ingress.url.with_path(PREFIX + "-other/")
        await page.js("""path => localStorage.setItem(`price-radar:priorities:v1:${path}:profile`,
            JSON.stringify({order: 'priorities', weights: {price: 73, composition: 0, public: 0, experience: 0}}))""",
                      other.path)
        await page.call("goto", url=str(other))
        await page.until("document.baseURI.endsWith('/panel-test-other/') && "
                         "document.getElementById('product-legacy-priorities')?.hidden === false", timeout=8)
        await page.click("#product-priorities summary")
        await page.shown("#product-import-priorities")
        assert await page.js("() => document.getElementById('product-order').value") == "default"
        ingress.user_id = None
        await page.click("#product-import-priorities")
        await page.until("document.querySelector('#product-priority-status').textContent.includes('Не вдалося')")
        assert await page.js("() => Object.keys(localStorage).some(k => k.startsWith('price-radar:priorities:'))")
        ingress.user_id = "a" * 32
        await page.click("#product-import-priorities")
        await page.until("document.getElementById('priority-price').value === '73'")
        assert not await page.js("() => Object.keys(localStorage).some(k => k.startsWith('price-radar:priorities:'))")
        await page.call("goto", url=str(ingress.url))
        await page.until("document.baseURI.endsWith('/panel-test/') && "
                         "document.getElementById('priority-price')?.value === '73'", timeout=8)
        ingress.user_id = None
        await page.call("goto", url=str(other))
        await page.until("document.getElementById('product-order')?.disabled", timeout=8)
        await page.shown("#product-list li")
        assert await page.js("() => document.getElementById('product-order').value") == "default"


async def test_listex_rating_only_after_click_and_only_for_that_pack(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    catalog.responses.update(listex_responses())
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["metro"])
        now = clock.now()
        title = "Молоко Ферма пастеризоване 2,5% 840 г"
        milk = replace(local_offer(stores["metro"], "4820272180196", title, now, price=57),
                       brand="Ферма", ean="4820272180196", size_value=Decimal(840), size_unit="g")
        other = replace(milk, product_id="other", title=title.replace("840", "900"),
                        size_value=Decimal(900), ean=None)
        for offer in (milk, other):
            await api.app[DATABASE].record_observation(offer, now)
        await open_products(page, ingress, 2)
        await page.click("#product-list button", title)
        await page.shown("#product-listex")
        assert not any("listex.info" in url for _, url in catalog.transport.requests)
        await page.click("#product-listex")
        await drive(clock, page.until("""document.querySelector('#product-details .product-rating')
            ?.innerText.includes('5,0 / 5 · Голосів: 1 · Listex')""", timeout=10))
        await page.click("#product-back")
        await page.focused("#product-list button")
        assert await page.js("""title => {
            const cards = [...document.querySelectorAll('.product-variant')];
            return cards.length === 2 && cards.every(card =>
                card.innerText.includes('Listex') === card.innerText.includes(title));
        }""", title)
        await page.js("() => document.querySelector('#product-list').scrollIntoView({block: 'center'})")
        await page.capture("listex", 320, 720, slice_="cards")
        await page.click("#product-list button", other.title)
        await page.focused("#product-detail-heading")
        assert not await page.js("() => document.querySelector('#product-details').innerText.includes('Listex')")
        assert ingress.requests.count(("POST", "/products/reviews")) == 1


async def test_local_filters_find_later_rows_and_restore_selected_view(open_panel, postgres_dsn, clock):
    catalog = milk_catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["metro", "silpo"])
        database = api.app[DATABASE]
        now = clock.now()
        first = [f"Крупа добірна, зразок {i:02d}" for i in range(24)]
        later = [f"Сир фасований, зразок {i:02d}" for i in range(12)]
        category = "dairy"
        other = "Мед квітковий"
        for i, title in enumerate(first):
            await database.record_observation(local_offer(stores["metro"], f"grain-{i:02d}", title, now), now)
        earlier = now - timedelta(minutes=1)
        # Both the chain and the category first occur after the unfiltered first page.
        for i, title in enumerate([*later, other]):
            native_category = "med-4922" if title == other else "vytrymani-parmezan-gauda-chedder-inshi-5011"
            await database.record_observation(
                local_offer(stores["silpo"], str(930000 + i), title, earlier, category=native_category), earlier)
        collected = catalog.transport.requests.copy()
        await open_products(page, ingress, 24)
        await wait_for_titles(page, first)
        await page.click("#product-filter-toggle", "Фільтри")
        await page.shown("#product-stock")

        await page.choose("#product-chain", "silpo", "Мережа")
        await wait_for_titles(page, [*later, other])
        await page.choose("#product-chain", "", "Мережа")
        await wait_for_titles(page, first)
        await page.choose("#product-category", category, "Категорія")
        await wait_for_titles(page, later)
        await page.choose("#product-chain", "silpo", "Мережа")
        await wait_for_titles(page, later)
        await page.capture("local-filtered", 320, 720, slice_="pp3")
        target = "#product-list li:last-child button"
        title, scroll = await page.js("""selector => {
            const button = document.querySelector(selector);
            button.scrollIntoView({block: 'center'});
            return [button.textContent.trim(), scrollY];
        }""", target)
        assert title in later and scroll > 0
        await page.click(target)
        await page.focused("#product-detail-heading")
        assert await page.js("() => document.activeElement.textContent.trim()") == title

        await page.back()
        await page.focused(target)
        await page.until(f"Math.abs(scrollY - {scroll}) <= 2")
        await wait_for_titles(page, later)
        assert await page.js("""() => [
            document.activeElement.textContent.trim(),
            document.querySelector('#product-chain').value,
            document.querySelector('#product-category').value,
        ]""") == [title, "silpo", category]
        assert catalog.transport.requests == collected
        assert not ingress.search_queries


@pytest.mark.parametrize("width", [320, 1280])
async def test_store_buttons_filter_all_pages_switch_and_reset(open_panel, postgres_dsn, clock, width):
    catalog = milk_catalogue()
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        selected = await select_search_stores(api, clock, catalog, ["metro", "silpo", "megamarket"])
        now = clock.now()
        first = [f"Крупа добірна, зразок {i:02d}" for i in range(24)]
        later = ["Сир кисломолочний", "Молоко пастеризоване"]
        for i, title in enumerate(first):
            await api.app[DATABASE].record_observation(local_offer(selected["metro"], f"grain-{i}", title, now), now)
        earlier = now - timedelta(minutes=1)
        for i, title in enumerate(later):
            offer = local_offer(selected["silpo"], str(930000 + i), title, earlier, price=40 + i)
            await api.app[DATABASE].record_observation(offer, earlier)
        baseline = catalog.transport.requests.copy()
        await open_products(page, ingress, 24)
        await wait_for_titles(page, first)
        buttons = "#product-stores button"
        await page.click(buttons, selected["silpo"]["name"])
        await wait_for_titles(page, later)
        assert await page.js(r"""name => {
            const buttons = [...document.querySelectorAll('#product-stores button')];
            const active = buttons.filter(b => b.getAttribute('aria-pressed') === 'true');
            return active.length === 1 && active[0].innerText === name &&
                document.querySelector('#product-chain').value === 'silpo' &&
                /пропозицій(?: у списку)?: 2\b/i.test(document.querySelector('#product-status').innerText) &&
                document.querySelector('#product-more').hidden && document.documentElement.scrollWidth === innerWidth &&
                buttons.every(b => b.offsetHeight >= 44 && b.offsetWidth >= 44);
        }""", selected["silpo"]["name"])
        await page.js("() => document.querySelector('#product-stores').scrollIntoView({block:'center'})")
        await page.capture("selected", width, 720, slice_="store-filter")
        await page.click("#product-list button", later[0])
        await page.focused("#product-detail-heading")
        await page.click("#product-back")
        await wait_for_titles(page, later)
        await page.click(buttons, selected["megamarket"]["name"])
        await wait_for_titles(page, [])
        await page.focused("#product-stores button[aria-pressed=true]")
        await page.key("Enter")
        await wait_for_titles(page, first)
        await page.shown("#product-more")
        await page.click(buttons, selected["silpo"]["name"])
        await wait_for_titles(page, later)
        await page.click(buttons, "Усі магазини")
        await wait_for_titles(page, first)
        await page.click("#product-more")
        await wait_for_titles(page, [*first, *later])
        assert not ingress.search_queries and catalog.transport.requests == baseline


async def test_search_filters_keep_partial_coverage_without_another_search(open_panel, postgres_dsn, clock):
    catalog = milk_catalogue()
    unknown = {**milk_rows()[0], "icon": None}
    catalog.responses[silpo_search(MILK)] = replay_json(200, {"items": [unknown]})
    async with open_panel(postgres_dsn, catalog) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["metro", "megamarket", "silpo"])
        metro = zakaz_search(stores["metro"]["store_id"], MILK)
        failed = zakaz_search(stores["megamarket"]["store_id"], MILK)
        confirmed, scarce, absent = "Молоко звичайне", "Молоко фермерське", "Молоко безлактозне"
        confirmed_sku, absent_sku = "4820000000001", "4820000000003"
        for sku, title in ((confirmed_sku, confirmed), (absent_sku, absent)):
            for days in range(14, 0, -1):
                observed = clock.now() - timedelta(days=days)
                await api.app[DATABASE].record_observation(
                    local_offer(stores["metro"], sku, title, observed, category="Молоко"), observed)
        catalog.responses.update({
            metro: replay_json(200, {"results": [
                {**catalog.product, "ean": confirmed_sku, "title": confirmed, "category": "Молоко", "price": 8000,
                 "in_stock": True, "available_for_cart": True, "verbose_stock": "in_stock"},
                {**catalog.product, "ean": "4820000000002", "title": scarce, "category": "Свіжі напої",
                 "in_stock": True, "available_for_cart": True, "verbose_stock": "running_out"},
                {**catalog.product, "ean": absent_sku, "title": absent, "category": "Молоко", "price": 8000,
                 "in_stock": False, "available_for_cart": False},
            ]}),
            failed: HttpResponse(400, b"", {}),
        })
        baseline = len(catalog.transport.requests)
        await open_products(page, ingress, 0)
        await page.type_query(MILK)
        await page.click("#product-search-submit")
        await drive(clock, wait_for_titles(page, [unknown["title"], confirmed, scarce, absent]))

        await page.choose("#product-stock", "unknown", "Наявність")
        await wait_for_titles(page, [unknown["title"]])
        assert await page.js("""() => /наявність не підтверджено/i.test(
            document.querySelector('#product-list').innerText)""")
        await page.choose("#product-stock", "out_of_stock", "Наявність")
        await wait_for_titles(page, [absent])
        assert await page.js("""() => /немає в наявності/i.test(
            document.querySelector('#product-list').innerText)""")
        await page.choose("#product-stock", "in_stock", "Наявність")
        await wait_for_titles(page, [confirmed, scarce])
        await page.click("#product-stores button", stores["silpo"]["name"])
        await wait_for_titles(page, [])
        await page.click("#product-stores button", stores["metro"]["name"])
        await wait_for_titles(page, [confirmed, scarce])
        await page.click("#product-stores button", "Усі магазини")
        await wait_for_titles(page, [confirmed, scarce])
        await page.choose("#product-category", "Молоко", "Категорія")
        await wait_for_titles(page, [confirmed])
        await page.capture("search-stock", 1280, 720, slice_="pp3")
        await page.choose("#product-category", "", "Категорія")
        await page.choose("#product-chain", "silpo", "Мережа")
        await wait_for_titles(page, [])
        assert await page.js("""failed => {
            const warning = document.querySelector('#product-warning');
            const store = [...document.querySelectorAll('#product-stores li')].find(
                node => node.innerText.includes(failed));
            return warning.getClientRects().length && /не всі|частин/i.test(warning.innerText) &&
                store?.getClientRects().length && /збій|помилк|недоступ|не вдалося|пауз|не заверш/i.test(store.innerText);
        }""", stores["megamarket"]["name"])
        assert not await page.js("() => document.querySelector('#product-more').getClientRects().length")
        await page.choose("#product-stock", "", "Наявність")
        await wait_for_titles(page, [unknown["title"]])
        await page.choose("#product-chain", "", "Мережа")
        await wait_for_titles(page, [unknown["title"], confirmed, scarce, absent])
        await page.click("#product-deal-good", "Вигідні")
        await wait_for_titles(page, [confirmed])
        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        await update_product_policy(api, min_real_discount=50)
        await page.back()
        await page.shown("#product-return-local")
        await wait_for_titles(page, [])
        await page.click("#product-deal-all", "Усі")
        await wait_for_titles(page, [unknown["title"], confirmed, scarce, absent])
        assert await page.js("() => document.querySelector('#product-query').value") == MILK
        assert ingress.search_queries == [MILK]
        assert Counter(catalog.transport.requests[baseline:]) == Counter([silpo_search(MILK), metro, failed])


async def update_product_policy(api, **values):
    policy = (await request(api, "GET", "/api/settings"))["policy"]
    await request(api, "POST", "/api/settings", json={"policy": {
        "schema_version": policy["schema_version"], "revision": policy["revision"], "values": values,
    }})


async def seed_bookmark_product(api, clock, catalog):
    store = (await select_search_stores(api, clock, catalog, ["metro"]))["metro"]
    offer = local_offer(store, "bookmark-grain", "Крупа гречана добірна", clock.now())
    await api.app[DATABASE].record_observation(offer, offer.seen_at)
    return store, offer


async def bookmark_state(page, pressed):
    await page.until(f"document.querySelector('button#bookmark-button')?.getAttribute('aria-pressed') === '{pressed}'")
    assert await page.js("""() => {
        const button = document.querySelector('#bookmark-button');
        const ids = button.getAttribute('aria-labelledby');
        const text = button.cloneNode(true);
        text.querySelectorAll('[aria-hidden=true], [hidden]').forEach(node => node.remove());
        const label = ids ? ids.split(/\\s+/).map(id => document.getElementById(id)?.textContent).join(' ')
            : button.getAttribute('aria-label') ?? text.textContent;
        return label.trim() === 'Обране' && !button.closest('[aria-hidden=true]');
    }""")


async def assert_bookmark_fits(page, selector):
    assert await page.js("""selector => {
        const rect = document.querySelector(selector)?.getBoundingClientRect();
        return innerWidth === 320 && document.documentElement.scrollWidth === innerWidth &&
            rect?.width >= 44 && rect.height >= 44 && rect.left >= 0 && rect.right <= innerWidth;
    }""", selector), selector


async def expect_empty_bookmarks(page):
    await page.until("/немає товарів/i.test(document.querySelector('#bookmarks-status[role=status]')?.innerText)")
    assert not await page.js("() => document.querySelector('.bookmark-row')")


async def test_manual_bookmark_empty_unavailable_and_live_policy_at_320px(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        store, offer = await seed_bookmark_product(api, clock, catalog)
        collected = catalog.transport.requests.copy()
        await open_products(page, ingress, 1)
        assert not any(path == BOOKMARKS for _, path in ingress.requests)
        await assert_bookmark_fits(page, "#show-saved")

        await page.click("#show-saved", "Збережене")
        await page.shown("#saved-heading")
        assert await page.js("() => document.querySelector('#saved-heading').innerText.trim()") == "Обране"
        await expect_empty_bookmarks(page)

        await page.back()
        await page.shown("#product-section")
        await page.click("#product-list li button", offer.title)
        await bookmark_state(page, "false")
        await assert_bookmark_fits(page, "#bookmark-button")
        await page.click("#bookmark-button")
        await bookmark_state(page, "true")

        row_text = "() => document.querySelector('.bookmark-row')?.innerText"
        await page.click("#show-saved")
        await page.until("document.querySelector('.bookmark-row')?.innerText.includes('₴')")
        current = await page.js(row_text)
        assert offer.title in current and store["name"] in current

        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        await update_product_policy(api, products_enabled=False)
        await page.back()
        await page.until("!document.querySelector('#show-saved')?.getClientRects().length")
        assert not await page.js("() => document.querySelector('#saved-section')?.getClientRects().length")
        await page.shown("#recipe-search")

        await api.app[DATABASE].mark_not_found(offer.product_key, offer.store_id, clock.now())
        await update_product_policy(api, products_enabled=True)
        await page.js("() => window.dispatchEvent(new Event('focus'))")
        await page.shown("#show-saved")
        await page.click("#show-saved")
        await page.shown(".bookmark-row")
        unavailable = await page.js(row_text)
        assert "Немає актуальної пропозиції" in unavailable
        assert offer.title in unavailable and "₴" not in unavailable and "в наявності" not in unavailable.lower()
        await assert_bookmark_fits(page, ".bookmark-remove")

        await page.focused("#saved-heading")
        await page.key("Tab")
        await page.focused(".bookmark-remove")
        await page.key("Enter")
        await page.focused("#saved-heading")
        await expect_empty_bookmarks(page)
        assert [method for method, path in ingress.requests if path == BOOKMARKS and method != "GET"] == ["POST", "DELETE"]
        assert catalog.transport.requests == collected


async def open_cart(page):
    await page.shown("button#show-cart")
    await page.click("#show-cart")
    await page.shown("#cart-section")
    await page.focused("#cart-heading")


async def reload_cart(page):
    time_origin = await page.js("() => performance.timeOrigin")
    await page.call("nav", go="reload")
    await page.until(f"performance.timeOrigin !== {time_origin!r}")
    await page.shown("#cart-section")


async def cart_count(page, count):
    await page.until(f"""document.querySelector('#cart-count')?.textContent.trim() === '{count}' &&
        document.querySelectorAll('#cart-lines .cart-row').length === {count}""")


async def fill_cart_input(page, selector, value):
    await page.click(selector)
    await page.js("selector => document.querySelector(selector).select()", selector)
    await page.call("input", events=[{"type": "text", "text": value}])


async def add_cart_grams(page, query, quantity):
    await fill_cart_input(page, "#cart-need-query", query)
    await fill_cart_input(page, "#cart-need-quantity", quantity)
    await page.choose("#cart-need-unit", "g", "Одиниця потреби")
    await page.click("#cart-add-need")


async def cart_row(page, title, quantity, unit_pattern):
    selector = await page.js("""(title, quantity, unit) => {
        const row = [...document.querySelectorAll('#cart-lines .cart-row')].find(e =>
            e.innerText.includes(title) && new RegExp(unit, 'iu').test(e.innerText) &&
            !e.innerText.includes('₴') && Number(e.querySelector('.cart-quantity')?.value) === quantity);
        if (!row) return null;
        return '#cart-lines .cart-row:nth-child(' + ([...row.parentElement.children].indexOf(row) + 1) + ')';
    }""", title, quantity, unit_pattern)
    assert selector is not None, (title, quantity, unit_pattern)
    return selector


async def cart_http(client, ingress, method, **kwargs):
    headers = {"X-Ingress-Path": PREFIX, "X-Remote-User-Id": ingress.user_id}
    async with client.request(method, ingress.upstream.make_url(CART), headers=headers, **kwargs) as response:
        assert response.status == 200, await response.text()
        return await response.json()


@pytest.mark.parametrize("width", [320, 1280])
async def test_local_cart_persists_pack_and_gram_need_without_provider_actions(open_panel, postgres_dsn, clock, width):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        store = (await select_search_stores(api, clock, catalog, ["metro"]))["metro"]
        offer = replace(local_offer(store, "cart-pack", "Крупа гречана в упаковці", clock.now()),
                        sale_kind="packaged", pack_count=4, explicit_package=True)
        database = api.app[DATABASE]
        await database.record_observation(offer, offer.seen_at)
        collected = catalog.transport.requests.copy()

        await open_products(page, ingress, 1)
        await page.shown("button#show-cart")
        for _ in range(10):
            await page.key("Tab")
            if await page.js("() => document.activeElement.id === 'show-cart'"):
                break
        await page.focused("#show-cart")
        assert await page.js("""width => {
            const button = document.activeElement;
            const rect = button.getBoundingClientRect();
            return button.matches(':focus-visible') && button.textContent.includes('Кошик') && innerWidth === width &&
                document.documentElement.scrollWidth === width &&
                rect.width >= 44 && rect.height >= 44 && rect.left >= 0 && rect.right <= width;
        }""", width)
        await page.key("Enter")
        await page.focused("#cart-heading")
        await cart_count(page, 0)
        await page.until("/порожн|немає.*рядк/i.test(document.querySelector('#cart-section')?.innerText)")
        await page.back()
        await page.shown("#product-section")
        await page.focused("#show-cart")

        await page.click("#product-list button", offer.title)
        await page.focused("#product-detail-heading")
        await fill_cart_input(page, "#cart-product-quantity", "2")
        clock.advance(timedelta(seconds=1))
        updated_offer = replace(offer, seen_at=clock.now(), price=Decimal("314.27"))
        await database.record_observation(updated_offer, updated_offer.seen_at)
        await page.js("() => window.dispatchEvent(new Event('focus'))")
        await page.until("document.querySelector('#product-details')?.innerText.includes('314,27')")
        await page.focused("#cart-product-quantity")
        assert await page.js("() => document.querySelector('#cart-product-quantity').value") == "2"
        clock.advance(timedelta(seconds=1))
        weighted = replace(updated_offer, seen_at=clock.now(), sale_kind="weighted", pack_count=None)
        await database.record_observation(weighted, weighted.seen_at)
        await page.js("() => window.dispatchEvent(new Event('focus'))")
        await page.until("document.querySelector('#product-details')?.innerText.includes('Попередній ввід: 2 уп.')")
        assert await page.js("() => document.querySelector('#cart-product-quantity').value") == ""
        clock.advance(timedelta(seconds=1))
        packaged = replace(updated_offer, seen_at=clock.now(), price=Decimal("315.27"))
        await database.record_observation(packaged, packaged.seen_at)
        await page.js("() => window.dispatchEvent(new Event('focus'))")
        await page.until("document.querySelector('#product-details')?.innerText.includes('315,27')")
        assert await page.js("() => document.querySelector('#cart-product-quantity').value") == "2"
        await page.click("#cart-add-product")
        await page.until("document.querySelector('#cart-count')?.textContent.trim() === '1'")

        await open_cart(page)
        await cart_count(page, 1)
        await cart_row(page, offer.title, 2, r"упак|уп\.")
        need = "Яблука для пирога"
        await add_cart_grams(page, need, "350")
        await cart_count(page, 2)
        await cart_row(page, need, 350, r"(?:^|\s)г(?:\s|$)")
        assert await page.js("""width => {
            const section = document.querySelector('#cart-section');
            const controls = [...section.querySelectorAll('input, select, button')].filter(e => e.getClientRects().length);
            return innerWidth === width && document.documentElement.scrollWidth === width &&
                !/₴|підсумок|загалом|до сплати|оформити|оплатити|купити|кошик мережі/i.test(section.innerText) &&
                controls.every(e => {
                    const rect = e.getBoundingClientRect();
                    return rect.left >= 0 && rect.right <= width && (e.tagName !== 'BUTTON' || rect.height >= 44);
                });
        }""", width)

        await reload_cart(page)
        await cart_count(page, 2)
        sku_row = await cart_row(page, offer.title, 2, r"упак|уп\.")
        assert not await page.js("selector => /Намір/i.test(document.querySelector(selector).innerText)", sku_row)
        row = await cart_row(page, need, 350, r"(?:^|\s)г(?:\s|$)")
        await fill_cart_input(page, row + " .cart-quantity", "425")
        await page.click(row + " .cart-update")
        await page.until("/кількість збережено/i.test(document.querySelector('#cart-status')?.innerText)")
        async with ClientSession() as client:
            draft = await cart_http(client, ingress, "GET")
        sku, = [line for line in draft["lines"] if line["kind"] == "sku"]
        gram_need, = [line for line in draft["lines"] if line["kind"] == "need"]
        assert (sku["chain"], sku["store_id"], sku["product_key"], sku["unit"]) == (
            offer.chain, offer.store_id, offer.product_key, "pack",
        )
        assert Decimal(sku["quantity"]) == 2
        assert gram_need["unit"] == "g" and Decimal(gram_need["quantity"]) == 425

        await database.mark_not_found(offer.product_key, offer.store_id, clock.now())
        await reload_cart(page)
        await cart_count(page, 2)
        await page.until("""[document.querySelector('#cart-status'), ...document.querySelectorAll('.cart-row')]
            .some(e => /Намір/i.test(e?.innerText))""")
        row = await cart_row(page, offer.title, 2, r"упак|уп\.")
        await page.click(row + " .cart-remove")
        await cart_count(page, 1)
        row = await cart_row(page, need, 425, r"(?:^|\s)г(?:\s|$)")
        await page.click(row + " .cart-remove")
        await cart_count(page, 0)
        await page.until("/порожн|немає.*рядк/i.test(document.querySelector('#cart-section')?.innerText)")
        writes = [(method, path) for method, path in ingress.requests
                  if method != "GET" and (method, path) != ("POST", CATALOG_QUERY)]
        assert writes == [("POST", CART)] * 5
        assert catalog.transport.requests == collected


async def test_local_cart_pending_get_does_not_overwrite_new_availability(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        store = (await select_search_stores(api, clock, catalog, ["metro"]))["metro"]
        offer = replace(local_offer(store, "cart-coverage", "Гречана крупа", clock.now()), sale_kind="piece")
        database = api.app[DATABASE]
        await database.record_observation(offer, offer.seen_at)
        await open_products(page, ingress, 1)
        await page.click("#product-list button", offer.title)
        await fill_cart_input(page, "#cart-product-quantity", "2")
        await page.click("#cart-add-product")
        await page.until("document.querySelector('#cart-count')?.textContent.trim() === '1'")
        await open_cart(page)
        await cart_count(page, 1)
        row = await cart_row(page, offer.title, 2, r"шт\.")
        await page.until("!document.querySelector('#cart-lines').hasAttribute('aria-busy')")
        line_id = await page.js("selector => document.querySelector(selector).dataset.lineId", row)
        await fill_cart_input(page, row + " .cart-quantity", "3")
        async with ClientSession() as other:
            initial = await cart_http(other, ingress, "GET")
            prior = await cart_http(other, ingress, "POST", json={
                "mutation_id": str(uuid4()), "expected_revision": initial["cart_revision"], "action": "update",
                "line_id": line_id, "quantity": "2",
            })
            assert prior["lines"][0]["available"] is True
            async with ingress.hold_cart_read() as (arrived, release):
                await page.js("() => window.dispatchEvent(new Event('focus'))")
                await asyncio.wait_for(arrived.wait(), timeout=3)
                await database.mark_not_found(offer.product_key, offer.store_id, clock.now())
                await page.click(row + " .cart-update")
                await page.until("/кошик змінився/i.test(document.querySelector('#cart-status')?.innerText)")
                await page.until(f"document.querySelector({row!r}).innerText.includes('Намір покупки')")
                release.set()
        # The GET and conflict both carried the same revision, but only the conflict knew the SKU was gone.
        await page.until("!document.querySelector('#cart-lines').hasAttribute('aria-busy')")
        assert await page.js("selector => document.querySelector(selector).innerText.includes('Намір покупки')", row)
        await cart_row(page, offer.title, 3, r"шт\.")


async def test_local_cart_revision_conflict_keeps_quantity_until_explicit_retry(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with open_panel(postgres_dsn, catalog, width=320) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await open_cart(page)
        await cart_count(page, 0)
        collected = catalog.transport.requests.copy()
        need = "Борошно для тіста"
        another = "Цукор для крему"
        await add_cart_grams(page, need, "350")
        await cart_count(page, 1)
        row = await cart_row(page, need, 350, r"(?:^|\s)г(?:\s|$)")
        await fill_cart_input(page, row + " .cart-quantity", "425")

        async with ClientSession() as other:
            opened = await cart_http(other, ingress, "GET")
            latest = await cart_http(other, ingress, "POST", json={
                "mutation_id": str(uuid4()), "expected_revision": opened["cart_revision"], "action": "add",
                "kind": "need", "query": another, "quantity": "100", "unit": "g",
            })
            latest = await cart_http(other, ingress, "POST", json={
                "mutation_id": str(uuid4()), "expected_revision": latest["cart_revision"], "action": "update",
                "line_id": opened["lines"][0]["id"], "quantity": "425",
            })
            await page.click(row + " .cart-update")
            await cart_count(page, 2)
            assert (CART, 409, "no-store") in ingress.responses
            await page.until("/кошик змінився|конфлікт/i.test(document.querySelector('#cart-status')?.innerText)")
            await cart_row(page, another, 100, r"(?:^|\s)г(?:\s|$)")
            row = await cart_row(page, need, 425, r"(?:^|\s)г(?:\s|$)")
            assert await cart_http(other, ingress, "GET") == latest
            assert ingress.requests.count(("POST", CART)) == 2
            await cart_http(other, ingress, "POST", json={
                "mutation_id": str(uuid4()), "expected_revision": latest["cart_revision"], "action": "update",
                "line_id": opened["lines"][0]["id"], "quantity": "500",
            })
            await page.js("() => window.dispatchEvent(new Event('focus'))")
            await page.until(f"document.querySelector({row!r}).innerText.includes('500 г')")
            row = await cart_row(page, need, 425, r"(?:^|\s)г(?:\s|$)")

            await page.click(row + " .cart-update")
            await page.until("/кількість збережено/i.test(document.querySelector('#cart-status')?.innerText)")
            current = await cart_http(other, ingress, "GET")
            assert {line["query"]: Decimal(line["quantity"]) for line in current["lines"]} == {
                need: Decimal(425), another: Decimal(100),
            }
            await cart_count(page, 2)
            assert ingress.requests.count(("POST", CART)) == 3
            assert catalog.transport.requests == collected


async def test_explicit_watches_share_ha_state_and_confirm_dismissal_at_320px(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    watchlist = "/api/watchlist"
    query = "молоко"
    dismiss = "Припинити стеження"
    confirm = "Підтвердити видалення"
    cancel = "Скасувати"
    dialog = "dialog, [role=dialog], [role=alertdialog]"
    async with open_panel(postgres_dsn, catalog, width=320) as (api, ingress, page):
        _, offer = await seed_bookmark_product(api, clock, catalog)
        collected = catalog.transport.requests.copy()
        await open_products(page, ingress, 1)
        await page.click("#show-saved", "Збережене")
        await page.shown("#bookmarks-view")
        await expect_empty_bookmarks(page)
        assert not await page.js("() => document.querySelector('#watches-view')?.getClientRects().length")

        await assert_bookmark_fits(page, "#show-watches")
        await page.click("#show-watches", "Стеження")
        await page.shown("#watches-view")
        await page.shown("#watch-status")
        assert not await page.js("() => document.querySelector('#bookmarks-view')?.getClientRects().length")
        await page.click("#watch-query")
        await page.call("input", events=[{"type": "text", "text": query}])
        assert await request(api, "GET", watchlist) == []
        await page.click("#watch-add-need")

        await page.until(f"document.querySelector('.watch-row')?.innerText.includes({query!r})")
        row = await page.js("() => document.querySelector('.watch-row').innerText")
        assert "Немає актуальної ціни у вибраних магазинах." in row and "₴" not in row
        need, = await request(api, "GET", watchlist)
        assert (need["kind"], need["title"]) == ("need", query)

        async def open_confirmation():
            await page.click(".watch-row button", dismiss)
            await page.shown(dialog)
            assert await page.js("""([dialog, confirm, cancel]) => {
                const prompt = [...document.querySelectorAll(dialog)].find(node => node.getClientRects().length);
                const name = node => {
                    const ids = node.getAttribute('aria-labelledby');
                    return (ids ? ids.split(/\\s+/).map(id => document.getElementById(id)?.textContent).join(' ')
                        : node.getAttribute('aria-label') ?? node.innerText).trim();
                };
                const title = prompt?.getAttribute('aria-labelledby') ? name(prompt)
                    : prompt?.getAttribute('aria-label') ?? prompt?.querySelector('h2, h3, h4')?.innerText;
                const actions = [...(prompt?.querySelectorAll('button') ?? [])]
                    .filter(node => node.getClientRects().length && !node.disabled).map(name);
                return !!title?.trim() && actions.includes(confirm) && actions.includes(cancel);
            }""", [dialog, confirm, cancel])

        await open_confirmation()
        assert [item["id"] for item in await request(api, "GET", watchlist)] == [need["id"]]
        await page.click(":is(dialog, [role=dialog], [role=alertdialog]) button", cancel)
        await page.until(f"![...document.querySelectorAll({dialog!r})].some(node => node.getClientRects().length)")
        await page.shown(".watch-row")
        assert [item["id"] for item in await request(api, "GET", watchlist)] == [need["id"]]

        await open_confirmation()
        await page.click(":is(dialog, [role=dialog], [role=alertdialog]) button", confirm)
        await page.until("!document.querySelector('.watch-row')")
        assert await request(api, "GET", watchlist) == []

        await page.click("#show-products", "Товари")
        await page.shown("#product-list li button")
        await page.click("#product-list li button", offer.title)
        await page.shown("#watch-product-button")
        await page.click("#bookmark-button")
        await bookmark_state(page, "true")
        assert await request(api, "GET", watchlist) == []

        await page.click("#watch-product-button", "Стежити за товаром")
        async with asyncio.timeout(3):
            while not (watches := await request(api, "GET", watchlist)):
                await asyncio.sleep(0.01)
        product, = watches
        assert (product["kind"], product["product_key"]) == ("product", offer.product_key)
        await page.click("#show-saved", "Збережене")
        await page.click("#show-watches", "Стеження")
        await page.until(f"document.querySelector('.watch-row')?.innerText.includes({offer.title!r})")

        await request(api, "DELETE", f"{watchlist}/{product['id']}", status=204)
        ha_query = "чай"
        await request(api, "POST", watchlist, json={"kind": "need", "query": ha_query})
        await page.click("#show-bookmarks", "Обране")
        await page.until(f"document.querySelector('.bookmark-row')?.innerText.includes({offer.title!r})")
        await page.click("#show-watches", "Стеження")
        await page.until(f"""document.querySelectorAll('.watch-row').length === 1 &&
            document.querySelector('.watch-row').innerText.includes({ha_query!r})""")
        assert catalog.transport.requests == collected


async def test_failed_bookmark_write_does_not_show_success(open_panel, postgres_dsn, clock):
    catalog = Catalogue()
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        async with open_panel(proxy.dsn, catalog) as (api, ingress, page):
            _, offer = await seed_bookmark_product(api, clock, catalog)
            collected = catalog.transport.requests.copy()
            await open_products(page, ingress, 1)
            await page.click("#product-list li button", offer.title)
            await bookmark_state(page, "false")

            await proxy.disconnect()
            await page.click("#bookmark-button")
            await page.until("""/не вдалося/i.test(document.querySelector('#bookmark-status[role=status]')?.innerText)""")
            assert (BOOKMARKS, 503, "no-store") in ingress.responses
            await bookmark_state(page, "false")

            proxy.available = True
            async with asyncio.timeout(15):
                await drive(clock, api.app[DATABASE].wait_ready())
            await page.click("#show-saved")
            await expect_empty_bookmarks(page)
            assert catalog.transport.requests == collected


async def test_deal_views_show_evidence_and_live_policy(open_panel, postgres_dsn, clock):
    catalog = milk_catalogue()
    async with open_panel(postgres_dsn, catalog) as (api, ingress, page):
        stores = await select_search_stores(api, clock, catalog, ["silpo"])
        store = stores["silpo"]
        database = api.app[DATABASE]
        now = clock.now()
        ordinary = [f"Чай чорний, зразок {i:02d}" for i in range(48)]
        for i, title in enumerate(ordinary):
            observed = now - timedelta(seconds=i)
            await database.record_observation(local_offer(store, str(600000 + i), title, observed), observed)
        great, good, fake = "Кава з доведеною вигодою", "Какао з доведеною вигодою", "Цикорій із завищеною знижкою"
        for sku, title, price, old_price in (("610000", great, 80, 125), ("610001", good, 80, None),
                                              ("610002", fake, 95, 150)):
            offer = local_offer(store, sku, title, now - timedelta(minutes=1), price=price, old_price=old_price)
            for days in range(14, 0, -1):
                observed = now - timedelta(days=days)
                prior = 65 if title == good and days == 14 else 100
                await database.record_observation(
                    replace(offer, seen_at=observed, price=Decimal(prior), old_price=None), observed)
            await database.record_observation(offer, offer.seen_at)
        short = "Мед квітковий із короткою історією"
        observed = now - timedelta(days=1)
        await database.record_observation(local_offer(store, "610003", short, observed, category="med-4922"), observed)
        observed = now - timedelta(minutes=1)
        await database.record_observation(
            local_offer(store, "610003", short, observed, category="med-4922", price=40, old_price=160), observed)
        collected = catalog.transport.requests.copy()
        await open_products(page, ingress, 24)
        await wait_for_titles(page, ordinary[:24])
        await page.shown("#product-deal-good")
        assert await page.js("""() => {
            const group = document.querySelector('#product-deal-good').closest('[role=group], fieldset');
            const label = group?.getAttribute('aria-label') ??
                document.getElementById(group?.getAttribute('aria-labelledby'))?.textContent ??
                group?.querySelector('legend')?.textContent;
            return label?.trim() === 'Оцінка знижки' &&
                Array.from(group.querySelectorAll('button'), button => button.textContent.trim()).join('/') ===
                    'Усі/Вигідні/Оманливі';
        }""")

        await page.click("#product-deal-good", "Вигідні")
        await wait_for_titles(page, [great, good])
        assert not await page.js("() => document.querySelector('#product-more').getClientRects().length")
        await page.click("#product-list li button", great)
        await page.focused("#product-detail-heading")
        assert await page.js("""() => {
            const text = document.querySelector('#product-details').innerText;
            return /(?:реальн|фактичн)[^%]*20(?:[,.]0+)?\\s*%/i.test(text) &&
                /заявлен[^%]*36(?:[,.]0+)?\\s*%/i.test(text) &&
                /поріг[^%]*15(?:[,.]0+)?\\s*%/i.test(text) &&
                /днів спостереження:\\s*14|14\\s*дн/i.test(text) &&
                /медіана власної історії/i.test(text);
        }""")
        await page.capture("deal-evidence", 1280, 720, slice_="pp3")
        await page.click("#product-back")
        await wait_for_titles(page, [great, good])
        await page.click("#product-deal-fake", "Оманливі")
        await wait_for_titles(page, [fake])
        await page.click("#product-deal-all", "Усі")
        await wait_for_titles(page, ordinary[:24])
        await page.choose("#product-category", "honey", "Категорія")
        await wait_for_titles(page, [short])
        await page.click("#product-list li button", short)
        await page.focused("#product-detail-heading")
        assert await page.js("""() => /мало історії: 1 із 14/i.test(
            document.querySelector('#product-details').innerText)""")
        await page.click("#product-back")
        await wait_for_titles(page, [short])
        await page.choose("#product-category", "", "Категорія")
        await wait_for_titles(page, ordinary[:24])
        await page.click("#product-deal-good", "Вигідні")
        await wait_for_titles(page, [great, good])

        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        await update_product_policy(api, min_real_discount=50)
        await page.back()
        await page.shown("#product-section")
        await wait_for_titles(page, [])
        await page.until("""!document.querySelector('#product-more').getClientRects().length &&
            /немає|не знайден|без збіг/i.test(document.querySelector('#product-status').innerText)""")
        await page.click("#show-recipes")
        await page.shown("#recipe-search")
        await update_product_policy(api, products_enabled=False)
        await page.back()
        await page.until("!document.querySelector('[data-route=products]').getClientRects().length")
        assert not await page.js("() => document.querySelector('#product-deal-good').getClientRects().length")
        await page.shown("#recipe-search")
        assert catalog.transport.requests == collected
        assert not ingress.search_queries
