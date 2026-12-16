from datetime import timedelta
from decimal import Decimal
from urllib.parse import urlencode

import pytest
import test_atb as atb
import test_silpo as silpo
from yarl import URL

from price_radar.app.http import ReplayTransport
from price_radar.app.needs import NeedQuery
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE
from test_media import NO_PHOTO, photo, png
from test_price_collection import METRO, fixture, request, scan, wait_for_scan
from test_providers import ROOT, replay_json
from test_receipt_import import receipt
from test_store_discovery import CENTER, LOCAL, drive, open_ready


@pytest.mark.parametrize(("query", "title", "expected"), [
    ("гречка", "Крупа гречана Ситий двір ядриця 1кг", True),
    ("молоко", "Шоколад молочний 90г", False),
    ("молоко 2,5% 900 г", "Молоко 0,9 кг 2.5 %", True),
    ("молоко 2,5% 900 г", "Молоко 0,9 кг 12,5%", False),
    ("молоко 2,5% 900 г", "Молоко 900 мл 2,5%", False),
    ("чай", "Чай чорний Ahmad 100 пак.", True),
    ("чай", "Чайник електричний 1,7 л", False),
    ("сир", "Сир твердий Гауда 45%", True),
    ("сир", "Сирок глазурований 36г", False),
    ("сир", "Сирний продукт 36г", False),
    ("  М’ЯТ   ЧОРН ", "Чай з м'ятою чорний", True),
    ("м’ят чорн", "Чай зелений з м'ятою", False),
    ("м’ят чорн", "Чай чорний із суперм’ятою", False),
    ("м’ята", "Чай з м'ятою чорний", False),
])
def test_need_words(query, title, expected):
    assert NeedQuery(query).matches(title) is expected


def search_route(store, query):
    return "GET", f"{ROOT}{store}/products/search/?{urlencode({'q': query})}"


@pytest.mark.parametrize(("query", "key", "price"), [
    ("молоко 2,5% 900 г", "silpo:951611", 77.99),
    ("молоко 1% 900 г", "atb:135089", 43.50),
])
async def test_need_matches_fat_content_and_package(open_client, postgres_dsn, clock, query, key, price):
    _, _, routes, _ = atb.replay(clock)
    routes["GET", atb.search_url(query)] = routes["GET", atb.search_url("99999")]
    routes["GET", atb.search_url("135089")] = routes["GET", atb.search_url("молоко")]
    search = replay_json(200, silpo.fixture("search-milk"))
    exact_silpo = str(URL(f"{silpo.BRANCHES}/{silpo.LOCAL}/products").with_query(search=query, limit=20))
    routes.update({
        **silpo.catalog(),
        silpo.control(silpo.LOCAL): silpo.catalog_ready(silpo.LOCAL),
        # Сільпо знаходить товари навіть за повним запитом, але не фільтрує за жирністю й фасуванням.
        ("GET", exact_silpo): search,
        silpo.search_route(silpo.LOCAL, "молоко", 20): search,
        silpo.detail_route(silpo.LOCAL, 951611): replay_json(200, silpo.fixture("product-milk")),
    })
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes), scan_times=("01:00",))
    await drive(clock, request(client, "POST", "/api/settings", json={
        **CENTER, "chains": ["atb", "silpo"], "store_overrides": {"atb": "1262", "silpo": silpo.LOCAL},
    }))
    last = await wait_for_scan(client)
    await request(client, "POST", "/api/watchlist", json={"kind": "need", "query": query})

    await drive(clock, scan(client, clock, last))
    active, = await request(client, "GET", "/api/watchlist")
    assert [item["product_key"] for item in active["candidates"]] == [key]
    assert (active["best"]["product_key"], active["best"]["size_value"], active["best"]["price"]) == (key, 900, price)


