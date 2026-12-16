import asyncio
import shutil
from datetime import timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import pytest
import test_atb as atb
import test_silpo as silpo
from yarl import URL

from price_radar.app.db import MIGRATIONS
from price_radar.app.http import ReplayTransport
from price_radar.app.needs import NeedQuery
from price_radar.app.server import DATABASE
from test_media import NO_PHOTO, photo, png
from test_price_collection import MEGAMARKET, METRO, OTHER, Catalogue, fixture, request, scan, wait_for_scan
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


NEED = {"kind": "need", "query": "гречка"}
WATCHLIST = "/api/watchlist"


@pytest.fixture
def need_catalog():
    catalog = Catalogue()
    title = "Крупа гречана Metro Chef 1 кг"
    for store in (METRO, OTHER, MEGAMARKET):
        catalog.responses[catalog.search_route(store)] = replay_json(200, {
            "results": [{**fixture("search-first"), "title": title}],
        })
        catalog.offer(store, title=title)
    return catalog


def empty_search(catalog, store):
    route = catalog.search_route(store)
    response = catalog.responses[route]
    catalog.responses[route] = replay_json(200, {"results": []})
    return response


async def todo_need(client, *, present):
    await request(client, "POST", "/api/shopping", status=204,
                  json={"items": [{"summary": NEED["query"]}] if present else []})


@pytest.mark.parametrize("source", ["manual", "todo", "dismissed-todo"])
async def test_need_searches_again_on_reactivation(open_client, postgres_dsn, clock, need_catalog, source):
    catalog = need_catalog
    found = empty_search(catalog, METRO)
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    await catalog.settings(client, policy={
        "schema_version": 1, "revision": 0, "values": {"need_match_interval_days": 30},
    })
    last = await wait_for_scan(client)

    if source == "manual":
        await request(client, "POST", WATCHLIST, json=NEED)
    else:
        await todo_need(client, present=True)
    last = await drive(clock, scan(client, clock, last))
    watched, = await request(client, "GET", WATCHLIST)
    assert watched["candidates"] == []

    if source in ("manual", "dismissed-todo"):
        await request(client, "DELETE", f"{WATCHLIST}/{watched['id']}", status=204)
    if source != "manual":
        await todo_need(client, present=False)
    assert await request(client, "GET", WATCHLIST) == []

    catalog.responses[catalog.search_route(METRO)] = found
    if source == "manual":
        await request(client, "POST", WATCHLIST, json=NEED)
    else:
        await todo_need(client, present=True)
    await drive(clock, scan(client, clock, last))
    active, = await request(client, "GET", WATCHLIST)
    assert active["id"] == watched["id"]
    assert active["best"]["product_key"] == f"metro:{catalog.ean}"


@pytest.mark.parametrize(("initial", "previous_store", "update", "expected_store"), [
    ({}, METRO, {"store_overrides": {"metro": OTHER}}, OTHER),
    ({}, METRO, {"chains": ["metro", "megamarket"]}, MEGAMARKET),
    ({"chains": ["metro", "megamarket"], "radius_km": 5}, MEGAMARKET, {"radius_km": 10}, METRO),
])
async def test_need_searches_again_when_selected_stores_change(
    open_client, postgres_dsn, clock, need_catalog, initial, previous_store, update, expected_store,
):
    catalog = need_catalog
    empty_search(catalog, previous_store)
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    settings = await catalog.settings(client, **initial, policy={
        "schema_version": 1, "revision": 0, "values": {"need_match_interval_days": 30},
    })
    assert [store["store_id"] for store in settings["stores"]] == [previous_store]
    last = await wait_for_scan(client)
    await request(client, "POST", WATCHLIST, json=NEED)
    last = await drive(clock, scan(client, clock, last))
    watched, = await request(client, "GET", WATCHLIST)
    assert watched["candidates"] == []

    await drive(clock, request(client, "POST", "/api/settings", json=update))
    await drive(clock, scan(client, clock, last))
    active, = await request(client, "GET", WATCHLIST)
    assert active["best"]["store_id"] == expected_store


