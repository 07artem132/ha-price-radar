from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.online.service import OnlineService
from price_radar.app.server import DATABASE

from test_online_service import MAU, MAU_URL, PROM, PROM_STOREFRONT, ROLE, _response, _target
from test_media import png
from test_price_collection import Catalogue
from test_store_discovery import drive
from test_product_panel_browser import (
    cart_count, fill_cart_input, local_offer, open_cart, open_panel, open_products, reload_cart, select_search_stores,
)

pytestmark = pytest.mark.browser
SELECTION = "/products/catalog/online/selection"
BASKET = "/products/catalog/online/basket"


async def permit_public_host(host):
    assert host in {"maudau.com.ua", "prom.ua", "welvart.prom.ua", "rozetka.com.ua"}


async def screenshot(page, width, name, selector):
    await page.js("selector => document.querySelector(selector).scrollIntoView({block: 'start'})", selector)
    assert await page.js("width => innerWidth === width && document.documentElement.scrollWidth === width", width)
    await page.capture(name, width, 720, slice_="catalog-online")


@pytest.mark.parametrize("width", [320, 1280])
async def test_maudau_category_and_product_are_selected_without_card_requests(open_panel, postgres_dsn, clock, width):
    catalog = Catalogue()
    image = "https://image.maudau.com.ua/webp/size/md/products/a9/b9/5a/a9b95a4ffc36faa6dbd48f507feb32f5.jpg"
    catalog.responses['GET', image] = png('green')
    section = "tualetnyi-papir/kilkist_rulonivupakovok=32-sht-9"
    url = f"https://maudau.com.ua/category/{section}"
    transport = ReplayTransport({("GET", url): _response("maudau/category.html")})
    roles = ReplayTransport({ROLE: HttpResponse(204, b"", {})})
    service = None

    def options(app):
        nonlocal service
        service = OnlineService(app[DATABASE], HttpClient(transport, clock, MemoryPauseStore()), clock)
        return {"catalog_access": CatalogAccess(roles, "synthetic-token"), "online_service": service}

    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await page.click("#online-catalog > summary")
        await page.click("#online-selection > summary")
        await page.until("!document.querySelector('#online-target-fields').disabled")
        await page.choose("#online-target-form select[name=source]", "maudau", "Джерело")
        await fill_cart_input(page, "#online-target-form input[name=key]", MAU_URL)
        await fill_cart_input(page, "#online-target-form input[name=category]", MAU_URL)
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelector('#online-selection-status').innerText.includes('Перевірте адресу')")
        await fill_cart_input(page, "#online-target-form input[name=category]", url)
        await screenshot(page, width, "maudau-item", "#online-target-form")
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelector('.online-target-row')?.innerText.includes('Ціль ще не збережена')")
        assert await page.js("""(key, section) => {
            const row = document.querySelector('.online-target-row');
            return row.querySelector('h3').innerText.startsWith('tualetnyi-papir-smarahd') &&
                !row.innerText.includes(key) && !row.innerText.includes(section);
        }""", MAU, section)
        await page.choose("#online-target-form select[name=kind]", "category", "Тип цілі")
        await fill_cart_input(page, "#online-target-form input[name=key]", url + "?utm_source=sample#products")
        await screenshot(page, width, "maudau-group", "#online-target-form")
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelectorAll('.online-target-row').length === 2")
        await page.click("#online-selection-save")
        await page.until("document.querySelector('#online-selection-status').innerText.includes('збережено в Home Assistant')")
        job, = await service.jobs(clock.today())
        assert not transport.requests
        assert (await service.run(job, budget=permit_public_host))["accepted"] == 1
        await page.click("#online-refresh")
        await page.until("document.querySelector('#online-offers').innerText.includes('Категорія: Туалетний папір')")
        await page.until("document.querySelectorAll('.online-target-row')[1]?.innerText.includes('Спільна сторінка')")
        await screenshot(page, width, "shared-page", "#online-targets")
        assert await page.js("""(key, section, day) => {
            const [product, group] = document.querySelectorAll('.online-target-row');
            return product.querySelector('h3').innerText.includes('Каховинська папірня Смарагд') &&
                group.querySelector('h3').innerText === 'Туалетний папір' &&
                product.innerText.includes('MAUDAU · Товар') && group.innerText.includes('MAUDAU · Категорія') &&
                product.innerText.includes('Прийнято: 1') && group.innerText.includes('Прийнято: 2') &&
                product.querySelector('time')?.dateTime === day && group.querySelector('time')?.dateTime === day &&
                !product.innerText.includes(key) && !group.innerText.includes(section) &&
                [product, group].every(row => !row.innerText.includes('Поза вибором: 0')) &&
                group.getBoundingClientRect().bottom - product.getBoundingClientRect().top < 440;
        }""", MAU, section, job.window_day.isoformat())

        before_details = list(ingress.requests)
        summary = ".online-target-row:nth-child(2) details > summary"
        await page.js("selector => document.querySelector(selector).focus()", summary)
        await page.key("Enter")
        await page.until("document.querySelector('.online-target-row:nth-child(2) details')?.open")
        assert await page.js("""(section, width) => {
            const details = document.querySelector('.online-target-row:nth-child(2) details');
            return [`Повний ключ: ${section}`, 'Розділ: Туалетний папір', 'Зона збору: ua',
                'Фільтр: kilkist_rulonivupakovok=32-sht-9', 'додаткових запитів: 0', 'Оглянуто: 3',
                'Прийнято: 2', 'Поза вибором: 0', 'Не з’ясовано: 1', 'incomplete_source_evidence'
            ].every(text => details.innerText.includes(text)) && document.documentElement.scrollWidth === width;
        }""", section, width)
        await page.key("Enter")
        await page.until("!document.querySelector('.online-target-row:nth-child(2) details').open")
        assert await page.js("""() => {
            const periods = [...document.querySelectorAll('.online-coverage')];
            return periods.length === 2 && periods.every((row, index) =>
                !row.open && row.innerText.includes('Запитів: 1 · Без повного підтвердження: 1') &&
                row.innerText.includes(index ? 'Покриття за 30 днів' : 'Покриття за 7 днів'));
        }""")
        await page.click(".online-coverage > summary")
        assert await page.js("""() => {
            const [week, month] = document.querySelectorAll('.online-coverage');
            return week.open && !month.open && week.innerText.includes('Часткова вибірка') &&
                week.innerText.includes('Спільна сторінка · додаткових запитів: 0') &&
                week.innerText.includes('Оглянуто: 3') && week.innerText.includes('Оглянуто: 1') &&
                week.innerText.includes('Повних онлайн-обходів не підтверджено');
        }""")
        assert ingress.requests == before_details
        assert transport.requests == [("GET", url)]
        assert await page.js("""url => {
            const row = document.querySelector('#online-offers [data-state=fresh]');
            const link = row.querySelector('h3 a');
            const img = row.querySelector('img');
            return link?.href === url && link.target === '_blank' && link.relList.contains('noreferrer') &&
                new URL(img.src).origin === location.origin && img.src.includes('/products/photo/') &&
                !document.querySelector('#online-offers [data-state=unavailable] :is(a, img)');
        }""", MAU_URL)
        assert ('GET', image) not in catalog.transport.requests
        await page.click('#online-photos')
        await page.js("() => document.querySelector('#online-offers').scrollIntoView({block: 'start'})")
        await drive(clock, page.until("document.querySelector('#online-offers img.ready')?.naturalWidth > 0"))
        assert catalog.transport.requests.count(('GET', image)) == 1
        await screenshot(page, width, "maudau-result", "#online-offers")
        await page.click('#online-photos')
        await page.click('#online-refresh')
        await page.until("document.querySelector('#online-offers img.ready')?.naturalWidth > 0")
        assert catalog.transport.requests.count(('GET', image)) == 1


