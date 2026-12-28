"""Шлях адміністратора через ingress в ABKit, без зовнішніх покупок чи кабінетів."""

from datetime import timedelta

import pytest

from price_radar.app.server import DATABASE

from test_account_purchases import checkbox_text, item, order
from test_price_collection import Catalogue
from test_product_panel_browser import local_offer, open_panel
from test_receipt_import import PUBLIC, REMOTE, receipt
from test_silpo_account import login, run, serve_silpo

pytestmark = pytest.mark.browser


async def open_receipts(ingress, page):
    await page.call("goto", url=str(ingress.url))
    await page.until("location.hash === '#products'")
    assert not any(path.startswith('/api/receipts') for _, path in ingress.requests)
    await page.click("#show-more")
    await page.shown("#show-receipts")
    await page.click("#show-receipts", "Чеки")
    await page.shown("#receipts-overview")


async def enter_text(page, selector, text):
    await page.click(selector)
    await page.call("input", events=[{"type": "text", "text": text}])


@pytest.mark.parametrize("width", [320, 1280])
async def test_receipt_import_and_linked_account_navigation(open_panel, postgres_dsn, clock, width):
    catalog = Catalogue()
    first = receipt(clock.today(), 11, "Сир 200 г 44.00 А", "Сир 200 г 44.00 А")
    second = receipt(clock.today() - timedelta(days=2), 12, "Сир 200 г 40.00 А")
    catalog.responses[REMOTE] = checkbox_text(second)
    async with open_panel(postgres_dsn, catalog, width=width) as (_, ingress, page):
        await open_receipts(ingress, page)
        await page.shown("#receipts-empty")
        await page.click("#receipts-sync", "Підключити Сільпо")
        await page.shown("#account-section")
        await page.click("#account-receipts")
        await page.shown("#receipts-empty")
        await page.click("#receipts-import > summary")
        await enter_text(page, "#receipts-text", first)
        await page.click("#receipts-import-submit")
        await page.shown("#receipts-list summary")
        assert await page.js("() => !document.querySelector('#receipts-text').value")
        await page.shown("#receipts-products-empty")
        await enter_text(page, "#receipts-text", first)
        await page.click("#receipts-import-submit")
        await page.until("document.querySelector('#receipts-import-status').innerText.includes('уже додано')")
        await page.choose("#receipts-import-kind", "url", "Спосіб імпорту")
        await enter_text(page, "#receipts-url", PUBLIC)
        await page.click("#receipts-import-submit")
        await page.shown("#receipts-products li")
        await page.until("document.querySelectorAll('#receipts-list details').length === 2")
        assert await page.js("""() => {
            const top = document.querySelector('#receipts-products').innerText;
            return top.includes('Сир 200 г') && top.includes('Різних чеків: 2') &&
                !document.querySelector('#receipts-url').value && !document.body.innerText.includes('1234567890') &&
                !location.href.includes('checkbox') && document.documentElement.scrollWidth <= innerWidth;
        }""")
        assert catalog.transport.requests.count(REMOTE) == 1
        await page.click("#receipts-import > summary")
        await page.click("#receipts-list summary")
        await page.shown("#receipts-list details[open] .receipt-items")
        assert await page.js("() => document.querySelector('.receipt-items').innerText.includes('44,00')")
        await page.capture("import", width, 720, slice_="receipts")
        await page.click("#receipts-import > summary")
        await enter_text(page, "#receipts-url", PUBLIC)
        await page.click("#show-products")
        await page.shown("#product-section")
        assert await page.js("""() => !document.querySelector('#receipts-url').value &&
            !document.querySelector('#receipts-products').textContent && !document.querySelector('#receipts-list').textContent""")


@pytest.mark.parametrize("width", [320, 1280])
async def test_account_pull_shows_categories_and_pages_without_losing_totals(
    open_client, open_panel, postgres_dsn, tmp_path, clock, width,
):
    async with serve_silpo() as (fake, base):
        api = await open_client(postgres_dsn, data_dir=tmp_path, panel_port=0, browser_fallback=False, silpo_base_url=base)
        async with open_panel(postgres_dsn, None, width=width, api=api) as (_, ingress, page):
            await login(api, clock)
            title = "Гречка ядриця 800 г"
            await api.app[DATABASE].remember_products([local_offer(
                {"chain": "silpo", "store_id": "store"}, "321", title, clock.now(), category="grechka-4872",
            )])
            fake.orders = [order(clock.today() - timedelta(days=n), f"shop-{n}", item(321, title, 38 + n))
                           for n in range(10)]
            fake.online_orders = [order(clock.today() - timedelta(days=11), "online-1", item(321, title, 53))]
            await open_receipts(ingress, page)
            await page.shown("#receipts-empty")
            await page.click("#receipts-sync", "Підтягнути чеки")
            await run(clock, page.until("document.querySelector('#receipts-categories').innerText.includes('Гречка')",
                                        timeout=12))
            assert await page.js("""() => document.querySelector('#receipts-sync-status').innerText.includes('завершено') &&
                document.querySelector('#receipts-products').innerText.includes('Різних чеків: 11') &&
                document.querySelector('#receipts-categories').innerText.includes('Різних чеків: 11') &&
                document.querySelector('#receipts-page').innerText.includes('1–10 з 11') &&
                document.documentElement.scrollWidth <= innerWidth""")
            await page.capture("account", width, 720, slice_="receipts")
            await page.click("#receipts-next")
            await page.until("document.querySelector('#receipts-page').innerText.includes('11–11 з 11')")
            assert await page.js("""() => document.querySelector('#receipts-list').innerText.includes('53,00') &&
                document.querySelector('#receipts-products').innerText.includes('Різних чеків: 11') &&
                document.querySelector('#receipts-next').disabled""")
            await page.click("#receipts-previous")
            await page.until("document.querySelector('#receipts-page').innerText.includes('1–10 з 11')")
            await page.click("#receipts-categories button", "Правило збору")
            await page.focused("#scope-buckwheat")
            assert await page.js("""() => document.querySelector('#catalog-admin').open &&
                document.querySelector('#scope-save').disabled && document.querySelector('#scope-buckwheat').value === 'inherit' &&
                document.querySelector('input[name=mode]:checked').value === 'all' &&
                !location.href.includes('buckwheat')""")
            assert not any(method == "POST" and path == "/products/catalog/settings" for method, path in ingress.requests)
            await page.back()
            await page.shown("#receipts-overview")
            await page.click("#show-products")
            await page.shown("#scope-buckwheat")
            await page.choose("#scope-buckwheat", "exclude", "Гречка")
            await page.until("!document.getElementById('scope-save').disabled")
            await page.back()
            await page.shown("#receipts-overview")
            await page.click("#receipts-categories button", "Правило збору")
            await page.focused("#scope-buckwheat")
            assert await page.js("""() => document.querySelector('#scope-buckwheat').value === 'exclude' &&
                !document.querySelector('#scope-save').disabled && document.documentElement.scrollWidth <= innerWidth""")
            assert ("POST", "/products/catalog/settings") not in ingress.requests
            await page.back()
            await page.shown("#receipts-overview")
            await page.back()
            await page.shown("#product-section")
            assert ingress.requests.count(("POST", "/api/accounts/silpo/sync")) == 1