async def test_need_search_interval_survives_unchanged_stores_and_extra_source(
    open_client, postgres_dsn, clock, need_catalog,
):
    catalog = need_catalog
    found = empty_search(catalog, METRO)
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    await catalog.settings(client)
    last = await wait_for_scan(client)
    await request(client, "POST", WATCHLIST, json=NEED)
    last = await drive(clock, scan(client, clock, last))

    catalog.responses[catalog.search_route(METRO)] = found
    await todo_need(client, present=True)
    await request(client, "POST", "/api/settings", json={
        "min_real_discount": 20, "radius_km": 11, "store_overrides": {"metro": METRO},
    })
    await drive(clock, scan(client, clock, last))
    active, = await request(client, "GET", WATCHLIST)
    assert active["sources"] == ["manual", "todo"]
    assert active["candidates"] == []


async def test_live_need_interval_and_candidate_limit(open_client, postgres_dsn, clock, need_catalog):
    catalog = need_catalog
    routes = [catalog.search_route(store) for store in (METRO, MEGAMARKET)]
    items = [{**catalog.product, "ean": f"48200000000{i:02d}", "title": "Крупа гречана 1 кг",
              "weight": 1000, "unit": "pcs", "price": 8000 + i * 100, "discount": None,
              "in_stock": True, "available_for_cart": True}
             for i in range(5)]
    for store, route in zip((METRO, MEGAMARKET), routes, strict=True):
        catalog.responses[route] = replay_json(200, {"results": items})
        for item in items:
            catalog.responses["GET", f"{ROOT}{store}/products/{item['ean']}/"] = replay_json(200, {"product": item})
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    await drive(clock, catalog.settings(client, chains=["metro", "megamarket"]))
    last = await wait_for_scan(client)
    watch = await request(client, "POST", WATCHLIST, json=NEED)
    last = await drive(clock, scan(client, clock, last))
    active, = await request(client, "GET", WATCHLIST)
    assert len(active["candidates"]) == 10

    policy = (await request(client, "GET", "/api/settings"))["policy"]
    await request(client, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": policy["revision"], "values": {
            "need_match_interval_days": 8, "need_candidate_limit": 1, "need_candidate_limit_overrides": {"metro": 2},
            "scan_times": ["10:00"], "scan_times_overrides": {"megamarket": ["11:00"]},
        },
    }})
    await request(client, "POST", f"{WATCHLIST}/{watch['id']}/reject", status=204,
                  json={"product_key": f"metro:{items[0]['ean']}"})
    day = clock.now().astimezone(ZoneInfo("Europe/Kyiv")).replace(hour=10, minute=0, second=0, microsecond=0)
    for days, hour, expected in ((7, 0, []), (7, 1, []), (8, 0, routes[:1]), (8, 1, routes[1:])):
        catalog.transport.requests.clear()
        clock.advance(day + timedelta(days=days, hours=hour) - clock.now())
        last = await wait_for_scan(client, last, clock=clock)
        assert [route for route in catalog.transport.requests if route in routes] == expected
    active, = await request(client, "GET", WATCHLIST)
    assert {item["product_key"] for item in active["candidates"]} == {
        f"metro:{items[1]['ean']}", f"metro:{items[2]['ean']}", f"megamarket:{items[0]['ean']}",
    }