@pytest.mark.parametrize("width", [320, 1280])
async def test_prom_listing_category_and_scope_draft_survive_each_other(open_panel, postgres_dsn, clock, width):
    catalog = Catalogue()
    transport = ReplayTransport({
        ("GET", PROM_STOREFRONT): _response("prom/category.html"),
        ("GET", PROM): _response("prom/retail-and-wholesale.html"),
    })
    roles = ReplayTransport({ROLE: HttpResponse(204, b"", {})})
    service = None

    def options(app):
        nonlocal service
        service = OnlineService(app[DATABASE], HttpClient(transport, clock, MemoryPauseStore()), clock)
        return {"catalog_access": CatalogAccess(roles, "synthetic-token"), "online_service": service}

    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await page.click("#catalog-admin > summary")
        await page.until("document.getElementById('scope-summary').textContent === 'Усі категорії'")
        await page.click('#catalog-scope input[value=selected]')
        await page.until("document.getElementById('scope-summary').textContent.includes('немає дозволених')")
        await page.click('#scope-tree button', 'Чай та кава')
        await page.choose('#scope-tea', 'include', 'Чай')
        await page.until("!document.getElementById('scope-save').disabled")
        await page.click("#online-catalog > summary")
        await page.click("#online-selection > summary")
        await page.until("!document.querySelector('#online-target-fields').disabled")
        await page.choose("#online-target-form select[name=source]", "prom", "Джерело")
        await page.choose("#online-target-form select[name=kind]", "listing", "Тип цілі")
        await fill_cart_input(page, "#online-target-form input[name=key]", "1357829570")
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelector('#online-selection-status').innerText.includes('Перевірте адресу')")
        await fill_cart_input(page, "#online-target-form input[name=category]", PROM_STOREFRONT)
        await screenshot(page, width, "prom-group", "#online-target-form")
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelector('.online-target-row')?.innerText.includes('1357829570')")
        await fill_cart_input(page, "#online-target-form input[name=key]", PROM)
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelectorAll('.online-target-row').length === 2")
        assert await page.js("""(listing, section) => {
            const [number, link] = document.querySelectorAll('.online-target-row');
            return number.querySelector('h3').innerText === '1357829570' &&
                link.querySelector('h3').innerText.includes('prom.ua') &&
                link.querySelector('h3').innerText.includes('1357829570') &&
                !link.innerText.includes(listing) && !number.innerText.includes(section);
        }""", PROM, PROM_STOREFRONT)
        await page.click(".online-target-row:nth-child(2) details > summary")
        await page.shown(".online-target-row:nth-child(2) details[open] > p")
        assert await page.js("""listing =>
            document.querySelector('.online-target-row:nth-child(2) details[open]').innerText.includes(listing)
        """, PROM)
        await page.click("#online-selection-save")
        await page.until("document.querySelector('#scope-online')?.innerText.includes('До перевірки: 1 з 2')")
        assert await page.js("() => document.querySelector('#scope-online').innerText.includes('Без підтвердженої категорії: 1')")
        assert await page.js("() => document.querySelector('#scope-tea').value === 'include' && !document.querySelector('#scope-save').disabled")
        await screenshot(page, width, "scope-online", "#scope-impact")
        assert len(await service.jobs(clock.today())) == 2
        await page.click("#scope-save")
        await page.until("document.getElementById('scope-save-status').textContent.includes('збережено')")
        await page.until("document.querySelector('.online-target-row:nth-child(2)').innerText.includes('На паузі. Додайте оголошення')")
        assert await page.js("""listing => {
            const row = document.querySelector('.online-target-row:nth-child(2)');
            return !row.innerText.includes(listing) && !row.innerText.includes('missing_category');
        }""", PROM)
        assert not transport.requests
        job, = await service.jobs(clock.today())
        assert job.selection.target.category == PROM_STOREFRONT
        assert (await service.run(job, budget=permit_public_host))["accepted"] == 1
        await page.click("#online-refresh")
        await page.until("document.querySelector('#online-offers').innerText.includes('Категорія: Чай')")
        assert transport.requests == [("GET", PROM_STOREFRONT), ("GET", PROM)]
        await screenshot(page, width, "scope-saved", "#online-targets")


