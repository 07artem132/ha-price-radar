import asyncio
import json
import logging
import shutil
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

from PIL import Image

from price_radar.app.db import MIGRATIONS
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.render import render_chart
from price_radar.app.server import DATABASE

from test_providers import FIXTURES, ROOT, replay_json
from test_storage import DatabaseProxy, expect_database, expect_unavailable, health
from test_store_discovery import drive

METRO = "48215633"
OTHER = "48215610"
MEGAMARKET = "482676003"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


async def request(client, method, path, *, status=200, **kwargs):
    async with client.request(method, path, **kwargs) as response:
        assert response.status == status, await response.text()
        return await response.json() if status != 204 else None


async def read_png(client, path, size, **kwargs):
    async with client.get(path, **kwargs) as response:
        assert response.status == 200
        assert response.content_type == "image/png"
        data = await response.read()
    with Image.open(BytesIO(data)) as image:
        assert image.format == "PNG"
        assert image.size == size
        image.verify()
    return data


async def wait_for_scan(client, since=None, *, clock=None, timeout=3):
    async with asyncio.timeout(timeout):
        while not (last := (await health(client)).get("last_scan")) or last == since:
            if clock is not None:
                clock.advance(timedelta(seconds=1))
            await asyncio.sleep(0.01)
    return last


class Catalogue:
    def __init__(self):
        self.product = fixture("product")
        self.ean = self.product["ean"]
        self.responses = {("GET", ROOT): replay_json(200, fixture("catalog"))}
        self.transport = ReplayTransport(self.responses)
        for store in (METRO, OTHER, MEGAMARKET):
            self.responses[self.search_route(store)] = replay_json(200, {"results": [fixture("search-first")]})
            self.offer(store, price=10000)

    @staticmethod
    def search_route(store):
        return "GET", f"{ROOT}{store}/products/search/?{urlencode({'q': 'гречка'})}"

    def detail_route(self, store):
        return "GET", f"{ROOT}{store}/products/{self.ean}/"

    def offer(self, store, *, price=10000, status=200, **fields):
        self.responses[self.detail_route(store)] = replay_json(status, {"product": {
            **self.product, "price": price, **fields,
        }})

    async def settings(self, client, **extra):
        return await request(client, "POST", "/api/settings", json={
            "latitude": 50.4501, "longitude": 30.5234, "radius_km": 10, "chains": ["metro"], **extra,
        })

    async def watch(self, client, clock, chain="metro"):
        clock.advance(timedelta(seconds=1))
        found = await request(client, "GET", "/api/search", params={"q": "гречка", "chain": chain})
        offer, = found["offers"]
        assert offer["product_key"] == f"{chain}:{self.ean}"
        return await request(client, "POST", "/api/watchlist", json={"kind": "product", "product_key": offer["product_key"]})


async def scan(client, clock, since):
    clock.advance(timedelta(seconds=1))
    assert await request(client, "POST", "/api/scan") == {"started": True}
    return await wait_for_scan(client, since)