@pytest.mark.parametrize("reject_old", [False, True])
async def test_partial_need_search_only_retains_a_unit_with_candidates(
    open_client, postgres_dsn, clock, need_catalog, reject_old,
):
    catalog = need_catalog
    empty_search(catalog, MEGAMARKET)
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    await catalog.settings(client, chains=["metro", "megamarket"])
    last = await wait_for_scan(client)
    watch = await request(client, "POST", WATCHLIST, json=NEED)
    await drive(clock, scan(client, clock, last))
    metro_key = f"metro:{catalog.ean}"
    active, = await request(client, "GET", WATCHLIST)
    assert [item["product_key"] for item in active["candidates"]] == [metro_key]
    assert active["best"]["unit_price_unit"] == "kg"
    if reject_old:
        await request(client, "POST", f"{WATCHLIST}/{watch['id']}/reject", status=204, json={"product_key": metro_key})

    packed = {"title": "Крупа гречана 1 шт", "weight": None}
    catalog.responses[catalog.search_route(MEGAMARKET)] = replay_json(200, {
        "results": [{**fixture("search-first"), **packed}],
    })
    catalog.offer(MEGAMARKET, **packed)
    await client.close()
    clock.advance(timedelta(days=8))
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    last = await wait_for_scan(client)
    policy = (await request(client, "GET", "/api/settings"))["policy"]
    await request(client, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": policy["revision"], "values": {
            "scan_times": ["14:00"], "scan_times_overrides": {"megamarket": ["10:00"]},
        },
    }})
    catalog.transport.requests.clear()
    clock.advance(timedelta(hours=2))
    await wait_for_scan(client, last, clock=clock)
    active, = await request(client, "GET", WATCHLIST)
    expected = (f"megamarket:{catalog.ean}", "pcs") if reject_old else (metro_key, "kg")
    assert [item["product_key"] for item in active["candidates"]] == [expected[0]]
    assert (active["best"]["product_key"], active["best"]["unit_price_unit"]) == expected
    assert catalog.search_route(METRO) not in catalog.transport.requests


async def test_need_searches_again_after_matcher_upgrade(open_client, postgres_dsn, clock, need_catalog, tmp_path):
    old_migrations = tmp_path / "old"
    old_migrations.mkdir()
    for migration in MIGRATIONS.glob("*.sql"):
        if int(migration.name[:4]) <= 16:
            shutil.copyfile(migration, old_migrations / migration.name)

    catalog = need_catalog
    options = {"scan_times": ("01:00",)}
    old = await open_ready(open_client, postgres_dsn, catalog.transport, migrations=old_migrations, **options)
    # Стан після успішного пошуку без кандидатів попереднім алгоритмом.
    now = clock.now()
    async with old.app[DATABASE].acquire() as connection, connection.transaction():
        await connection.execute("""
            INSERT INTO settings (key, value) VALUES ('discovery', $1)
            """, {**CENTER, "radius_km": 10, "city_override": None, "chains": ["metro"]})
        await connection.execute("""
            INSERT INTO stores (chain, store_id, name, address, lat, lon, city, pickup_mode, refreshed_at)
            VALUES ('metro', $1, 'Metro', 'Тестова', 50.4501, 30.5234, 'Київ', 'shelf', $2);
            """, METRO, now)
        await connection.execute("""
            INSERT INTO store_selection (chain, store_id, manual, selected_at) VALUES ('metro', $1, false, $2)
            """, METRO, now)
        await connection.execute("INSERT INTO store_catalogs (catalog, refreshed_at) VALUES ('zakaz', $1)", now)
        watch_id = await connection.fetchval("""
            WITH checked AS (
                INSERT INTO watches (kind, title, query_norm, created_at, candidates_checked_at)
                VALUES ('need', 'гречка', 'гречка', $1, $1) RETURNING id
            )
            INSERT INTO watch_sources (watch_id, source, ref, added_at)
            SELECT id, 'manual', '', $1 FROM checked RETURNING watch_id
            """, now)
    await old.close()

    upgraded = await open_ready(open_client, postgres_dsn, catalog.transport, **options)
    await drive(clock, scan(upgraded, clock, None))
    active, = await request(upgraded, "GET", WATCHLIST)
    assert active["id"] == watch_id
    assert active["best"]["product_key"] == f"metro:{catalog.ean}"