@pytest.mark.parametrize("width", [320, 1280])
async def test_rozetka_pasted_cards_keep_sellers_separate_and_pause_without_section(
    open_panel, postgres_dsn, clock, width,
):
    first = "https://rozetka.com.ua/ua/611213699/p611213699/"
    second = "https://rozetka.com.ua/ua/644332730/p644332730/"
    section = "https://rozetka.com.ua/ua/rybnye-konservy-i-moreprodukty/c4628075/producer=banga/"
    catalog = Catalogue()
    image = "https://content1.rozetka.com.ua/goods/images/base_action/676492201.jpg"
    catalog.responses["GET", image] = png("green")
    transport = ReplayTransport({
        ("GET", section): _response("rozetka/category.html"),
        ("GET", first): _response("rozetka/banga.html"),
        ("GET", second): _response("rozetka/other.html"),
    })
    roles = ReplayTransport({ROLE: HttpResponse(204, b"", {})})
    service = None

    def options(app):
        nonlocal service
        service = OnlineService(app[DATABASE], HttpClient(transport, clock, MemoryPauseStore()), clock)
        return {"catalog_access": CatalogAccess(roles, "synthetic-token"), "online_service": service}

    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await page.click("#online-catalog > summary")
        await page.click("#online-selection > summary")
        await page.until("!document.querySelector('#online-target-fields').disabled")
        await page.choose("#online-target-form select[name=source]", "rozetka", "Джерело")
        assert await page.js("""() => {
            const [item] = document.querySelector('#online-target-form select[name=kind]').options;
            const hint = document.querySelector('#online-target-hint').innerText;
            return item.value === 'product' && item.index === 0 && item.parentElement.options.length === 1 &&
                ['першій видимій сторінці', 'картку', 'продавця', 'обмеження'].every(text => hint.includes(text));
        }""")

        key_input = "#online-target-form input[name=key]"
        section_input = "#online-target-form input[name=category]"
        submit = "#online-target-form button[type=submit]"
        await fill_cart_input(page, key_input, first.replace("rozetka.com.ua/", "rozetka.com.ua.invalid/"))
        await page.click(submit)
        await page.until("document.querySelector('#online-selection-status').innerText.includes('Перевірте адресу')")
        await fill_cart_input(page, key_input, first.rstrip("/") + "?utm_source=sample#reviews")
        await fill_cart_input(page, section_input, section.replace("https://", "https://user@"))
        await page.click(submit)
        assert await page.js("""() => !document.querySelector('.online-target-row') &&
            document.querySelector('#online-selection-status').innerText.includes('Перевірте адресу')""")

        await fill_cart_input(page, section_input, section.rstrip("/") + "?sort=sample#products")
        await screenshot(page, width, "rozetka-item", "#online-target-form")
        await page.click(submit)
        await page.until("document.querySelector('.online-target-row')?.innerText.includes('Ціль ще не збережена')")
        assert await page.js("""() => {
            const row = document.querySelector('.online-target-row');
            return row.querySelector('h3').innerText === 'Товар №611213699' &&
                row.innerText.includes('Rozetka · Товар') && row.innerText.includes('Розділ додано') &&
                !row.innerText.includes('https://');
        }""")
        await fill_cart_input(page, key_input, second)
        await page.click(submit)
        await page.until("document.querySelectorAll('.online-target-row').length === 2")
        assert ("PUT", SELECTION) not in ingress.requests
        await page.click("#online-selection-save")
        await page.until("document.querySelector('#online-selection-status').innerText.includes('збережено в Home Assistant')")
        saved = (await service.selection())["targets"]
        assert [(target["key"], target.get("category")) for target in saved] == [(first, section), (second, None)]
        assert not transport.requests

        jobs = {job.selection.target.key: job for job in await service.jobs(clock.today())}
        for key in (first, second):
            assert (await drive(clock, service.run(jobs[key], budget=permit_public_host)))["accepted"] == 1
        await page.click("#online-refresh")
        await page.until("document.querySelectorAll('#online-offers [data-state=fresh]').length === 2")
        await page.until("""[...document.querySelectorAll('.online-target-row h3')].every(
            heading => heading.innerText.includes('Шпроти Banga в олії 160 г'))""")
        assert await page.js("""(first, second) => {
            const offers = [...document.querySelectorAll('#online-offers [data-state=fresh]')];
            const [firstTarget, secondTarget] = document.querySelectorAll('.online-target-row');
            return firstTarget.innerText.includes('№611213699') && secondTarget.innerText.includes('№644332730') &&
                [[first, 'fantazyagurmana', '165,00'], [second, 'apettarum', '141,00']]
                .every(([url, seller, price]) => {
                    const row = offers.find(item => item.querySelector('h3 a')?.href === url);
                    return row?.innerText.includes(`Продавець: ${seller}`) && row.innerText.includes(price) &&
                        !row.innerText.includes('shop:');
                });
        }""", first, second)
        assert transport.requests == [("GET", section), ("GET", first), ("GET", second)]
        await screenshot(page, width, "rozetka-sellers", "#online-offers")
        assert ("GET", image) not in catalog.transport.requests
        await page.click("#online-photos")
        for position in (1, 2):
            selector = f"#online-offers > li:nth-child({position})"
            await page.js("s => document.querySelector(s).scrollIntoView({block: 'start'})", selector)
            await drive(clock, page.until(f"document.querySelector('{selector} img.ready')?.naturalWidth > 0"))
        assert catalog.transport.requests.count(("GET", image)) == 1

        await page.click("#catalog-admin > summary")
        await page.until("document.getElementById('scope-summary').textContent === 'Усі категорії'")
        await page.click('#catalog-scope input[value=selected]')
        await fill_cart_input(page, "#scope-search", "Рибні консерви")
        await page.choose("#scope-canned_fish", "include", "Рибні консерви")
        await page.until("!document.getElementById('scope-save').disabled")
        assert await page.js("""() => [...document.querySelectorAll('#scope-online dl > div')].some(row =>
            ['Rozetka', 'До перевірки: 1 з 2', 'Без підтвердженої категорії: 1'].every(text => row.innerText.includes(text)))""")
        await page.click("#scope-save")
        await page.until("document.getElementById('scope-save-status').textContent.includes('збережено')")
        await page.until("""document.querySelector('.online-target-row:nth-child(2)')?.innerText.includes(
            'На паузі. Додайте товар із посиланням на розділ Rozetka')""")
        assert not await page.js("() => document.querySelector('.online-target-row:nth-child(2)').innerText.includes('missing_category')")
        assert transport.requests == [("GET", section), ("GET", first), ("GET", second)]
        await screenshot(page, width, "rozetka-scope", "#online-targets")