async def test_search_watch_scans_and_scoped_history(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    await expect_database(client, "ok")
    settings = await catalog.settings(client)
    assert settings["stores"][0]["store_id"] == METRO
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)
    assert watch["sources"] == ["manual"]
    key = watch["product_key"]

    async def history(store=METRO, **params):
        return await request(client, "GET", "/api/history", params={
            "product_key": key, "store_id": store, **params,
        })

    assert (await history())["points"] == []  # Пошук не записує спостереження.
    last = await scan(client, clock, last)
    catalog.offer(METRO, price=9000, available_for_cart=False)
    last = await scan(client, clock, last)
    result = await history()
    point, = result["points"]
    assert {**result, "points": [{key: point[key] for key in ("day", "price", "old_price")}]} == {
        "product_key": key, "price_scope": "store", "scope_id": METRO,
        "title": catalog.product["title"], "url": catalog.product["web_url"],
        "image": catalog.product["img"]["s350x350"],
        "points": [{"day": "2025-01-20", "price": 90, "old_price": None}],
        "reference": [],
        "ref_price": None, "min_price_90d": None, "pre_promo_min": None,
    }
    active, = await request(client, "GET", "/api/watchlist")
    assert (active["best"]["price"], active["best"]["stock"]) == (90, "out_of_stock")
    last_seen = active["best"]["last_seen"]
    assert (point["seen_at"], point["from_mcp"], point["winner_source"],
            point["watch_seen"], point["catalog_seen"]) == (last_seen, False, "watch", True, False)

    clock.advance(timedelta(hours=16, minutes=30))  # 00:30 за Києвом, ще 20 січня за UTC.
    catalog.offer(METRO, status=404)
    last = await scan(client, clock, last)
    active, = await request(client, "GET", "/api/watchlist")
    expected, = json.loads((FIXTURES.parents[1] / "api/watchlist.json").read_text(encoding="utf-8"))
    assert {key: active[key] for key in expected if key != "best"} == {
        key: expected[key] for key in expected if key != "best"
    }
    assert {key: active["best"][key] for key in expected["best"]} == expected["best"]
    assert active["best"]["last_seen"] == last_seen
    assert (await history())["points"] == result["points"]

    catalog.offer(METRO, price=9500)
    last = await scan(client, clock, last)
    assert [(row["day"], row["price"]) for row in (await history())["points"]] == [
        ("2025-01-20", 90), ("2025-01-21", 95),
    ]
    await catalog.settings(client, store_overrides={"metro": OTHER})
    last = await scan(client, clock, last)
    assert [row["price"] for row in (await history(OTHER))["points"]] == [100]
    assert [row["price"] for row in (await history())["points"]] == [90, 95]

    watch_path = f"/api/watchlist/{watch['id']}"
    await request(client, "DELETE", watch_path, status=204)
    assert await request(client, "GET", "/api/watchlist") == []
    count = catalog.transport.requests.count(catalog.detail_route(OTHER))
    clock.advance(timedelta(days=179))  # 20 січня поза запитаним 180-денним вікном.
    await wait_for_scan(client, last)
    assert [row["price"] for row in (await history())["points"]] == [90, 95]
    assert [row["price"] for row in (await history(days=180))["points"]] == [95]
    assert catalog.transport.requests.count(catalog.detail_route(OTHER)) == count
    restored = await request(client, "POST", "/api/watchlist", json={"product_key": key})
    assert restored["id"] == watch["id"]


async def test_scan_logs_summary_and_provider_failure(open_client, postgres_dsn, clock, caplog):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    async with asyncio.timeout(10):
        while (await health(client))["database"] != "ok":
            await asyncio.sleep(0.05)
    await catalog.settings(client)
    last = await wait_for_scan(client)
    await catalog.watch(client, clock)

    async def run_scan(since):
        assert await request(client, "POST", "/api/scan") == {"started": True}
        return await wait_for_scan(client, since, clock=clock, timeout=10)

    with caplog.at_level(logging.INFO, logger="price_radar.app.scheduler"):
        last = await run_scan(last)
        info = [r.getMessage() for r in caplog.records
                if r.name == "price_radar.app.scheduler" and r.levelno == logging.INFO]
        assert "Початок скану" in info
        assert "Скан мережі metro: товарів 1, пропозицій 1" in info
        assert any(m.startswith("Скан завершено за ") and
                   m.endswith("магазинів 1, товарів 1, вигідних пропозицій 0") for m in info)

        caplog.clear()
        catalog.responses[catalog.detail_route(METRO)] = replay_json(200, {"error": "private sentinel"})
        await run_scan(last)
        assert (logging.WARNING, "Скан мережі metro: помилка провайдера (format_changed)") in [
            (r.levelno, r.getMessage()) for r in caplog.records
        ]
        assert "private sentinel" not in caplog.text