async def test_habitual_candidate_beyond_top_five_keeps_its_own_deal(open_client, postgres_dsn, clock):
    # Пошук містить шість кандидатів; згодом у звичного змінюється ціна на сторінці товару.
    search_items = [{**fixture("product"), "ean": f"48200000000{i:02d}", "title": f"Молоко {brand} 1 л",
                     "price": 8000 + i * 100, "weight": 1000, "unit": "pcs", "brand": brand,
                     "discount": None, "in_stock": True, "available_for_cart": True}
                    for i, brand in enumerate(("Еталон", "Друге", "Третє", "Четверте", "П’яте", "Галичина"))]
    regular = search_items[-1]
    routes = {("GET", ROOT): replay_json(200, fixture("catalog")),
              search_route(METRO, "молоко"): replay_json(200, {"results": search_items})}
    for item in search_items:
        ref = item["ean"]
        details = {**item, "price": 8050} if item is regular else item
        routes["GET", f"{ROOT}{METRO}/products/{ref}/"] = replay_json(200, {"product": details})
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes), scan_times=("01:00",))
    await drive(clock, request(client, "POST", "/api/settings", json={
        **CENTER, "chains": ["metro"], "store_overrides": {"metro": METRO},
    }))
    last = await wait_for_scan(client)
    watch = await request(client, "POST", "/api/watchlist", json={"kind": "need", "query": "молоко"})
    today = clock.today()
    for number, day in enumerate((today - timedelta(days=14), today), start=1):
        await request(client, "POST", "/api/receipts", json={
            "text": receipt(day, number, "Молоко пастеризоване Галичина 950 мл 90.00 А"),
        })

    database = client.server.app[DATABASE]
    for day in range(1, 15):
        seen = clock.now() - timedelta(days=day)
        for item in (search_items[0], regular):
            price = Decimal(75 if item is regular and day == 2 else 100)
            offer = Offer("metro", METRO, "store", item["ean"], item["title"], price,
                          "", "in_stock", seen, brand=item["brand"])
            await database.record_observation(offer, seen)

    await drive(clock, scan(client, clock, last))
    active, = await request(client, "GET", "/api/watchlist")
    cheapest_key = f"metro:{search_items[0]['ean']}"
    usual_key = f"metro:{regular['ean']}"
    assert len(active["candidates"]) == 6
    assert [item["product_key"] for item in active["candidates"] if item.get("habitual")] == [usual_key]
    assert active["best"]["product_key"] == cheapest_key
    assert active["best_habitual"]["product_key"] == usual_key

    deals = (await request(client, "GET", "/api/deals"))["deals"]
    assert [(d["offer"]["product_key"], d["habitual"], d["evaluation"]["verdict"]) for d in deals] == [
        (cheapest_key, False, "great"), (usual_key, True, "good"),
    ]
    assert deals[0]["evaluation"]["score"] == .48
    assert "купуєш раз на ~14 днів — варто взяти про запас" in deals[0]["message"]
    assert "варто взяти про запас" not in deals[1]["message"]
    assert deals[1]["purchase"] == active["purchase"]

    await request(client, "POST", f"/api/watchlist/{watch['id']}/reject", json={"product_key": usual_key}, status=204)
    active, = await request(client, "GET", "/api/watchlist")
    assert active["best_habitual"] is None
    assert usual_key not in {item["product_key"] for item in active["candidates"]}