@pytest.mark.parametrize("width", [320, 1280])
async def test_online_target_zones_distinguish_equal_names_and_removal_restores_focus(
    open_panel, postgres_dsn, clock, width,
):
    catalog = Catalogue()
    transport = ReplayTransport({})
    roles = ReplayTransport({ROLE: HttpResponse(204, b"", {})})

    def options(app):
        service = OnlineService(app[DATABASE], HttpClient(transport, clock, MemoryPauseStore()), clock)
        return {"catalog_access": CatalogAccess(roles, "synthetic-token"), "online_service": service}

    source = "#online-target-form select[name=source]"
    remove = ".online-target-row button"
    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await page.click("#online-catalog > summary")
        await page.click("#online-selection > summary")
        await page.until("!document.querySelector('#online-target-fields').disabled")
        await page.until("document.querySelector('#online-list-status').innerText.includes('немає опублікованих')")
        before_draft = list(ingress.requests)
        await page.choose(source, "maudau", "Джерело")
        for zone in ("ua", "kyiv"):
            await fill_cart_input(page, "#online-target-form input[name=zone]", zone)
            await fill_cart_input(page, "#online-target-form input[name=key]", MAU_URL)
            await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelectorAll('.online-target-row').length === 2")
        assert await page.js("""(width, key) => {
            const [ua, kyiv] = document.querySelectorAll('.online-target-row');
            return ua.querySelector('h3').innerText === kyiv.querySelector('h3').innerText &&
                [[ua, 'ua'], [kyiv, 'kyiv']].every(([row, zone]) => {
                    const label = row.querySelector('button').getAttribute('aria-label');
                    return row.innerText.includes(`Зона: ${zone}`) && !row.innerText.includes(key) &&
                        label.startsWith('Вилучити') && label.includes(`зона ${zone}`);
                }) && document.documentElement.scrollWidth === width;
        }""", width, MAU)
        await page.click(".online-target-row:first-child button")
        await page.focused(remove)
        assert await page.js("""selector => document.activeElement.getAttribute('aria-label').includes('зона kyiv') &&
            document.querySelectorAll(selector).length === 1
        """, remove)
        await page.key("Enter")
        await page.focused(source)
        await page.until("!document.querySelector('.online-target-row')")
        assert ingress.requests == before_draft
        assert not transport.requests