async def test_chart_follows_selected_price_history_and_refreshes_after_scan(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    await expect_database(client, "ok")
    await catalog.settings(client)
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)
    path = f"/api/chart/{watch['product_key']}.png"
    empty = {"error": "Історії цін немає"}
    assert await request(client, "GET", path, status=404) == empty

    last = await scan(client, clock, last)
    first = await read_png(client, path, (800, 400), params={"store_id": METRO, "days": 90})
    assert await read_png(client, path, (800, 400)) == first
    assert await request(client, "GET", path, params={"store_id": OTHER}, status=404) == empty

    catalog.offer(METRO, price=7990, discount={"status": True, "old_price": 12000})
    await scan(client, clock, last)
    assert await read_png(client, path, (800, 400)) != first
    await read_png(client, path, (800, 400), params={"days": 14})
    await read_png(client, path, (800, 400), params={"days": 180})
    await read_png(client, path, (800, 400), params={"days": 365})
    await read_png(client, path, (800, 400), params={"days": 366})
    for days in ("13", "0", "невідомо"):
        assert await request(client, "GET", path, params={"days": days}, status=400) == {"error": "invalid_days"}


async def test_chart_all_keeps_multi_year_extrema_and_recent_reference_prices(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    await expect_database(client, "ok")
    await catalog.settings(client)
    await wait_for_scan(client)
    now, today = clock.now(), clock.today()
    db = client.app[DATABASE]
    offer = Offer("metro", METRO, "store", "long-chart", "Гречка", Decimal(60),
                  "https://example.invalid/product", "in_stock", now)
    points = []
    # Перші п'ять дат потрапляють в один піксель: кожна є межею або екстремумом.
    for offset, price, old in ((3000, 60, None), (2999, 10, None), (2998, 100, None),
                               (2997, 25, 130), (2996, 55, None), (100, 1, None), (90, 40, None),
                               (10, 50, None), (0, 45, 70)):
        seen = now - timedelta(days=offset)
        price = Decimal(price)
        old = Decimal(old) if old is not None else None
        await db.record_observation(replace(offer, price=price, old_price=old, seen_at=seen), seen)
        points.append({"day": today - timedelta(days=offset), "price": price, "old_price": old})

    path = f"/api/chart/{offer.product_key}.png"
    size = (800, 400)
    all_chart = await read_png(client, path, size, params={"store_id": METRO, "days": "all"})
    assert all_chart == render_chart(points, today=today, days=3001, ref_price=Decimal(45),
                                    pre_promo_min=Decimal(50))
    assert await read_png(client, path, size, params={"store_id": METRO, "days": 3001}) == all_chart
    assert await read_png(client, path, size, params={"store_id": METRO}) != all_chart


async def test_package_history_preserves_the_winning_observation(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    for migration in migrations:
        shutil.copy(migration, tmp_path)
    previous_migration = migrations[next(i for i, path in enumerate(migrations) if path.stem.endswith("_package_history")) - 1]
    with (tmp_path / previous_migration.name).open("a", encoding="utf-8") as seed:
        seed.write(f"""
            INSERT INTO products (chain, product_id, title, title_norm, norm_version,
                                  size_value, size_unit, url, last_seen)
            VALUES ('metro', '{catalog.ean}', 'Гречка', 'гречка', 1, 1000, 'g', 'https://example.org/', now());
            INSERT INTO prices (product_key, scope_id, day, price, seen_at)
            VALUES ('metro:{catalog.ean}', '{METRO}', '{clock.today() - timedelta(days=1)}', 49, now());
        """)
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), migrations=tmp_path)
    await expect_database(client, "ok")
    await catalog.settings(client)
    last = await wait_for_scan(client)
    key = (await catalog.watch(client, clock))["product_key"]

    async def points(store=METRO):
        return (await request(client, "GET", "/api/history", params={"product_key": key, "store_id": store}))["points"]

    async def enable(enabled, status=200):
        policy = (await request(client, "GET", "/api/settings"))["policy"]
        return await request(client, "POST", "/api/settings", status=status, json={"policy": {
            "schema_version": 1, "revision": policy["revision"], "values": {"package_history_enabled": enabled},
        }})

    last = await scan(client, clock, last)
    assert "package" not in (await points())[0]
    assert (await enable(1, 400))["field"] == "package_history_enabled"
    await enable(True)
    catalog.offer(METRO, price=5000, weight=500, discount={"status": False})
    clock.advance(timedelta(days=1))
    last = await wait_for_scan(client, last, clock=clock)
    catalog.offer(METRO, price=4600, weight=450, discount={"status": True, "old_price": 5000})
    clock.advance(timedelta(days=1))
    last = await wait_for_scan(client, last, clock=clock)

    legacy, original, larger, smaller = await points()
    assert legacy["price"] == 49 and legacy["package"] is None
    assert original["package"] is None
    assert (larger["price"], larger["package"]["size_value"], larger["package"]["size_unit"],
            larger["package"]["promotion"]) == (50, 500, "g", "no")
    assert (smaller["price"], smaller["package"]["size_value"], smaller["package"]["promotion"],
            smaller["package"]["store_id"], smaller["package"]["source"]) == (46, 450, "yes", METRO, "public")
    assert await points(OTHER) == []

    await enable(False)
    catalog.offer(METRO, price=4500, weight=450, discount={"status": False})
    clock.advance(timedelta(days=1))
    await wait_for_scan(client, last, clock=clock)
    assert all("package" not in point for point in await points())
    without_package = (await points())[-1]
    assert (without_package["day"], without_package["price"], without_package["old_price"]) == (
        clock.today().isoformat(), 45, None,
    )
    await enable(True)
    assert await points() == [legacy, original, larger, smaller, {**without_package, "package": None}]