async def test_need_limits_prices_and_keeps_rejection_scoped(open_client, postgres_dsn, clock, tmp_path):
    def row(index, title, price, weight=1000):
        # Контрфактичний асортимент на основі записаної відповіді каталогу.
        return {**fixture("product"), "ean": f"48200000000{index:02d}", "title": title, "price": price,
                "weight": weight, "unit": "pcs", "discount": None, "in_stock": True, "available_for_cart": True}

    cheap = row(1, "Крупа гречана 0,5 кг", 1000, 500)
    packed = row(2, "Крупа гречана 1 шт", 100, None)
    invalid = row(3, "Крупа пшенична 1 кг", 200)
    grams = [row(i, "Крупа гречана 1 кг", 7000 + 100 * i) for i in range(4, 9)]
    other = row(9, "Крупа гречана 1 кг", 6900)
    newcomer = row(10, "Крупа гречана 1 кг", 10000)

    def key(item):
        return f"metro:{item['ean']}"

    searches = search_route(METRO, "гречка")
    routes = {("GET", ROOT): replay_json(200, fixture("catalog")),
              searches: replay_json(200, {"results": [packed, invalid, *reversed(grams), cheap]}),
              search_route(LOCAL, "гречка"): replay_json(200, {"results": [other]}),
              search_route(LOCAL, cheap["ean"]): replay_json(200, {"results": []})}
    for store, items in ((METRO, [cheap, packed, invalid, *grams, newcomer]), (LOCAL, [other])):
        routes.update({("GET", f"{ROOT}{store}/products/{item['ean']}/"): replay_json(200, {"product": item})
                       for item in items})
    routes["GET", cheap["img"]["s350x350"]] = png("red")
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes),
                              scan_times=("01:00",), data_dir=tmp_path)
    await drive(clock, request(client, "POST", "/api/settings", json={**CENTER, "chains": ["metro", "megamarket"],
                "store_overrides": {"metro": METRO, "megamarket": LOCAL}}))
    last = await wait_for_scan(client)
    need = await request(client, "POST", "/api/watchlist", json={"kind": "need", "query": "гречка"})
    assert need["product_key"] is None
    assert need["sources"] == ["manual"]

    async def watch(watch_id=need["id"]):
        return next(w for w in await request(client, "GET", "/api/watchlist") if w["id"] == watch_id)

    async def history(item):
        return (await request(client, "GET", "/api/history", params={"product_key": key(item)}))["points"]

    async def run_scan(since):
        return await drive(clock, scan(client, clock, since))

    async def deal_keys():
        return {(deal["watch_id"], deal["offer"]["product_key"])
                for deal in (await request(client, "GET", "/api/deals"))["deals"]}

    last = await run_scan(last)
    active = await watch()
    assert {item["product_key"] for item in active["candidates"]} == {
        key(cheap), *(key(item) for item in grams[:-1]), f"megamarket:{other['ean']}",
    }
    assert (active["best"]["product_key"], active["best"]["unit_price"], active["best"]["evaluation"]["verdict"]) == (
        key(cheap), 20, "good",
    )
    assert await deal_keys() == {(need["id"], key(cheap))}
    assert await photo(client, f"/api/image/{key(cheap)}") == await photo(client, f"/api/image/{key(grams[0])}")
    assert len(await history(cheap)) == len(await history(grams[0])) == 1
    assert await history(packed) == await history(invalid) == await history(grams[-1]) == []

    reject = f"/api/watchlist/{need['id']}/reject"
    await request(client, "POST", reject, json={"product_key": key(newcomer)}, status=404)
    await request(client, "POST", reject, json={"product_key": key(cheap)}, status=204)
    assert await deal_keys() == set()
    assert await request(client, "GET", f"/api/image/{key(cheap)}", status=404) == NO_PHOTO
    assert (await watch())["best"] is None
    routes[searches] = replay_json(200, {"results": [cheap, *grams, newcomer]})
    old_points = await history(cheap)
    clock.advance(timedelta(hours=24))
    last = await drive(clock, wait_for_scan(client, last))
    assert old_points == await history(cheap)
    assert await history(grams[-1]) == await history(newcomer) == []
    assert (await watch())["best"]["product_key"] == f"megamarket:{other['ean']}"

    explicit = await request(client, "POST", "/api/watchlist", json={"product_key": key(cheap)})
    clock.advance(timedelta(days=7))
    await drive(clock, wait_for_scan(client, last))
    assert len(await history(cheap)) == 2  # Виключення потреби не вимикає окреме стеження.
    assert len(await history(grams[-1])) == 1  # Після перегляду п’яте місце звільнилося.
    assert key(cheap) not in {item["product_key"] for item in (await watch())["candidates"]}
    assert (await watch(explicit["id"]))["best"]["product_key"] == key(cheap)
    await request(client, "POST", f"/api/watchlist/{explicit['id']}/reject",
                  json={"product_key": key(cheap)}, status=404)