@pytest.mark.parametrize("width", [320, 1280])
async def test_online_portal_persists_selected_targets_and_keeps_stale_prices_separate(
    open_panel, postgres_dsn, clock, width,
):
    catalog = Catalogue()
    transport = ReplayTransport({("GET", MAU_URL): _response("maudau/product.html")})
    roles = ReplayTransport({ROLE: HttpResponse(204, b"", {})})

    def options(app):
        nonlocal service
        service = OnlineService(app[DATABASE], HttpClient(transport, clock, MemoryPauseStore()), clock)
        return {"catalog_access": CatalogAccess(roles, "synthetic-token"), "online_service": service}

    service = None
    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await page.click("#online-catalog > summary")
        await page.until("document.querySelector('#online-sources [data-source=rozetka]')?.textContent.includes('Вибірковий збір')")
        await screenshot(page, width, "first-screen", "#online-catalog")
        assert await page.js("""() => {
            const editor = document.querySelector('#online-selection > summary');
            const rect = editor.getBoundingClientRect();
            return editor.contains(document.elementFromPoint(rect.left + rect.width / 2, rect.top + rect.height / 2));
        }""")
        await page.click("#online-source-details > summary")
        assert not await page.js("() => document.querySelector('#online-sources [data-source=rozetka]').innerText.includes('HTTP 403')")
        await page.until("document.querySelector('#online-sources [data-source=olx]')?.innerText.includes('лише для власних оголошень')")
        await page.click("#online-source-details > summary")
        await page.click("#online-selection > summary")
        await page.until("!document.querySelector('#online-target-fields').disabled")
        await page.choose("#online-target-form select[name=source]", "maudau", "Джерело")
        await fill_cart_input(page, "#online-target-form input[name=zone]", "kyiv")
        await fill_cart_input(page, "#online-target-form input[name=key]", MAU_URL.replace(".ua/", ".ua.invalid/"))
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelector('#online-selection-status').innerText.includes('Перевірте адресу')")
        assert await page.js("() => !document.querySelector('.online-target-row')")
        await fill_cart_input(page, "#online-target-form input[name=key]", MAU_URL + "?utm_source=sample#product")
        await page.click("#online-target-form button[type=submit]")
        await page.until("document.querySelector('.online-target-row')?.innerText.includes('Ціль ще не збережена')")
        assert ("PUT", SELECTION) not in ingress.requests
        await page.click("#online-selection-save")
        await page.until("document.querySelector('#online-selection-status').innerText.includes('збережено в Home Assistant')")
        assert not transport.requests

        # Let a real worker execute the saved target, with only the public provider response replayed.
        saved, = (await service.selection())["targets"]
        assert (saved["source"], saved["kind"], saved["key"], saved["zone"]) == ("maudau", "product", MAU, "kyiv")
        job, = await service.jobs(clock.today() - timedelta(days=1))

        assert (await service.run(job, budget=permit_public_host))["status"] == "observed"
        await page.click("#online-refresh")
        await page.until("document.querySelector('#online-offers [data-state=fresh]')?.innerText.includes('Поточна ціна товару')")
        await page.until("document.querySelector('#online-targets').innerText.includes('Позиції зі зрізу підтверджено')")
        assert await page.js("() => [7, 30].every(n => document.querySelector('#online-targets').innerText.includes(`Покриття за ${n} днів`))")
        await screenshot(page, width, "selection", "#online-selection")

        clock.advance(timedelta(hours=24))
        await page.click("#online-refresh")
        await page.until("document.querySelector('#online-offers [data-state=stale]')?.innerText.includes('Архівна ціна')")
        assert not await page.js("() => document.querySelector('#online-offers').innerText.includes('Поточна ціна')")
        assert transport.requests == [("GET", MAU_URL)]
        assert [method for method, path in ingress.requests if path == SELECTION and method != "GET"] == ["PUT"]
        assert await page.js("() => !document.querySelector('#online-offers :is(a, img)') && "
                             "document.querySelector('#online-photos').parentElement.hidden")
        await screenshot(page, width, "archived", "#online-offers")
        await page.click("#catalog-admin > summary")
        await page.until("document.getElementById('scope-summary').textContent === 'Усі категорії'")
        await page.click('#catalog-scope input[value=selected]')
        await page.until("!document.getElementById('scope-save').disabled")
        await page.click("#scope-save")
        await page.until("document.getElementById('scope-save-status').textContent.includes('збережено')")
        await page.until("document.querySelector('#online-list-status').innerText.includes('немає опублікованих пропозицій')")
        assert (await service.selection())["targets"][0]["key"] == MAU
        assert transport.requests == [("GET", MAU_URL)]