async def test_package_and_price_follow_public_precedence_at_kyiv_midnight(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn, transport=ReplayTransport({}))
    await expect_database(api, "ok")
    current = (await request(api, "GET", "/api/settings"))["policy"]
    await request(api, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": current["revision"], "values": {"package_history_enabled": True},
    }})
    day = clock.today() - timedelta(days=1)
    midnight = datetime.combine(clock.today(), time(), ZoneInfo("Europe/Kyiv")).astimezone(UTC)
    when = midnight - timedelta(minutes=2)
    offer = Offer(chain="metro", store_id=METRO, price_scope="store", product_id="shelf", title="Чай, 500 г",
                  ean="4820000000017", price=Decimal(50), url="https://example.org/", stock="in_stock",
                  seen_at=when, size_value=Decimal(500), size_unit="g", sale_kind="packaged", explicit_package=True,
                  regular_price=True)
    mcp = replace(offer, price=Decimal(42), size_value=Decimal(450), old_price=Decimal(48))
    db = api.app[DATABASE]
    await db.remember_products([offer])

    async def record(item, instant, *, from_mcp=False):
        await db.record_observation(replace(item, seen_at=instant), instant, from_mcp=from_mcp)

    await record(mcp, when + timedelta(minutes=1), from_mcp=True)
    await record(offer, when)
    await record(offer, midnight)
    await record(mcp, midnight + timedelta(minutes=1), from_mcp=True)

    async def points():
        result = await request(api, "GET", "/api/history", params={"product_key": offer.product_key, "store_id": METRO})
        return result["points"]

    points_before = await points()
    assert [row["day"] for row in points_before] == [day.isoformat(), clock.today().isoformat()]
    assert [(row["price"], row["old_price"], row["package"]["size_value"], row["package"]["source"],
             row["package"]["promotion"]) for row in points_before] == [(50, None, 500, "public", "no")] * 2

    await record(replace(offer, price=Decimal(47), title="Чай", size_value=None, explicit_package=False, ean=None),
                 midnight + timedelta(minutes=2))
    first, winner = await points()
    assert first == points_before[0]
    assert winner["price"] == 47
    assert winner["package"]["size_value"] is winner["package"]["gtin"] is None
    assert "unit_price" not in winner["package"]