async def test_need_search_using_old_store_does_not_cancel_refresh(open_client, postgres_dsn, clock, need_catalog):
    catalog = need_catalog
    route = catalog.search_route(METRO)
    empty = replay_json(200, {"results": []})
    client = await open_ready(open_client, postgres_dsn, catalog.transport, scan_times=("01:00",))
    await catalog.settings(client)
    await wait_for_scan(client)
    await request(client, "POST", WATCHLIST, json=NEED)

    pending = asyncio.get_running_loop().create_future()
    catalog.responses[route] = pending
    assert await request(client, "POST", "/api/scan") == {"started": True}
    try:
        async with asyncio.timeout(3):
            while route not in catalog.transport.requests:
                clock.advance(timedelta(seconds=1))
                await asyncio.sleep(0.01)
        settings = await request(client, "POST", "/api/settings?scan=true", json={
            "store_overrides": {"metro": OTHER},
        })
        assert settings["scan_pending"]
    finally:
        if not pending.done():
            pending.set_result(empty)

    async with asyncio.timeout(3):
        while (await request(client, "GET", "/api/scan"))["running"]:
            clock.advance(timedelta(seconds=1))
            await asyncio.sleep(0.01)
    active, = await request(client, "GET", WATCHLIST)
    assert active["best"]["store_id"] == OTHER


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


async def test_habitual_candidate_beyond_configured_limit_keeps_its_own_deal(open_client, postgres_dsn, clock):
    # Пошук містить шість кандидатів; згодом у звичного змінюється ціна на сторінці товару.
    search_items = [{**fixture("product"), "ean": f"48200000000{i:02d}", "title": f"Молоко {brand} 1 л",
                     "price": 8000 + i * 100, "weight": 1000, "unit": "pcs", "brand": brand,
                     "discount": None, "in_stock": True, "available_for_cart": True}
                    for i, brand in enumerate(("Еталон", "Друге", "Третє", "Четверте", "П’яте", "Галичина"))]
    regular = search_items[-1]
    routes = {("GET", ROOT): replay_json(200, fixture("catalog")),
              search_route(METRO, "молоко"): replay_json(200, {"results": search_items})}

    def details(item, price):
        routes["GET", f"{ROOT}{METRO}/products/{item['ean']}/"] = replay_json(200, {
            "product": {**item, "price": price},
        })

    cheapest = search_items[0]
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes), scan_times=("08:00",))
    await drive(clock, request(client, "POST", "/api/settings", json={
        **CENTER, "chains": ["metro"], "store_overrides": {"metro": METRO},
        "policy": {"schema_version": 1, "revision": 0, "values": {"need_candidate_limit": 1}},
    }))
    last = await wait_for_scan(client)
    await drive(clock, request(client, "GET", "/api/search", params={"q": "молоко"}))
    seeds = [await request(client, "POST", WATCHLIST, json={"product_key": f"metro:{item['ean']}"})
             for item in (cheapest, regular)]
    details(cheapest, 10000)
    for i in range(14):
        details(regular, 7500 if i == 13 else 10000)
        clock.advance(timedelta(days=1))
        last = await wait_for_scan(client, last, clock=clock)
    for seed in seeds:
        await request(client, "DELETE", f"{WATCHLIST}/{seed['id']}", status=204)

    watch = await request(client, "POST", WATCHLIST, json={"kind": "need", "query": "молоко"})
    details(cheapest, cheapest["price"])
    details(regular, 8050)
    today = clock.today()
    for number, day in enumerate((today - timedelta(days=14), today), start=1):
        await request(client, "POST", "/api/receipts", json={
            "text": receipt(day, number, "Молоко пастеризоване Галичина 950 мл 90.00 А"),
        })

    clock.advance(timedelta(days=1))
    await wait_for_scan(client, last, clock=clock)
    active, = await request(client, "GET", "/api/watchlist")
    cheapest_key = f"metro:{cheapest['ean']}"
    usual_key = f"metro:{regular['ean']}"
    assert {item["product_key"] for item in active["candidates"]} == {cheapest_key, usual_key}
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