@pytest.mark.parametrize("width", [320, 1280])
async def test_published_product_compares_local_price_without_refresh_or_watch(
    open_panel, open_client, postgres_dsn, clock, tmp_path, width,
):
    from test_online_basket_route import _published_tin

    api, transport, service, replay, _ = await _published_tin(open_client, postgres_dsn, clock, tmp_path)
    before = list(transport.requests)
    async with open_panel(postgres_dsn, None, width=width, api=api,
                          panel_options=lambda app: {"online_service": service}) as (_, ingress, page):
        await open_products(page, ingress, 1)
        await page.click("#product-list button", "Шпроти в олії 190 г")
        await page.focused("#product-detail-heading")
        await page.click("#product-online-comparison > summary")
        await page.click("#product-online-submit")
        await page.until("document.querySelector('#product-online-status').innerText === 'Розрахунок завершено.'")
        assert await page.js("""() => {
            const local = document.querySelector('#product-online-result [data-mode=local]');
            return /Повна сума: 149,00/.test(local.innerText) && document.documentElement.scrollWidth <= innerWidth;
        }""")
        await fill_cart_input(page, "#cart-product-quantity", "2")
        await page.click("#cart-add-product")
        await page.until("document.querySelector('#cart-count')?.innerText === '1'")
        await open_cart(page)
        await cart_count(page, 1)
        await reload_cart(page)
        await cart_count(page, 1)
        await page.click("#cart-online-comparison > summary")
        await page.click("#cart-online-submit")
        await page.until("/298,00/.test(document.querySelector('#cart-online-result [data-mode=local]')?.innerText)")
        assert await page.js("() => document.documentElement.scrollWidth <= innerWidth")
        assert transport.requests == before and not replay.requests