async def test_promotion_evidence_is_scoped_and_switches_on_existing_deals(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    await expect_database(client, "ok")
    await catalog.settings(client)
    last = await wait_for_scan(client)
    key = (await catalog.watch(client, clock))["product_key"]
    database = client.server.app[DATABASE]
    now = clock.now()
    for store, scope, offsets, amount in (
        (METRO, "store", range(32, 46), 80), (METRO, "store", (1, 2, 3, 4), 110),
        (OTHER, "store", range(1, 60), 300), (METRO, "chain", range(1, 60), 900),
    ):
        for offset in offsets:
            seen = now - timedelta(days=offset)
            await database.record_observation(
                Offer("metro", store, scope, catalog.ean, catalog.product["title"], Decimal(amount),
                      catalog.product["web_url"], "in_stock", seen), seen,
            )

    async def toggle(enabled):
        policy = (await request(client, "GET", "/api/settings"))["policy"]
        await request(client, "POST", "/api/settings", json={"policy": {
            "schema_version": 1, "revision": policy["revision"], "values": {"promotion_evidence_enabled": enabled},
        }})

    async def fake():
        deal, = (await request(client, "GET", "/api/deals"))["fakes"]
        return deal

    catalog.offer(METRO, price=8800, discount={"status": True, "old_price": 11000})
    last = await scan(client, clock, last)
    plain = await fake()
    assert "promotion_evidence" not in plain["evaluation"]
    await toggle(True)
    assert await fake() == plain  # A stored evaluation without evidence cannot be reconstructed from a later series.
    await scan(client, clock, last)
    detailed = await fake()
    evidence = detailed["evaluation"]["promotion_evidence"]
    assert evidence["scope_id"] == METRO
    assert evidence["earlier"]["median"] == 80
    assert (evidence["before"]["maximum"], evidence["before"]["maximum_days"],
            evidence["before"]["observed"]) == (110, 4, 4)
    await toggle(False)
    del detailed["evaluation"]["promotion_evidence"]
    assert await fake() == detailed

    await toggle(True)
    catalog.offer(METRO, price=6400, discount={"status": True, "old_price": 19900})
    compared = await drive(clock, request(client, "GET", "/api/compare", params={"product_key": key}))
    offer, = compared["offers"]
    assert offer["evaluation"]["verdict"] == "great"
    assert "inflated_old_price" in offer["evaluation"]["flags"]
    assert offer["evaluation"]["promotion_evidence"]["reference"]["maximum"] == 110


async def test_discount_threshold_is_live_per_chain_in_compare_scan_and_plan(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    chains = {"metro": METRO, "megamarket": MEGAMARKET}
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("08:00",))
    await expect_database(client, "ok")
    await catalog.settings(client, chains=list(chains))
    last = await wait_for_scan(client)
    for chain in chains:
        await catalog.watch(client, clock, chain)
    for _ in range(15):
        clock.advance(timedelta(days=1))
        last = await wait_for_scan(client, last, clock=clock)
    for chain in chains:
        history = await request(client, "GET", "/api/history", params={"product_key": f"{chain}:{catalog.ean}"})
        assert len(history["points"]) == 15

    for store in chains.values():
        catalog.offer(store, price=7990)
        catalog.responses[catalog.search_route(store)] = replay_json(200, {
            "results": [{**catalog.product, "price": 7990, "discount": None}],
        })
    policy = (await request(client, "GET", "/api/settings"))["policy"]
    for preferred in chains:
        policy = (await request(client, "POST", "/api/settings", json={"policy": {
            "schema_version": 1, "revision": policy["revision"],
            "values": {"min_real_discount": 100, "min_real_discount_overrides": {preferred: 0}},
        }}))["policy"]
        clock.advance(timedelta(minutes=1))
        compared = await drive(clock, request(client, "GET", "/api/compare", params={"q": "гречка"}))
        verdicts = {offer["chain"]: offer["evaluation"]["verdict"] for offer in compared["offers"]}
        assert verdicts.keys() == chains.keys()
        assert {chain for chain, verdict in verdicts.items() if verdict in ("great", "good")} == {preferred}

        await request(client, "POST", "/api/scan")
        last = await wait_for_scan(client, last, clock=clock)
        deals = (await request(client, "GET", "/api/deals"))["deals"]
        assert {deal["offer"]["chain"] for deal in deals} == {preferred}

        for chain in chains:
            result = await drive(clock, request(client, "POST", "/api/plan", json={
                "items": [{"product_key": f"{chain}:{catalog.ean}", "amount": 1}], "criteria": {"chains": [chain]},
            }))
            store, = result["stores"]
            item, = store["items"]
            assert item["price"] == 79.9
            assert (item["verdict"] in ("great", "good")) == (chain == preferred), item


async def test_discount_snapshot_uses_history_and_survives_restart(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    source = ("GET", catalog.product["img"]["s350x350"])
    with BytesIO() as output, Image.new("RGB", (50, 50), "orange") as photo:
        photo.save(output, "JPEG")
        catalog.responses[source] = HttpResponse(200, output.getvalue(), {"Content-Type": "image/jpeg"})

    async def start():
        return await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)

    client = await start()
    await expect_database(client, "ok")
    assert await request(client, "GET", "/api/deals") == {"deals": [], "fakes": []}
    await catalog.settings(client)
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)
    last = await scan(client, clock, last)
    # Під час оновлення каталогу годинник рухається і між запитами до провайдера.
    for _ in range(13):
        clock.advance(timedelta(days=1))
        await request(client, "POST", "/api/scan")
        last = await wait_for_scan(client, last, clock=clock)
    empty = {"deals": [], "fakes": []}
    assert await request(client, "GET", "/api/deals") == empty
    history = await request(client, "GET", "/api/history",
                            params={"product_key": watch["product_key"]})
    assert len(history["points"]) == 14
    assert {point["price"] for point in history["points"]} == {100}
    assert history["ref_price"] == history["min_price_90d"] == 100

    promotion = {"status": True, "old_price": 10000, "due_date": "2025-02-23"}
    catalog.offer(METRO, price=7990, discount=promotion)
    clock.advance(timedelta(days=1))
    await request(client, "POST", "/api/scan")
    last = await wait_for_scan(client, last, clock=clock)
    snapshot = await request(client, "GET", "/api/deals")
    deal, = snapshot["deals"]
    assert snapshot["fakes"] == []
    assert deal["id"] == f"{watch['product_key']}@{METRO}@79.90"
    assert deal["watch_id"] == watch["id"]
    assert deal["evaluation"]["verdict"] == "great"
    assert deal["evaluation"]["history_days"] == 14
    assert deal["evaluation"]["ref_price"] == 100
    assert deal["offer"]["price"] == 79.90
    assert (deal["offer"]["promo_from"], deal["offer"]["promo_until"]) == (None, "2025-02-23")
    assert "онлайн-ціна 79.90 ₴" in deal["message"]
    assert deal["message"].count("акція до 23.02") == 1
    assert deal["chain_name"] == "МЕТРО"
    assert deal["message"].endswith(deal["offer"]["url"])
    await catalog.settings(client, chains=["metro", "megamarket"])
    search = ("GET", f"{ROOT}{MEGAMARKET}/products/search/?q={catalog.ean.removeprefix('0')}")
    catalog.responses[search] = replay_json(200, {"results": []})
    policy = (await request(client, "GET", "/api/settings"))["policy"]
    next_hour = (clock.now() + timedelta(minutes=1)).astimezone(ZoneInfo("Europe/Kyiv")).strftime("%H:%M")
    await request(client, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": policy["revision"], "values": {"scan_times_overrides": {
            "megamarket": [next_hour],
        }},
    }})
    catalog.offer(METRO, status=404)
    catalog.transport.requests.clear()
    clock.advance(timedelta(minutes=1))
    last = await wait_for_scan(client, last, clock=clock)
    assert catalog.transport.requests == [search]
    assert await request(client, "GET", "/api/deals") == snapshot
    catalog.offer(METRO, price=7990, discount=promotion)
    card_path = f"/api/deals/{quote(deal['id'], safe='')}/card.png"
    missing = {"error": "Пропозицію не знайдено"}
    assert await request(client, "GET", "/api/deals/unknown/card.png", status=404) == missing
    card = await read_png(client, card_path, (800, 420))
    assert await read_png(client, card_path, (800, 420)) == card
    assert catalog.transport.requests.count(source) == 1

    await client.close()
    client = await start()
    await expect_database(client, "ok")
    assert await request(client, "GET", "/api/deals") == snapshot
    assert (await health(client))["last_scan"] == last
    assert await read_png(client, card_path, (800, 420)) == card

    await catalog.settings(client, min_real_discount=30)
    last = await scan(client, clock, last)
    assert await request(client, "GET", "/api/deals") == empty
    await catalog.settings(client, min_real_discount=15)

    catalog.offer(METRO, price=7990, discount=promotion, available_for_cart=False)
    last = await scan(client, clock, last)
    assert await request(client, "GET", "/api/deals") == empty
    catalog.offer(METRO, price=7990, discount=promotion)
    last = await scan(client, clock, last)
    restored, = (await request(client, "GET", "/api/deals"))["deals"]
    assert restored["id"] == deal["id"]
    assert (restored["offer"]["promo_from"], restored["offer"]["promo_until"]) == (None, "2025-02-23")
    catalog.offer(METRO, status=404)
    last = await scan(client, clock, last)
    assert await request(client, "GET", "/api/deals") == empty
    assert await read_png(client, card_path, (800, 420)) == card

    catalog.offer(METRO, price=9500, discount={"status": True, "old_price": 15000, "due_date": "2025-02-23"})
    last = await scan(client, clock, last)
    snapshot = await request(client, "GET", "/api/deals")
    assert snapshot["deals"] == []
    fake, = snapshot["fakes"]
    assert fake["evaluation"]["verdict"] == "fake"
    assert fake["evaluation"]["real_pct"] == 5
    assert "inflated_old_price" in fake["evaluation"]["flags"]
    assert (fake["offer"]["promo_from"], fake["offer"]["promo_until"]) == (None, "2025-02-23")
    assert fake["message"].count("акція до 23.02") == 1
    await read_png(client, f"/api/deals/{quote(fake['id'], safe='')}/card.png", (800, 420))
    await client.close()
    for saved in (tmp_path / "cards").glob("*.png"):
        saved.unlink()
    clock.advance(timedelta(days=5))
    client = await start()
    await expect_database(client, "ok")
    assert await read_png(client, card_path, (800, 420)) == card
    assert catalog.transport.requests.count(source) == 1

    history_params = {"product_key": watch["product_key"]}
    history = await request(client, "GET", "/api/history", params=history_params)
    await request(client, "DELETE", f"/api/watchlist/{watch['id']}", status=204)
    assert await request(client, "GET", "/api/deals") == empty
    assert await request(client, "GET", "/api/watchlist") == []
    assert await request(client, "GET", "/api/history", params=history_params) == history
    revived = await request(client, "POST", "/api/watchlist", json=history_params)
    assert (revived["id"], revived["sources"]) == (watch["id"], ["manual"])
    clock.advance(timedelta(days=30))
    assert await request(client, "GET", card_path, status=404) == missing