@pytest.mark.parametrize("width", [320, 1280])
async def test_product_and_saved_cart_compare_without_sending_purchase_or_inventing_delivery(
    open_panel, postgres_dsn, clock, width,
):
    catalog = Catalogue()
    replay = _response("prom/retail-and-wholesale.html")
    replay = replace(replay, body=replay.body.replace(b'"value":"14","unitCode"', b'"value":"12","unitCode"')
                     .replace(b'"minimumOrderQuantity":"14"', b'"minimumOrderQuantity":"12"'))
    transport = ReplayTransport({("GET", PROM): replay})
    service = None

    def options(app):
        nonlocal service
        service = OnlineService(app[DATABASE], HttpClient(transport, clock, MemoryPauseStore()), clock)
        return {"online_service": service}

    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (api, ingress, page):
        store = (await select_search_stores(api, clock, catalog, ["metro"]))["metro"]
        await service.save_selection({"revision": 0, "targets": [_target("prom", PROM, kind="listing", zone="ukraine")]})
        job, = await service.jobs(clock.today())
        assert (await service.run(job, budget=permit_public_host))["status"] == "observed"
        online, = (await service.read(source="prom"))["offers"]
        offer = replace(local_offer(store, "basket-tea", online["title"], clock.now(), price=400),
                        sale_kind="piece", stock_qty=Decimal(20))
        await api.app[DATABASE].record_observation(offer, offer.seen_at)
        collected = catalog.transport.requests.copy()
        await open_products(page, ingress, 1)
        await page.click("#product-list button", offer.title)
        await page.focused("#product-detail-heading")
        await page.click("#product-online-comparison > summary")
        await page.click("#product-online-submit")
        await page.until("document.querySelector('#product-online-status').innerText === 'Розрахунок завершено.'")
        assert await page.js("""() => {
            const results = document.querySelector('#product-online-result');
            return /Повна сума: 400,00/.test(results.querySelector('[data-mode=local]').innerText) &&
                results.querySelector('[data-mode=online]').innerText.includes('Бракує позицій');
        }""")
        await page.click("#product-online-picker > summary")
        await page.until("document.querySelectorAll('#product-online-listing option').length === 2")
        await page.choose("#product-online-listing", online["product_key"], "Онлайн-пропозиція")
        await page.click("#product-online-verified")
        await fill_cart_input(page, "#product-online-stock", "20")
        await page.js("""time => {
            const input = document.querySelector('#product-online-valid_until');
            const local = new Date(time);
            local.setMinutes(local.getMinutes() - local.getTimezoneOffset());
            input.value = local.toISOString().slice(0, 16);
            input.dispatchEvent(new Event('change', {bubbles: true}));
        }""", (clock.now() + timedelta(minutes=10)).isoformat())
        await page.click("#product-online-match")
        await page.until("document.querySelector('#product-online-picker ul').innerText.includes('Стан, комплект і залишок ввів користувач')")
        await page.click("#product-online-picker > summary")
        await fill_cart_input(page, "#product-online-destination", "Київ")
        await page.choose("#product-online-method", "branch", "Спосіб отримання")
        await page.choose("#product-online-payment", "prepaid", "Спосіб оплати")
        await fill_cart_input(page, "#product-online-quantity", "11")
        assert not await page.js("() => document.querySelector('#product-online-result').innerText")
        await page.click("#product-online-submit")
        await page.until("/Товари: 6.?600,00/.test(document.querySelector('#product-online-result [data-mode=online]')?.innerText)")

        await fill_cart_input(page, "#product-online-quantity", "12")
        await page.click("#product-online-submit")
        await page.until("""(() => {
            const online = document.querySelector('#product-online-result [data-mode=online]')?.innerText;
            return /Товари: 4.?176,00/.test(online) && online.includes('Повна сума: Не підтверджено') &&
                online.includes('Непідтверджених доставок: 1') && !online.includes('Доставка: 0');
        })()""")
        assert await page.js("""() => {
            const result = document.querySelector('#product-online-result');
            return result.querySelector('p').innerText.includes('уточніть обов’язкові платежі і доставку') &&
                result.querySelector('p').innerText.includes('«Онлайн»') &&
                result.querySelector('.online-panel').nextElementSibling.matches('.online-results') &&
                !result.querySelector('p').innerText.includes('дешевше');
        }""")
        await screenshot(page, width, "unknown-delivery", "#product-online-result")
        quote_selector = "#product-online-quotes"
        await page.click(quote_selector + " > summary")
        await fill_cart_input(page, "#product-online-quote-0-fee", "0")
        await page.click(quote_selector + " button[type=submit]")
        await page.until("document.querySelector('#product-online-result [data-mode=online]')?.innerText.includes('менша за 624')")
        online_mode = "#product-online-result [data-mode=online]"
        await fill_cart_input(page, online_mode + " form input", "624")
        await page.click(online_mode + " form button", "Оцінити з ручною доставкою")
        await page.until("""(() => {
            const online = document.querySelector('#product-online-result [data-mode=online]')?.innerText;
            return /Повна сума \\(оцінка\\): 4.?800,00/.test(online) && online.includes('Ручна оцінка невідомих доставок');
        })()""")
        await page.click(quote_selector + " > summary")
        await fill_cart_input(page, "#product-online-quote-0-delivery", "0")
        await page.click(quote_selector + " button[type=submit]")
        await page.until("""(() => {
            const online = document.querySelector('#product-online-result [data-mode=online]')?.innerText;
            return /Повна сума: 4.?176,00/.test(online) && online.includes('Доставка: 0,00');
        })()""")
        assert await page.js(r"""() => {
            const result = document.querySelector('#product-online-result');
            const first = result.querySelector('p');
            return /онлайн на 624,00.₴ дешевше, ніж поруч/.test(first.innerText) &&
                first.nextElementSibling.innerText.includes('«Разом»') &&
                !result.innerText.includes('Найменша повна сума:');
        }""")
        await screenshot(page, width, "confirmed-delivery", "#product-online-result")

        await fill_cart_input(page, "#cart-product-quantity", "12")
        await page.click("#cart-add-product")
        await page.until("document.querySelector('#cart-count')?.innerText === '1'")
        await open_cart(page)
        await cart_count(page, 1)
        await page.click("#cart-online-comparison > summary")
        await page.click("#cart-online-submit")
        await page.until("/4.?800,00/.test(document.querySelector('#cart-online-result [data-mode=local]')?.innerText)")
        await screenshot(page, width, "cart", "#cart-online-result")
        await fill_cart_input(page, "#cart-lines .cart-quantity", "11")
        await page.click("#cart-lines .cart-update")
        await page.until("!document.querySelector('#cart-online-result').innerText && /кількість збережено/i.test(document.querySelector('#cart-status')?.innerText)")
        await page.click("#cart-online-submit")
        await page.until("/4.?400,00/.test(document.querySelector('#cart-online-result [data-mode=local]')?.innerText)")
        await page.click("#cart-lines .cart-remove")
        await cart_count(page, 0)
        await fill_cart_input(page, "#cart-need-query", offer.title)
        await fill_cart_input(page, "#cart-need-quantity", "3")
        await page.choose("#cart-need-unit", "pcs", "Одиниця потреби")
        await page.click("#cart-add-need")
        await cart_count(page, 1)
        await page.click("#cart-online-submit")
        await page.until("document.querySelector('#cart-online-result [data-mode=local]')?.innerText.includes('Бракує позицій')")
        await page.click("#cart-lines .cart-match")
        await page.until("!document.querySelector('#product-list').hasAttribute('aria-busy') && "
                         "document.querySelector('#product-list button')?.getClientRects().length")
        await page.click("#product-list button", offer.title)
        await page.shown("#cart-match-confirm")
        await page.click("#cart-match-confirm")
        await page.focused("#cart-online-comparison > summary")
        await page.click("#cart-online-submit")
        await page.until("/1.?200,00/.test(document.querySelector('#cart-online-result [data-mode=local]')?.innerText)")
        assert [status for path, status, _ in ingress.responses if path == BASKET] == [200] * 10
        assert transport.requests == [("GET", PROM)]
        assert catalog.transport.requests == collected