async def test_active_scan_rejects_overlap_and_isolates_provider_failure(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("09:00",))
    await expect_database(client, "ok")
    await catalog.settings(client, chains=["metro", "megamarket"])
    last = await wait_for_scan(client)
    await catalog.watch(client, clock)
    other = await catalog.watch(client, clock, "megamarket")
    gate = asyncio.get_running_loop().create_future()
    route = catalog.detail_route(METRO)
    catalog.responses[route] = gate
    clock.advance(timedelta(hours=1))  # Плановий скан о 09:00.
    try:
        async with asyncio.timeout(3):
            while route not in catalog.transport.requests:
                clock.advance(timedelta(seconds=1))
                await asyncio.sleep(0.01)
        assert await request(client, "GET", "/api/scan") == {"running": True, "last_scan": last}
        assert await request(client, "POST", "/api/scan") == {"started": False}
    finally:
        if not gate.done():
            gate.set_result(replay_json(200, {"changed": True}))
    clock.advance(timedelta(seconds=1))
    finished = await wait_for_scan(client, last)
    assert await request(client, "GET", "/api/scan") == {"running": False, "last_scan": finished}
    assert (await health(client))["providers"]["metro"] == {"kind": "format_changed"}
    other_watch = next(w for w in await request(client, "GET", "/api/watchlist") if w["id"] == other["id"])
    assert other_watch["best"]["price"] == 100


async def test_scan_after_watch_and_store_changes(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    title = "Крупа гречана Metro Chef 1 кг"
    catalog.responses[catalog.search_route(OTHER)] = replay_json(200, {
        "results": [{**fixture("search-first"), "title": title}],
    })
    catalog.offer(OTHER, title=title)
    client = await open_client(postgres_dsn, transport=catalog.transport)
    await expect_database(client, "ok")
    await catalog.settings(client)
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)

    # Скан уже прочитав список стеження та вибраний магазин.
    gate = asyncio.get_running_loop().create_future()
    route = catalog.detail_route(METRO)
    catalog.responses[route] = gate
    clock.advance(timedelta(seconds=1))
    assert await request(client, "POST", "/api/scan") == {"started": True}
    try:
        async with asyncio.timeout(3):
            while route not in catalog.transport.requests:
                clock.advance(timedelta(seconds=1))
                await asyncio.sleep(0.01)
        settings = {"store_overrides": {"metro": OTHER}}
        assert (await request(client, "POST", "/api/settings?scan=true", json=settings))["scan_pending"]
        need = await request(client, "POST", "/api/watchlist?scan=true", json={"kind": "need", "query": "гречка"})
        assert (await request(client, "GET", "/api/scan"))["running"]
    finally:
        catalog.offer(METRO)
        if not gate.done():
            gate.set_result(catalog.responses[route])

    async with asyncio.timeout(3):
        while (await request(client, "GET", "/api/scan"))["running"]:
            clock.advance(timedelta(seconds=1))
            await asyncio.sleep(0.01)
    assert (await health(client))["last_scan"] != last
    watches = {item["id"]: item for item in await request(client, "GET", "/api/watchlist")}
    assert watches[watch["id"]]["best"]["store_id"] == OTHER
    assert watches[need["id"]]["best"]["store_id"] == OTHER
    assert not (await request(client, "POST", "/api/settings?scan=true", json=settings))["scan_pending"]