@pytest.mark.parametrize("width", [320, 1280])
async def test_online_history_uses_same_lot_and_expires_without_refetching_the_store(
    open_panel, postgres_dsn, clock, width,
):
    catalog = Catalogue()
    replay = ReplayTransport({("GET", PROM): _response("prom/retail-and-wholesale.html")})
    service = None

    def options(app):
        nonlocal service
        service = OnlineService(app[DATABASE], HttpClient(replay, clock, MemoryPauseStore()), clock)
        return {"online_service": service}

    async with open_panel(postgres_dsn, catalog, width=width, panel_options=options) as (_, ingress, page):
        await service.save_selection({"revision": 0, "targets": [_target("prom", PROM, kind="listing", zone="ukraine")]})
        job, = await service.jobs(clock.today())
        assert (await service.run(job, budget=permit_public_host))["status"] == "observed"
        await open_products(page, ingress, 0)
        await page.click("#online-catalog > summary")
        await page.shown(".online-history > summary")
        history = "/products/catalog/online/history"
        assert ("GET", history) not in ingress.requests
        await page.click(".online-history > summary")
        await page.until("document.querySelector('.online-history-result li')?.innerText.includes('600,00')")
        await page.choose(".online-history select", "all", "Період")
        for amount, expected in (("13", "7800,00"), ("14", "4872,00")):
            await fill_cart_input(page, ".online-history input", amount)
            assert not await page.js("() => document.querySelector('.online-history-result li') !== null")
            await page.click(".online-history button[type=submit]")
            await page.until(r"document.querySelector('.online-history-result li strong')?.innerText.replace(/\s/g,'').includes('" + expected + "')")
        assert await page.js("() => document.querySelector('.online-history').innerText.includes('Зараз за 14 шт.')")
        await screenshot(page, width, "lot-price", ".online-history")
        clock.advance(timedelta(hours=24))
        await page.click("#online-refresh")
        await page.until("document.querySelector('#online-offers [data-state=stale] .online-history') !== null")
        await page.click(".online-history > summary")
        await page.until("document.querySelector('.online-history-result li')?.innerText.includes('600,00')")
        assert await page.js("() => document.querySelector('.online-history [role=status]').innerText === 'Актуальної ціни немає.'")
        assert ingress.requests.count(("GET", history)) == 4
        assert replay.requests == [("GET", PROM)]