async def test_changes_automatic_store_only_after_three_consecutive_failures(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport)
    await expect_database(client, "ok")
    await catalog.settings(client)
    last = await wait_for_scan(client)
    await catalog.watch(client, clock)
    route = catalog.detail_route(METRO)
    failure = replay_json(200, {"changed": True})
    catalog.responses[route] = failure
    for _ in range(2):
        last = await scan(client, clock, last)
    catalog.offer(METRO, status=404)
    last = await scan(client, clock, last)
    assert "metro" not in (await health(client))["providers"]

    catalog.responses[route] = failure
    for expected in (METRO, METRO, "48215611"):
        last = await scan(client, clock, last)
        stores = await request(client, "GET", "/api/stores")
        assert stores["stores"][0]["store_id"] == expected

    await catalog.settings(client, store_overrides={"metro": METRO})
    for _ in range(3):
        last = await scan(client, clock, last)
    stores = await request(client, "GET", "/api/stores")
    assert (stores["stores"][0]["store_id"], stores["stores"][0]["manual"]) == (METRO, True)


async def test_one_catchup_scan_after_database_reconnect(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        client = await open_client(proxy.dsn, transport=catalog.transport, scan_times=("08:05", "08:10"))
        await expect_database(client, "ok")
        await catalog.settings(client)
        last = await wait_for_scan(client)
        await catalog.watch(client, clock)
        count = len(catalog.transport.requests)
        await proxy.disconnect()
        clock.advance(timedelta(minutes=15))
        await expect_unavailable(client, "/api/scan", method="POST")
        assert len(catalog.transport.requests) == count

        proxy.available = True
        async with asyncio.timeout(3):
            while (await health(client))["database"] != "ok":
                clock.advance(timedelta(seconds=5))
                await asyncio.sleep(0.01)
        await wait_for_scan(client, last)
        assert catalog.transport.requests[count:] == [catalog.detail_route(METRO)]
