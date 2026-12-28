import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.online.basket import OrderKey
from price_radar.app.online.panel import PUBLIC_ONLINE_PATH, SELECTION_PATH
from price_radar.app.online.service import OnlineBudgetDenied, OnlineService, as_basket_offer
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, IMAGES, MATCHING

from test_media import png
from test_product_panel import PREFIX, ready
from test_product_panel_photos import PHOTO, photo
from test_prom_online import CATEGORY as PROM_STOREFRONT
from test_prom_online import _url as _prom_url
from test_store_discovery import drive

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers"
CATEGORY = "tualetnaya-bumaga/fs/kilkist-v-upakovtsi-32"
MAU = "tualetnyi-papir-smarahd-2-sharovi-bilyi-96-110-mm-32-v-upakovtsi"
PROM = "https://prom.ua/ua/p1357829570-kontsentrirovannyj-fruktovyj-chaj.html"
PROM_IDS = ("1357829570", "1360539710", "1360555424")
ROZETKA = "https://rozetka.com.ua/ua"
ROZETKA_LIST = f"{ROZETKA}/rybnye-konservy-i-moreprodukty/c4628075/producer=banga/"
ROZETKA_BANGA = f"{ROZETKA}/611213699/p611213699/"
ROZETKA_OTHER = f"{ROZETKA}/644332730/p644332730/"
ROZETKA_HERRING = f"{ROZETKA}/644332568/p644332568/"
EPICENTR_URL = f"https://epicentrk.ua/ua/shop/{CATEGORY}/"
MAU_URL = f"https://maudau.com.ua/product/{MAU}"
MAU_SECTION = "tualetnyi-papir/kilkist_rulonivupakovok=32-sht-9"
MAU_LIST = f"https://maudau.com.ua/category/{MAU_SECTION}"
MAU_PHOTO = "https://image.maudau.com.ua/size/origin/products/a9/b9/5a/a9b95a4ffc36faa6dbd48f507feb32f5.jpg"
PROM_PHOTO = "https://images.prom.ua/3004091042_w700_h500_kontsentrirovannyj-fruktovyj-chaj.jpg"
EPICENTR_PHOTO = "https://cdn.27.ua/799/7c/5b/9141339_5.jpeg"
ROLE = ("POST", "http://supervisor/core/api/price_radar/catalog/access")
ADMIN = {**PREFIX, "X-Remote-User-Id": "a" * 32}
MEMBER = {**PREFIX, "X-Remote-User-Id": "b" * 32, "X-Remote-User-Admin": "true"}


def _target(source, key, *, kind="product", zone="kyiv", **fields):
    return {"source": source, "zone": zone, "kind": kind, "key": key, **fields}


def _response(relative):
    return HttpResponse(200, (FIXTURES / relative).read_bytes(), {})


def _online(api, clock, responses, *, browser=None):
    replay = ReplayTransport(responses)
    return OnlineService(api.app[DATABASE], HttpClient(replay, clock, MemoryPauseStore(), browser=browser), clock), replay


async def _budget(_host):
    pass


async def test_selected_sources_preserve_identity_and_daily_price(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    service, replay = _online(api, clock, {
        ("GET", EPICENTR_URL): _response("epicentr_online/category.html"),
        ("GET", MAU_URL): _response("maudau/product.html"),
        ("GET", PROM): _response("prom/retail-and-wholesale.html"),
    })
    targets = [_target("epicentr_online", CATEGORY, kind="category"), _target("maudau", MAU),
               _target("prom", PROM, kind="listing", zone="ukraine")]
    await service.save_selection({"revision": 0, "targets": targets})
    for job in await service.jobs(clock.today() - timedelta(days=1)):
        result = await service.run(job, budget=_budget)
        assert result["status"] == "observed"
    assert replay.requests == [("GET", EPICENTR_URL), ("GET", MAU_URL), ("GET", PROM)]

    # A new service reads durable data and doesn't enqueue the same completed window again.
    reader, _ = _online(api, clock, {})
    assert await reader.jobs(clock.today() - timedelta(days=1)) == ()
    view = await reader.read(limit=2)
    next_view = await reader.read(after=view["next"])
    items = view["offers"] + next_view["offers"]
    assert {(item["seller_id"], item["listing_id"], item["price_kop"]) for item in items
            if item["source"] == "epicentr_online"} == {
        ("epicentrk", "9141339", 63000), ("de58bcd6-73ef-4c7c-b1c5-3f8bb4a45405", "39340748", 69900),
        ("epicentrk", "9300069", 90700)}
    prom, = (await reader.read(source="prom"))["offers"]
    assert prom["price_kop"] == 60000
    assert [(term["minimum"], Decimal(term["price"])) for term in prom["quantity_terms"]] == [
        ("1", Decimal(600)), ("14", Decimal(348))]
    assert prom["zones"] == ["ukraine"] and prom["category"] == "tea"
    matched, = await reader.fresh_offers(gtins={"4820000000000"}, product_keys={prom["product_key"]})
    assert matched["product_key"] == prom["product_key"] and matched["price_kop"] == 60000
    assert await reader.fresh_offers(gtins={"4820000000000"}) == []
    offer = as_basket_offer(prom, item_id="tea", order=OrderKey("prom", "3325549", "online-order"),
                            confirmed_match=True)
    assert (offer.price[-1].minimum, offer.price[-1].price, offer.stock, offer.shipment_id, offer.fee_cents) == (
        Decimal(14), Decimal(348), None, None, None)
    assert not offer.new and not offer.complete
    assert as_basket_offer(prom, item_id="tea", order=OrderKey("prom", "another-seller", "online-order"),
                           confirmed_match=True) is None
    report = await reader.selection()
    reports = report["coverage"]
    assert {(row["source"], row["days"], row["mode"], row["requests"]) for row in reports} == {
        (source, days, "selection", 1) for source in ("prom", "maudau", "epicentr_online") for days in (7, 30)}
    assert {row["source"]: row["fresh"] for row in report["freshness"]} == {
        "prom": 1, "maudau": 1, "epicentr_online": 3}
    async with api.app[DATABASE].acquire() as conn:
        rows = await conn.fetch("SELECT product_key, scope_id, price, day, catalog_seen, watch_seen FROM prices")
        assert {row["product_key"]: row["price"] for row in rows} == {
            item["product_key"]: Decimal(item["price_kop"]) / 100 for item in items}
        assert all(row["scope_id"] == "*" and row["day"] == clock.today() and row["catalog_seen"]
                   and not row["watch_seen"] for row in rows)
        assert not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM offers)")
    clock.advance(timedelta(hours=24))
    expired_view = await reader.read()
    assert expired_view["checked_at"] == clock.now().isoformat()
    expired = expired_view["offers"]
    assert all((item["state"], item["availability"], item["price_kop"], item["reason"]) ==
               ("stale", "unknown", None, "confirmation_expired") for item in expired)
    assert {item["product_key"]: item["archive_price_kop"] for item in expired} == {
        item["product_key"]: item["price_kop"] for item in items}
    assert {item["archive_day"] for item in expired} == {(clock.today() - timedelta(days=1)).isoformat()}
    archived_prom, = (item for item in expired if item["source"] == "prom")
    assert archived_prom["archive_quantity_terms"] == prom["quantity_terms"] and not archived_prom["quantity_terms"]
    assert await reader.fresh_offers(gtins=(), product_keys={prom["product_key"]}) == []


async def test_online_history_http_projects_same_seller_quantity_excludes_delivery(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    service, replay = _online(api, clock, {("GET", PROM): _response("prom/retail-and-wholesale.html")})
    await service.save_selection({"revision": 0, "targets": [_target("prom", PROM, kind="listing", zone="ukraine")]})
    job, = await service.jobs(clock.today())
    assert (await service.run(job, budget=_budget))["status"] == "observed"
    offer, = (await service.read(source="prom"))["offers"]
    key = offer["product_key"]
    url = "/api/history"
    for amount, total in (("13", 7800), ("14", 4872)):
        response = await api.get(url, params={"product_key": key, "days": "all", "quantity": amount, "unit": "piece"})
        assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
        result = await response.json()
        assert (result["scope_id"], result["reference"], result["includes_delivery"]) == ("*", [], False)
        assert result["points"] == [{"price": total, "day": clock.today().isoformat(), "old_price": None}]
        assert (result["quantity"], result["current_price"], result["evaluation"]["history_days"]) == (int(amount), total, 0)
    for other in ({"store_id": "*"}, {"unit": "pack"}, {"days": "0"}, {"quantity": ["1", "14"]},
                  *({"quantity": raw} for raw in ["-1", "0", "0.5", "Infinity", "NaN", "1e10", "1.0000001", "1000000001"])):
        response = await api.get(url, params={"product_key": key, **other})
        assert response.status == 400
        await response.read()
    async with api.get(url, params={"product_key": key, "quantity": "1.5", "unit": "kg"}) as response:
        wrong_unit = await response.json()
        assert (wrong_unit["points"], wrong_unit["evaluation"], wrong_unit["current_price"]) == ([], None, None)
    clock.advance(timedelta(hours=24))
    async with api.get(url, params={"product_key": key, "quantity": "14", "days": "1"}) as response:
        expired = await response.json()
        assert (expired["points"], expired["state"], expired["current_price"], expired["evaluation"]) == ([], "stale", None, None)
        assert expired["ref_price"] == 4872
    assert replay.requests == [("GET", PROM)]


async def test_same_title_variants_are_independent_and_reused_id_is_quarantined(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    first, second = "1360539710", "1360555424"
    urls = {key: f"https://prom.ua/ua/p{key}-kontsentrirovannyj-fruktovyj-chaj.html" for key in (first, second)}
    replies = {("GET", url): _response(f"prom/{key}.html") for key, url in urls.items()}
    service, _ = _online(api, clock, replies)
    await service.save_selection({"revision": 0, "targets": [_target("prom", url) for url in urls.values()]})
    for job in await service.jobs(clock.today()):
        # Restarting uses the same data; separate clients here avoid advancing time for the host cadence.
        reader, _ = _online(api, clock, replies)
        assert (await reader.run(job, budget=_budget))["accepted"] == 1
    items = {item["listing_id"]: item for item in (await service.read())["offers"]}
    assert items[first]["title"] == items[second]["title"]
    assert items[first]["product_key"] != items[second]["product_key"]
    initial_day = clock.today()
    initial_price = Decimal(items[first]["price_kop"]).scaleb(-2)
    key = ("GET", urls[first])
    changed = replies[key].body.replace(items[first]["title"].encode(), b"Another verified product")
    assert changed != replies[key].body
    replies[key] = HttpResponse(200, changed, {})
    clock.advance(timedelta(days=1))
    for job in await service.jobs(clock.today()):
        reader, _ = _online(api, clock, replies)
        result = await reader.run(job, budget=_budget)
        if job.selection.target.key == urls[first]:
            assert (result["status"], result["accepted"]) == ("partial", 0)
        else:
            assert result["accepted"] == 1
    items = {item["listing_id"]: item for item in (await service.read())["offers"]}
    assert (items[first]["reason"], items[first]["price_kop"], items[first]["archive_price_kop"]) == (
        "identity_conflict", None, None)
    assert items[second]["state"] == "fresh"
    async with reader.history(items[first]["product_key"], None) as quarantined:
        assert quarantined.reason == "identity_conflict"
        assert quarantined.evaluation is None and quarantined.current_price is None
        assert [point async for point in quarantined.points] == []
    async with reader.history(items[second]["product_key"], None) as unaffected:
        assert unaffected.state == "fresh" and unaffected.current_price is not None
        assert [point["price"] async for point in unaffected.points] == [unaffected.current_price] * 2
    async with api.app[DATABASE].acquire() as conn:
        prior, = await conn.fetch("SELECT day, price FROM prices WHERE product_key=$1", items[first]["product_key"])
        assert (prior["day"], prior["price"]) == (initial_day, initial_price)


@pytest.mark.parametrize("source, key, url, fixture, price_kop", [
    ("maudau", MAU, MAU_URL, "maudau/product.html", 79000),
    ("rozetka", ROZETKA_BANGA, ROZETKA_BANGA, "rozetka/banga.html", 16500),
])
@pytest.mark.parametrize("code, status, state", [(404, "not_seen", "fresh"), (410, "closed", "closed"),
                                                (403, "unavailable", "fresh"), (429, "unavailable", "fresh")])
async def test_gone_requires_exact_evidence(open_client, postgres_dsn, clock, source, key, url, fixture, price_kop,
                                            code, status, state):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", url)
    replies = {route: _response(fixture)}
    browser = ReplayTransport({})
    service, replay = _online(api, clock, replies, browser=browser)
    day = clock.today()
    await service.save_selection({"revision": 0, "targets": [_target(source, key)]})
    initial, = await service.jobs(day - timedelta(days=1))
    await service.run(initial, budget=_budget)
    clock.advance(timedelta(minutes=1))
    replies[route] = HttpResponse(code, b"", {"cf-mitigated": "challenge"} if code == 403 else {})
    refreshed, = await service.jobs(day)
    result = await service.run(refreshed, budget=_budget)
    assert result["status"] == status and result["reason"] == f"http_{code}"
    public = await service.read()
    item, = public["offers"]
    assert item["state"] == state and item["price_kop"] == (price_kop if state == "fresh" else None)
    capability = next(entry for entry in public["sources"] if entry["source"] == source)
    assert capability["last_attempt"]["reason"] == f"http_{code}"
    assert replay.requests == [route, route] and not browser.requests


async def test_budget_and_policy_revision_are_checked_before_io_and_commit(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    entered, resume = asyncio.Event(), asyncio.Event()

    async def delayed():
        entered.set()
        await resume.wait()
        return _response("maudau/product.html")

    replies = {("GET", MAU_URL): _response("maudau/product.html")}
    service, replay = _online(api, clock, replies)
    day = clock.today()
    await service.save_selection({"revision": 0, "targets": [_target("maudau", MAU)]})
    denied, = await service.jobs(day - timedelta(days=1))

    async def exhausted(host):
        assert host == "maudau.com.ua"
        raise OnlineBudgetDenied("host_budget_exhausted")

    result = await service.run(denied, budget=exhausted)
    assert (result["reason"], result["requests"], replay.requests) == ("host_budget_exhausted", 0, [])
    job, = await service.jobs(day)
    replies[("GET", MAU_URL)] = delayed()
    task = asyncio.create_task(service.run(job, budget=_budget))
    await asyncio.wait_for(entered.wait(), 2)
    try:
        async with api.app[DATABASE].acquire() as conn, conn.transaction():
            await conn.execute("""
                INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                    ('policy.catalog_excluded_categories','["dairy"]')
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """)
    finally:
        resume.set()
    assert await task == {"status": "superseded", "reason": "policy_or_selection_changed"}
    assert (await service.read())["offers"] == []
    assert await service.run(job, budget=_budget) == {"status": "superseded", "reason": "policy_or_selection_changed"}
    assert replay.requests == [("GET", MAU_URL)]
    assert await service.jobs(day) == ()
    async with api.app[DATABASE].acquire() as conn:
        assert not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM prices)")


async def test_maudau_mixed_feed_preserves_only_the_allowed_species(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    cats = "sukhyi-korm-dlia-kotiv"
    request = ("GET", f"https://maudau.com.ua/category/{cats}")
    service, replay = _online(api, clock, {request: _response("maudau/pet-food.html")})
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", key, kind="category") for key in (
            cats, "sukhyi-korm-dlia-sobak", "moloko", "chai-2", "tualetnyi-papir/kilkist_rulonivupakovok=32-sht-9")
    ]})
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                ('policy.catalog_collection_mode','"selected"'),
                ('policy.catalog_included_categories','["pet_food","pasta"]'),
                ('policy.catalog_excluded_categories','["pets"]')
        """)
    assert await service.jobs(clock.today()) == ()
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            UPDATE settings SET value = '2' WHERE key = 'policy_revision';
            UPDATE settings SET value = '["dog_food"]' WHERE key = 'policy.catalog_excluded_categories'
        """)
    job, = await service.jobs(clock.today())
    assert job.selection.target.key == cats
    result = await service.run(job, budget=_budget)
    assert (result["inspected"], result["accepted"], result["excluded"], result["requests"]) == (2, 1, 1, 1)
    offer, = (await service.read())["offers"]
    assert (offer["category"], offer["listing_id"], offer["price_kop"]) == ("cat_food", "2585586", 72000)
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM online_observations") == 1
        assert await conn.fetchval("SELECT count(*) FROM prices WHERE product_key LIKE 'maudau:%'") == 1
    assert replay.requests == [request]


async def test_admin_labels_use_only_current_confirmed_target_data(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)
    service, replay = _online(api, clock, {route: _response("maudau/category.html")})
    targets = [_target("maudau", MAU, category=MAU_SECTION), _target("maudau", MAU_SECTION, kind="category"),
               _target("maudau", "sukhyi-korm-dlia-kotiv", kind="category"),
               _target("prom", "1357829570", category=PROM_STOREFRONT),
               _target("epicentr_online", CATEGORY, kind="category"),
               _target("maudau", "other", kind="category"),
               _target("maudau", MAU, category=MAU_SECTION, zone="another")]
    initial = await service.save_selection({"revision": 0, "targets": targets})
    assert [t.get("section_title") for t in initial["targets"]] == [
        "Туалетний папір", "Туалетний папір", None, "Чай", "Туалетний папір", None, "Туалетний папір"]
    assert all("display_title" not in item for item in initial["targets"]) and not replay.requests
    first, *_ = await service.jobs(clock.today())
    await service.run(first, budget=_budget)
    selected = (await service.selection())["targets"]
    assert "Каховинська папірня Смарагд" in selected[0]["display_title"]
    assert all("display_title" not in item for item in selected[1:])
    # Ідентифікатори залишаються стабільними після зміни порядку та перезапуску.
    restarted, offline = _online(api, clock, {})
    saved = await restarted.save_selection({"revision": 1, "targets": targets[::-1]})
    assert saved["targets"][-1]["display_title"] == selected[0]["display_title"]
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT targets FROM online_selection") == targets[::-1]
    clock.advance(timedelta(hours=24))
    after = (await restarted.selection())["targets"][-1]
    assert "display_title" not in after and after["section_title"] == "Туалетний папір"
    assert replay.requests == [route] and not offline.requests


async def test_a_different_zone_cannot_renew_a_target_display_title(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)
    service, replay = _online(api, clock, {route: _response("maudau/category.html")})
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", MAU, category=MAU_SECTION, zone=zone) for zone in ("kyiv", "another")]})
    first, second = await service.jobs(clock.today())
    await service.run(first, budget=_budget)
    clock.advance(timedelta(hours=2))
    await service.run(second, budget=_budget)
    assert all("display_title" in item for item in (await service.selection())["targets"])
    clock.advance(timedelta(hours=22))
    old, current = (await service.selection())["targets"]
    assert "display_title" not in old and "Смарагд" in current["display_title"]
    assert replay.requests == [route, route]


async def test_ambiguous_sellers_do_not_supply_a_target_title(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)
    page = _response("maudau/category.html")
    replies = {route: page}
    service, replay = _online(api, clock, replies)
    await service.save_selection({"revision": 0, "targets": [_target("maudau", MAU, category=MAU_SECTION)]})
    initial, = await service.jobs(clock.today() - timedelta(days=1))
    await service.run(initial, budget=_budget)
    assert "display_title" in (await service.selection())["targets"][0]
    clock.advance(timedelta(minutes=5))
    replies[route] = HttpResponse(200, page.body.replace(b"600}", b"777}"), {})
    current, = await service.jobs(clock.today())
    await service.run(current, budget=_budget)
    assert {o["seller_id"] for o in (await service.read())["offers"]} == {"600", "777"}
    assert "display_title" not in (await service.selection())["targets"][0]
    assert replay.requests == [route, route]


@pytest.mark.parametrize("exclude", [True, False])
async def test_inactive_or_out_of_scope_product_is_never_used_as_an_admin_title(
    open_client, postgres_dsn, clock, exclude,
):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)
    page = _response("maudau/category.html")
    replies = {route: page}
    service, replay = _online(api, clock, replies)
    await service.save_selection({"revision": 0, "targets": [_target("maudau", MAU, category=MAU_SECTION)]})
    initial, = await service.jobs(clock.today() - timedelta(days=1))
    await service.run(initial, budget=_budget)
    assert "display_title" in (await service.selection())["targets"][0]
    if exclude:
        async with api.app[DATABASE].acquire() as conn:
            await conn.execute("""
                INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                    ('policy.catalog_excluded_categories','["toilet_paper"]')
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """)
    else:
        clock.advance(timedelta(minutes=1))
        replies[route] = HttpResponse(200, page.body.replace(MAU.encode(), b"other-item"), {})
        job, = await service.jobs(clock.today())
        assert (await service.run(job, budget=_budget))["status"] == "not_seen"
    row, = (await service.selection())["targets"]
    assert "display_title" not in row
    if exclude:
        assert row["scope_reason"] == "outside_scope" and "section_title" not in row
    saved = await service.save_selection({"revision": 1, "targets": [_target("maudau", MAU, category=MAU_SECTION)]})
    assert "display_title" not in saved["targets"][0]
    assert "display_title" not in (await service.selection())["targets"][0]
    assert replay.requests == [route] * (1 if exclude else 2)


async def test_same_page_links_and_results_survive_restart_and_target_removal(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)
    service, replay = _online(api, clock, {route: _response("maudau/category.html")})
    selected = _target("maudau", MAU, category=MAU_SECTION)
    await service.save_selection({"revision": 0, "targets": [
        selected, _target("maudau", MAU_SECTION, kind="category"),
        _target("maudau", "other", category=MAU_SECTION),
        _target("maudau", MAU, kind="listing", category=MAU_SECTION),
    ]})
    for job in await service.jobs(clock.today()):
        await service.run(job, budget=_budget)
        clock.advance(timedelta(seconds=3))
    assert replay.requests == [route]
    reader, after = _online(api, clock, {})
    assert await reader.jobs(clock.today()) == ()
    assert await reader.run(job, budget=_budget) == {"status": "already_finished"}
    report = await reader.selection()
    assert [(r["status"], r["requests"], r["inspected"], r["accepted"], r["unresolved"])
            for r in (t["latest"] for t in report["targets"])] == [
        ("observed", 1, 1, 1, 0), ("partial", 0, 3, 2, 1), ("not_seen", 0, 0, 0, 0), ("observed", 0, 1, 1, 0)]
    assert sum(r["requests"] for r in report["coverage"] if r["days"] == 7) == 1
    assert report["freshness"][0]["fresh"] == 1
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM online_target_observations") == 4
        assert await conn.fetchval("SELECT count(*) FROM online_observations") == 2
        assert await conn.fetchval("SELECT price FROM prices WHERE product_key LIKE 'maudau:%'") == 790
        assert await conn.fetchval("SELECT count(*) FROM prices WHERE product_key LIKE 'maudau:%'") == 1
    await reader.save_selection({"revision": 1, "targets": [selected]})
    item, = (await reader.read())["offers"]
    assert (item["listing_id"], item["price_kop"]) == ("3526272", 79000)
    assert after.requests == []


async def test_contradictory_seller_listing_is_not_accepted_under_a_second_slug(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    page = _response("maudau/category.html").body.replace(b"4960472", b"3526272").replace(b"824}", b"600}")
    service, replay = _online(api, clock, {("GET", MAU_LIST): HttpResponse(200, page, {})})
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", MAU, category=MAU_SECTION), _target("maudau", MAU_SECTION, kind="category")]})
    job, *_ = await service.jobs(clock.today())
    result = await service.run(job, budget=_budget)
    assert (result["status"], result["unresolved"], result["accepted"]) == ("partial", 1, 0)
    assert replay.requests == [("GET", MAU_LIST)]
    assert (await service.read())["offers"] == []
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM prices WHERE product_key LIKE 'maudau:%'") == 0


async def test_only_requested_online_listings_share_a_page_and_never_other_zones(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", EPICENTR_URL)
    service, replay = _online(api, clock, {route: _response("epicentr_online/category.html")})
    await service.save_selection({"revision": 0, "targets": [
        _target("epicentr_online", "39340748", kind="listing", category=CATEGORY),
        _target("epicentr_online", "9300069", category=CATEGORY, zone="another"),
        _target("epicentr_online", "9141339", category=CATEGORY),
        _target("epicentr_online", "999999", category=CATEGORY),
        _target("epicentr_online", "9300069", category=CATEGORY.partition("/")[0]),
    ]})
    first, *_ = await service.jobs(clock.today())
    await service.run(first, budget=_budget)
    assert {o["listing_id"] for o in (await service.read())["offers"]} == {"39340748", "9141339"}
    assert [target["latest"] and target["latest"]["status"] for target in (await service.selection())["targets"]] == [
        "observed", None, "observed", "not_seen", None]
    assert replay.requests == [route]
    assert len(await service.jobs(clock.today())) == 2


@pytest.mark.parametrize("code, status, reason", [
    (403, "unavailable", "http_403"), (410, "unavailable", "http_410"),
    (200, "format_changed", "source_format_changed"),
])
async def test_shared_page_failure_records_each_target_without_another_attempt(
    open_client, postgres_dsn, clock, code, status, reason,
):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)
    service, replay = _online(api, clock, {route: HttpResponse(code, b"<html></html>", {})})
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", MAU_SECTION, kind="category"), _target("maudau", MAU, category=MAU_SECTION)]})
    job, *_ = await service.jobs(clock.today())
    await service.run(job, budget=_budget)
    assert await service.jobs(clock.today()) == ()
    assert [(r["status"], r["reason"], r["requests"]) for r in (t["latest"] for t in (await service.selection())["targets"])] == [
        (status, reason, 1), (status, reason, 0)]
    assert not (await service.read())["offers"] and replay.requests == [route]


@pytest.mark.parametrize("policy_changed", [True, False])
async def test_shared_page_is_atomic_on_policy_change_and_window_end(
    open_client, postgres_dsn, clock, policy_changed,
):
    api = await open_client(postgres_dsn)
    await ready(api)
    route = ("GET", MAU_LIST)

    async def page():
        if policy_changed:
            async with api.app[DATABASE].acquire() as conn:
                await conn.execute("""
                    INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                        ('policy.catalog_excluded_categories','["toilet_paper"]')
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """)
        return _response("maudau/category.html")

    async def end_window(conn):
        assert await conn.fetchval("SELECT count(*) FROM online_runs") == 2
        assert await conn.fetchval("SELECT count(*) FROM online_target_observations") == 3
        return False

    service, replay = _online(api, clock, {route: page()})
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", MAU, category=MAU_SECTION), _target("maudau", MAU_SECTION, kind="category")]})
    job, *_ = await service.jobs(clock.today())
    result = await service.run(job, budget=_budget, permits_commit=end_window)
    assert result["status"] == "superseded" and replay.requests == [route]
    async with api.app[DATABASE].acquire() as conn:
        for table in ("online_runs", "online_target_observations", "online_observations", "prices"):
            assert not await conn.fetchval(f"SELECT EXISTS(SELECT FROM {table})")
    if policy_changed:
        assert not await service.jobs(clock.today())
    else:
        reader, second = _online(api, clock, {route: _response("maudau/category.html")})
        retry, = await reader.jobs(clock.today())
        assert (await reader.run(retry, budget=_budget))["accepted"] == 1
        assert second.requests == [route] and not await reader.jobs(clock.today())


async def test_maudau_grid_and_card_share_historical_bulk_terms(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    slug = "sukhe-moloko-zhyrnist-12-1-kh"
    replies = {("GET", "https://maudau.com.ua/category/moloko"): _response("maudau/milk.html"),
               ("GET", f"https://maudau.com.ua/product/{slug}"): _response("maudau/wholesale.html")}
    service, replay = _online(api, clock, replies)
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", "moloko", kind="category"), _target("maudau", slug)]})
    for job in await service.jobs(clock.today()):
        assert (await service.run(job, budget=_budget))["accepted"] == 1
        clock.advance(timedelta(seconds=1))
    offer, = (await service.read())["offers"]
    assert (offer["price_kop"], offer["seller_id"], offer["listing_id"]) == (34900, "1075", "6541512")
    assert (offer["category"], offer["category_title"]) == ("dairy", "Молочні продукти")
    assert replay.requests == list(replies)
    for qty, expected in ((1, 349), (2, 698), (3, 1017)):
        async with service.history(offer["product_key"], None, quantity=Decimal(qty)) as history:
            assert history.current_price == expected
            assert [point["price"] async for point in history.points] == [expected]


@pytest.mark.parametrize("detail_first, elapsed", [(True, 1), (False, 1), (False, 0)])
async def test_maudau_category_and_card_keep_known_pack_and_isolate_real_change(
    open_client, postgres_dsn, clock, detail_first, elapsed,
):
    api = await open_client(postgres_dsn)
    await ready(api)
    section = "tualetnyi-papir/kilkist_rulonivupakovok=32-sht-9"
    replies = {("GET", MAU_URL): _response("maudau/product.html"),
               ("GET", f"https://maudau.com.ua/category/{section}"): _response("maudau/category.html")}
    service, _ = _online(api, clock, replies)
    targets = [_target("maudau", MAU), _target("maudau", MAU, category=section)]
    await service.save_selection({"revision": 0, "targets": targets if detail_first else targets[::-1]})
    for job in await service.jobs(clock.today()):
        reader, _ = _online(api, clock, replies)
        assert (await reader.run(job, budget=_budget))["accepted"] == 1
        clock.advance(timedelta(seconds=elapsed))
    offer, = (await service.read())["offers"]
    assert (offer["package_count"], offer["state"], offer["price_kop"]) == (32, "fresh", 79000)
    clock.advance(timedelta(days=1))
    body = replies["GET", MAU_URL].body
    body = body.replace('32 шт\\"'.encode(), '16 шт\\"'.encode())
    replies["GET", MAU_URL] = HttpResponse(200, body, {})
    job = next(job for job in await service.jobs(clock.today()) if job.selection.target.category is None)
    assert (await service.run(job, budget=_budget))["reason"] == "identity_conflict"
    offer, = (await service.read())["offers"]
    assert offer["price_kop"] is None and offer["reason"] == "identity_conflict"


def _prom_listing(listing, *, category=PROM_STOREFRONT, kind="listing", zone="kyiv"):
    return _target("prom", listing, category=category, kind=kind, zone=zone)


def _prom_replies():
    return {("GET", PROM_STOREFRONT): _response("prom/category.html"),
            ("GET", PROM): _response("prom/retail-and-wholesale.html"),
            **{("GET", _prom_url(listing)): _response(f"prom/{listing}.html") for listing in PROM_IDS[1:]},
            ("GET", _prom_url("1360517599")): HttpResponse(404, b"", {}),
            ("GET", _prom_url("1356275309")): HttpResponse(404, b"", {})}


async def test_prom_storefront_prioritizes_exact_cards_and_shares_only_matching_aliases(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    first, second, third = PROM_IDS
    replies = _prom_replies()
    route = ("GET", PROM_STOREFRONT)
    page = replies[route].body.replace(b'data-product-id="1360517599" data-company-id="3325549"',
                                       b'data-product-id="1360517599" data-company-id="88221"')
    replies[route] = HttpResponse(200, page, {})
    service, replay = _online(api, clock, replies)
    alias = _prom_url(second).replace("https://prom.ua", "https://welvart.prom.ua")
    wrong_path = alias.replace("kontsentrirovannyj", "other")
    day = clock.today()
    await service.save_selection({"revision": 0, "targets": [
        _target("prom", PROM_STOREFRONT, kind="category"),
        _prom_listing(second), _prom_listing(first), _prom_listing(alias, kind="product"),
        _prom_listing(wrong_path), _prom_listing("999999"),
        _prom_listing(second, zone="ukraine"),
        _prom_listing(second, category=PROM_STOREFRONT + "-other"),
    ]})
    job, *_ = await service.jobs(day)
    await drive(clock, service.run(job, budget=_budget))
    assert replay.requests == [route, ("GET", _prom_url(second)), ("GET", PROM), ("GET", _prom_url(third))]
    report = await service.selection()
    latest = [t["latest"] for t in report["targets"]]
    assert [(r["status"], r["requests"], r["accepted"], r["unresolved"]) for r in latest[:6]] == [
        ("partial", 2, 3, 2), ("observed", 1, 1, 0), ("observed", 1, 1, 0),
        ("observed", 0, 1, 0), ("partial", 0, 0, 1), ("not_seen", 0, 0, 0),
    ]
    assert latest[6:] == [None, None]
    assert sum(r["requests"] for r in report["coverage"] if r["days"] == 7) == len(replay.requests)
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM online_target_observations") == 6
        assert await conn.fetchval("SELECT count(*) FROM prices") == 3


@pytest.mark.parametrize("failure", ["detail", "list", "other_seller"])
async def test_prom_grouped_gone_is_local_to_the_confirmed_card_and_seller(open_client, postgres_dsn, clock, failure):
    api = await open_client(postgres_dsn)
    await ready(api)
    first, second, third = PROM_IDS
    replies = _prom_replies()
    service, replay = _online(api, clock, replies)
    day = clock.today()
    targets = [_target("prom", PROM_STOREFRONT, kind="category"), *map(_prom_listing, PROM_IDS)]
    await service.save_selection({"revision": 0, "targets": targets})
    job, *_ = await service.jobs(day - timedelta(days=1))
    await drive(clock, service.run(job, budget=_budget))

    route = ("GET", PROM_STOREFRONT)
    replies[("GET", _prom_url(second))] = HttpResponse(410, b"", {})
    replies[("GET", _prom_url(third))] = HttpResponse(404, b"", {})
    if failure == "list":
        replies[route] = HttpResponse(410, b"", {})
    elif failure == "other_seller":
        replies[route] = HttpResponse(200, replies[route].body.replace(b"3325549", b"88221"), {})
    job, = await service.jobs(day)
    await drive(clock, service.run(job, budget=_budget))
    latest = [t["latest"] for t in (await service.selection())["targets"]]
    if failure == "list":
        assert [(r["status"], r["reason"], r["requests"]) for r in latest] == [
            ("unavailable", "http_410", 1), *[("unavailable", "http_410", 0)] * 3,
        ]
        assert replay.requests[4:] == [route]
    else:
        first_status = ("observed", None, 1) if failure == "detail" else ("partial", "incomplete_source_evidence", 1)
        assert [(r["status"], r["reason"], r["requests"]) for r in latest] == [
            ("partial", "incomplete_source_evidence", 1), first_status,
            ("closed", "http_410", 1), ("not_seen", "http_404", 1),
        ]
        assert replay.requests[4:] == [route, *(("GET", _prom_url(listing)) for listing in PROM_IDS)]
    assert {o["listing_id"]: (o["state"], o["price_kop"]) for o in (await service.read(source="prom"))["offers"]} == {
        first: ("fresh", 60000), second: ("closed", None) if failure == "detail" else ("fresh", 60000),
        third: ("fresh", 60000),
    }


async def test_prom_over_three_exact_ids_split_without_repeating_cards_or_starving_later_targets(
    open_client, postgres_dsn, clock,
):
    api = await open_client(postgres_dsn)
    await ready(api)
    replies = _prom_replies()
    fourth = "1360517599"
    body = replies[("GET", _prom_url(PROM_IDS[-1]))].body.replace(PROM_IDS[-1].encode(), fourth.encode())
    replies[("GET", _prom_url(fourth))] = HttpResponse(200, body, {})
    route = ("GET", PROM_STOREFRONT)
    page = replies[route].body.replace(b'data-product-id="1356275309" data-company-id="3325549"',
                                       b'data-product-id="1356275309" data-company-id="88221"')
    replies[route] = HttpResponse(200, page, {})
    service, replay = _online(api, clock, replies)
    first, second, third = PROM_IDS
    day = clock.today()
    await service.save_selection({"revision": 0, "targets": [
        _prom_listing("1356275309"), _prom_listing(first), _prom_listing(second),
        _prom_listing(third), _prom_listing(fourth), _prom_listing(PROM, kind="product"),
        _target("prom", PROM_STOREFRONT, kind="category"),
    ]})
    job, *_ = await service.jobs(day)
    await drive(clock, service.run(job, budget=_budget))
    assert replay.requests == [route, ("GET", PROM), ("GET", _prom_url(second))]
    job, = await service.jobs(day)
    await drive(clock, service.run(job, budget=_budget))
    assert replay.requests[3:] == [route, ("GET", _prom_url(third)), ("GET", _prom_url(fourth))]
    assert not await service.jobs(day)
    latest = [t["latest"] for t in (await service.selection())["targets"]]
    assert [(r["status"], r["accepted"], r["requests"]) for r in latest] == [
        ("partial", 0, 1), ("observed", 1, 1), ("observed", 1, 1),
        ("observed", 1, 2), ("observed", 1, 1), ("observed", 1, 0), ("partial", 2, 0),
    ]


@pytest.mark.parametrize("stop", [403, 429, "budget"])
async def test_prom_later_card_pause_or_budget_denial_preserves_confirmed_matches(open_client, postgres_dsn, clock, stop):
    api = await open_client(postgres_dsn)
    await ready(api)
    replies = _prom_replies()
    first, second, _ = PROM_IDS
    if stop != "budget":
        replies[("GET", _prom_url(second))] = HttpResponse(stop, b"", {})
    service, replay = _online(api, clock, replies)
    await service.save_selection({"revision": 0, "targets": list(map(_prom_listing, PROM_IDS))})

    async def budget(host):
        if stop == "budget" and host == "prom.ua" and ("GET", PROM) in replay.requests:
            raise OnlineBudgetDenied("host_budget_exhausted")

    job, *_ = await service.jobs(clock.today())
    await drive(clock, service.run(job, budget=budget))
    reason = "host_budget_exhausted" if stop == "budget" else f"http_{stop}"
    latest = [t["latest"] for t in (await service.selection())["targets"]]
    assert [(r["status"], r["reason"], r["requests"]) for r in latest] == [
        ("observed", None, 2), ("unavailable", reason, int(stop != "budget")), ("unavailable", reason, 0),
    ]
    assert replay.requests == [("GET", PROM_STOREFRONT), ("GET", PROM)] + (
        [] if stop == "budget" else [("GET", _prom_url(second))]
    )
    assert [(o["listing_id"], o["price_kop"]) for o in (await service.read(source="prom"))["offers"]] == [(first, 60000)]


@pytest.mark.parametrize("phase", ["before_second_send", "during_second_response"])
async def test_prom_grouped_rechecks_revision_after_budget_and_before_commit(open_client, postgres_dsn, clock, phase):
    api = await open_client(postgres_dsn)
    await ready(api)
    replies = _prom_replies()
    service, replay = _online(api, clock, replies)
    second = ("GET", _prom_url(PROM_IDS[1]))
    await service.save_selection({"revision": 0, "targets": list(map(_prom_listing, PROM_IDS[:2]))})
    job, *_ = await service.jobs(clock.today())

    async def change_selection():
        # Старий пакет має відкинути й першу, уже прочитану картку.
        await service.save_selection({"revision": 1, "targets": []})

    async def budget(host):
        if phase == "before_second_send" and host == "prom.ua" and ("GET", PROM) in replay.requests:
            await change_selection()

    async def final_response():
        await change_selection()
        return _response(f"prom/{PROM_IDS[1]}.html")

    response = final_response() if phase == "during_second_response" else None
    if response is not None:
        replies[second] = response
    try:
        result = await drive(clock, service.run(job, budget=budget))
    finally:
        if response is not None:
            response.close()
    assert result == {"status": "superseded", "reason": "policy_or_selection_changed"}
    assert replay.requests == [("GET", PROM_STOREFRONT), ("GET", PROM)] + (
        [second] if phase == "during_second_response" else []
    )
    async with api.app[DATABASE].acquire() as conn:
        for table in ("online_runs", "online_target_observations", "online_observations", "prices"):
            assert not await conn.fetchval(f"SELECT EXISTS(SELECT FROM {table})")


async def test_only_canned_fish_uses_confirmed_shelves_and_ignores_redirects(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    maudau = "miasni-ta-rybni-konservy/typ_272=shproty-2"
    epicentr = "rybnye-konservy/fs/vyd-ryby-shprota"
    pages = {
        ("GET", f"https://maudau.com.ua/category/{maudau}"): _response("maudau/sprats.html"),
        ("GET", f"https://epicentrk.ua/ua/shop/{epicentr}/"): _response("epicentr_online/sprats.html"),
    }
    service, replay = _online(api, clock, pages)
    await service.save_selection({"revision": 0, "targets": [
        _target("maudau", maudau, kind="category"),
        _target("epicentr_online", epicentr, kind="category"),
        _target("epicentr_online", CATEGORY, kind="category"),
        _target("maudau", "sukhyi-korm-dlia-kotiv", kind="category"),
    ]})
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                ('policy.catalog_collection_mode','"selected"'),
                ('policy.catalog_included_categories','["canned_fish","rice"]'),
                ('policy.catalog_excluded_categories','["fish"]')
        """)
    assert await service.jobs(clock.today()) == ()
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            UPDATE settings SET value = '2' WHERE key = 'policy_revision';
            UPDATE settings SET value = '["pets"]' WHERE key = 'policy.catalog_excluded_categories'
        """)
    jobs = await service.jobs(clock.today())
    assert {job.selection.target.key for job in jobs} == {maudau, epicentr}
    for job in jobs:
        result = await service.run(job, budget=_budget)
        assert result["requests"] == 1
    assert sorted(replay.requests) == sorted(pages)
    offers = (await service.read())["offers"]
    assert {(o["category"], o["listing_id"], o["seller_id"], o["price_kop"]) for o in offers} == {
        ("canned_fish", "5627211", "746", 12300),
        ("canned_fish", "1723141", "epicentrk", 17520),
        ("canned_fish", "37694048", "4d5f803a-128e-4419-9737-cc710657e967", 14800),
    }
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM online_observations") == 3
        assert await conn.fetchval("SELECT count(*) FROM prices WHERE product_key LIKE 'maudau:%'") == 1


async def test_selected_online_groups_skip_known_shelves_and_qualify_one_prom_listing(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    service, replay = _online(api, clock, {
        ("GET", PROM_STOREFRONT): _response("prom/category.html"),
        ("GET", PROM): _response("prom/retail-and-wholesale.html"),
    })
    await service.save_selection({"revision": 0, "targets": [
        _target("epicentr_online", CATEGORY, kind="category"),
        _target("epicentr_online", "9141339", kind="listing", category=CATEGORY),
        _target("prom", "1357829570", kind="listing", category=PROM_STOREFRONT),
        _target("prom", PROM, kind="listing"),
        _target("maudau", MAU),
    ]})
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                ('policy.catalog_collection_mode','"selected"'),
                ('policy.catalog_included_categories','["hot_drinks"]'),
                ('policy.catalog_excluded_categories','["tea"]')
        """)
    assert await service.jobs(clock.today()) == ()
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            UPDATE settings SET value = '2' WHERE key = 'policy_revision';
            UPDATE settings SET value = '["toilet_paper"]' WHERE key = 'policy.catalog_excluded_categories'
        """)
    job, = await service.jobs(clock.today())
    result = await service.run(job, budget=_budget)
    assert (result["status"], result["accepted"], result["requests"]) == ("observed", 1, 2)
    assert replay.requests == [("GET", PROM_STOREFRONT), ("GET", PROM)]
    offer, = (await service.read())["offers"]
    assert (offer["category"], offer["listing_id"], offer["seller_id"], offer["price_kop"]) == (
        "tea", "1357829570", "3325549", 60000)
    async with api.app[DATABASE].acquire() as conn:
        assert await conn.fetchval("SELECT price FROM prices WHERE product_key = $1", offer["product_key"]) == 600


async def test_restricted_online_storefronts_do_not_fetch_unproved_listing_details(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    # Інші, непідтверджені списки: потрібна перевірка кожного рядка, не припущення за адресою.
    mixed_epic = "aktsii"
    mixed_epic_url = EPICENTR_URL.replace(CATEGORY, mixed_epic)
    mixed_prom_url = PROM_STOREFRONT.replace("94856908", "99887766")
    epic = _response("epicentr_online/category.html").body.replace(EPICENTR_URL.encode(), mixed_epic_url.encode())
    prom = _response("prom/category.html").body.replace(PROM_STOREFRONT.encode(), mixed_prom_url.encode())
    service, replay = _online(api, clock, {
        ("GET", mixed_epic_url): HttpResponse(200, epic, {}),
        ("GET", mixed_prom_url): HttpResponse(200, prom, {}),
    })
    await service.save_selection({"revision": 0, "targets": [
        _target("epicentr_online", mixed_epic, kind="category"),
        _target("prom", mixed_prom_url, kind="category", zone="ukraine"),
        _target("prom", PROM, kind="listing", zone="ukraine"),
        _target("maudau", MAU),
    ]})
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                ('policy.catalog_collection_mode','"selected"'),
                ('policy.catalog_included_categories','["pantry","pets"]'),
                ('policy.catalog_excluded_categories','["pets"]')
            """)
    jobs = await service.jobs(clock.today())
    assert {job.selection.target.key for job in jobs} == {mixed_epic, mixed_prom_url}
    for job in jobs:
        result = await service.run(job, budget=_budget)
        assert (result["status"], result["accepted"], result["requests"]) == ("partial", 0, 1)
        if job.selection.source == "epicentr_online":
            # Одна сторінка містить три пропозиції двох продавців поза обраною групою.
            assert (result["unselected"], result["reason"]) == (3, "collection_scope")
        else:
            assert result["unclassified"] > 0 and result["reason"] == "unclassified_category"
    assert set(replay.requests) == {("GET", mixed_epic_url), ("GET", mixed_prom_url)}
    assert (await service.read())["offers"] == []
    async with api.app[DATABASE].acquire() as conn:
        assert not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM prices)")
        assert not await conn.fetchval("SELECT EXISTS(SELECT 1 FROM online_observations)")


async def test_rozetka_exact_selection_keeps_sellers_and_histories_separate(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    replies = {
        ("GET", ROZETKA_LIST): _response("rozetka/category.html"),
        ("GET", ROZETKA_BANGA): _response("rozetka/banga.html"),
        ("GET", ROZETKA_OTHER): _response("rozetka/other.html"),
    }
    service, replay = _online(api, clock, replies)
    day = clock.today()
    await service.save_selection({"revision": 0, "targets": [
        _target("rozetka", ROZETKA_BANGA, category=ROZETKA_LIST),
        _target("rozetka", ROZETKA_OTHER, category=ROZETKA_LIST),
        _target("rozetka", ROZETKA_OTHER),
    ]})
    listed, direct = await service.jobs(day)
    assert [other.target.key for other in listed.related] == [ROZETKA_OTHER] and not direct.related
    for job in (listed, direct):
        await drive(clock, service.run(job, budget=_budget))
    assert not await service.jobs(day)
    assert replay.requests == list(replies)
    latest = [t["latest"] for t in (await service.selection())["targets"]]
    assert [(r["status"], r["reason"], r["accepted"], r["requests"]) for r in latest] == [
        ("observed", None, 1, 2), ("not_seen", "not_in_selected_slice", 0, 0), ("observed", None, 1, 1),
    ]
    offers = (await service.read(source="rozetka"))["offers"]
    assert {o["title"] for o in offers} == {"Шпроти Banga в олії 160 г"}
    assert {(o["seller_id"], o["listing_id"], o["variant_id"], o["price_kop"]) for o in offers} == {
        ("shop:fantazyagurmana", "611213699", "611213699", 16500),
        ("shop:apettarum", "644332730", "644332730", 14100),
    }
    for offer in offers:
        async with service.history(offer["product_key"], None, quantity=Decimal(1)) as history:
            price = Decimal(offer["price_kop"]) / 100
            assert history.current_price == price
            assert [(point["day"], point["price"]) async for point in history.points] == [(day, price)]


async def test_rozetka_batch_limits_and_full_section_and_zone_boundaries(open_client, postgres_dsn, clock):
    api = await open_client(postgres_dsn)
    await ready(api)
    other_filter = ROZETKA_LIST.replace("producer=banga/", "producer=other/")
    service, replay = _online(api, clock, {
        ("GET", ROZETKA_LIST): _response("rozetka/category.html"),
        ("GET", ROZETKA_BANGA): _response("rozetka/banga.html"),
        ("GET", ROZETKA_HERRING): _response("rozetka/herring.html"),
    })
    day = clock.today()
    missing = f"{ROZETKA}/100000001/p100000001/"
    await service.save_selection({"revision": 0, "targets": [
        *(_target("rozetka", key, category=ROZETKA_LIST)
          for key in (ROZETKA_BANGA, ROZETKA_OTHER, missing, ROZETKA_HERRING)),
        _target("rozetka", ROZETKA_BANGA, category=ROZETKA_LIST, zone="lviv"),
        _target("rozetka", ROZETKA_BANGA, category=other_filter),
    ]})
    first, second, other_zone, other_section = await service.jobs(day)
    assert [target.target.key for target in first.related] == [ROZETKA_OTHER, missing]
    assert (second.selection.target.key, other_zone.selection.zone, other_section.selection.target.category) == (
        ROZETKA_HERRING, "lviv", other_filter)
    assert not second.related and not other_zone.related and not other_section.related
    for job in (first, second):
        await drive(clock, service.run(job, budget=_budget))
    assert replay.requests == [
        ("GET", ROZETKA_LIST), ("GET", ROZETKA_BANGA),
        ("GET", ROZETKA_LIST), ("GET", ROZETKA_HERRING),
    ]
    assert await service.jobs(day) == (other_zone, other_section)
    latest = [t["latest"] for t in (await service.selection())["targets"]]
    assert [(r["status"], r["requests"]) for r in latest[:4]] == [
        ("observed", 2), ("not_seen", 0), ("not_seen", 0), ("observed", 2),
    ]
    assert latest[4:] == [None, None]


@pytest.mark.parametrize("mode", ["all", "selected"])
async def test_rozetka_policy_does_not_request_unproved_or_excluded_sections(open_client, postgres_dsn, clock, mode):
    api = await open_client(postgres_dsn)
    await ready(api)
    service, replay = _online(api, clock, {
        ("GET", ROZETKA_LIST): _response("rozetka/category.html"),
        ("GET", ROZETKA_BANGA): _response("rozetka/banga.html"),
    })
    await service.save_selection({"revision": 0, "targets": [
        _target("rozetka", ROZETKA_BANGA, category=ROZETKA_LIST),
        _target("rozetka", ROZETKA_OTHER),
        _target("rozetka", ROZETKA_OTHER, category=f"{ROZETKA}/food_for_cats/c1461212/"),
        _target("rozetka", ROZETKA_OTHER, category=f"{ROZETKA}/food_for_dogs/c1461202/"),
        _target("rozetka", ROZETKA_OTHER, category=f"{ROZETKA}/fish/c999999999/"),
    ]})
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key,value) VALUES ('policy_revision','1'),
                ('policy.catalog_collection_mode',$1),
                ('policy.catalog_included_categories','["fish","pets"]'),
                ('policy.catalog_excluded_categories','["pets"]')
        """, mode)
    job, = await service.jobs(clock.today())
    result = await drive(clock, service.run(job, budget=_budget))
    assert (result["status"], result["accepted"], result["requests"]) == ("observed", 1, 2)
    report = await service.selection()
    assert [t["scope_reason"] for t in report["targets"]] == [
        None, "missing_category", "outside_scope", "outside_scope", "outside_scope",
    ]
    assert all(t["latest"] is None for t in report["targets"][1:])
    offer, = (await service.read(source="rozetka"))["offers"]
    assert (offer["category"], offer["listing_id"], offer["price_kop"]) == ("canned_fish", "611213699", 16500)
    assert replay.requests == [("GET", ROZETKA_LIST), ("GET", ROZETKA_BANGA)]


@pytest.mark.parametrize("failure", ["list_gone", "detail_gone", "detail_refused", "budget", 403, 429])
async def test_rozetka_grouped_errors_are_local_to_exact_attempts(open_client, postgres_dsn, clock, failure):
    api = await open_client(postgres_dsn)
    await ready(api)
    replies = {
        ("GET", ROZETKA_LIST): _response("rozetka/category.html"),
        ("GET", ROZETKA_BANGA): _response("rozetka/banga.html"),
        ("GET", ROZETKA_HERRING): _response("rozetka/herring.html"),
    }
    service, replay = _online(api, clock, replies)
    day = clock.today()
    await service.save_selection({"revision": 0, "targets": [
        _target("rozetka", key, category=ROZETKA_LIST)
        for key in (ROZETKA_BANGA, ROZETKA_HERRING, ROZETKA_OTHER)
    ]})
    initial, = await service.jobs(day - timedelta(days=1))
    await drive(clock, service.run(initial, budget=_budget))
    assert replay.requests == list(replies)

    if failure == "list_gone":
        replies["GET", ROZETKA_LIST] = HttpResponse(410, b"", {})
    elif isinstance(failure, int):
        replies["GET", ROZETKA_BANGA] = HttpResponse(failure, b"", {})
    elif failure != "budget":
        replies["GET", ROZETKA_HERRING] = HttpResponse(410 if failure == "detail_gone" else 403, b"", {})
    service, replay = _online(api, clock, replies)

    async def budget(host):
        assert host == "rozetka.com.ua"
        if failure == "budget" and ("GET", ROZETKA_BANGA) in replay.requests:
            raise OnlineBudgetDenied("host_budget_exhausted")

    job, = await service.jobs(day)
    await drive(clock, service.run(job, budget=budget))
    latest = [t["latest"] for t in (await service.selection())["targets"]]
    if failure == "list_gone":
        assert [(r["status"], r["reason"], r["requests"]) for r in latest] == [
            ("unavailable", "http_410", 1), ("unavailable", "http_410", 0), ("unavailable", "http_410", 0),
        ]
        assert replay.requests == [("GET", ROZETKA_LIST)]
    elif isinstance(failure, int):
        assert [(r["status"], r["reason"], r["requests"]) for r in latest] == [
            ("unavailable", f"http_{failure}", 2), ("unavailable", f"http_{failure}", 0),
            ("not_seen", "not_in_selected_slice", 0),
        ]
        assert replay.requests == list(replies)[:2]
    else:
        second = {
            "detail_gone": ("closed", "http_410", 1),
            "detail_refused": ("unavailable", "http_403", 1),
            "budget": ("unavailable", "host_budget_exhausted", 0),
        }[failure]
        assert [(r["status"], r["reason"], r["requests"]) for r in latest] == [
            ("observed", None, 2), second, ("not_seen", "not_in_selected_slice", 0),
        ]
        assert replay.requests == list(replies)[:2 if failure == "budget" else 3]
    assert {o["url"]: o["state"] for o in (await service.read(source="rozetka"))["offers"]} == {
        ROZETKA_BANGA: "fresh", ROZETKA_HERRING: "closed" if failure == "detail_gone" else "fresh",
    }


@pytest.fixture
async def selected_photos(open_client, postgres_dsn, clock, tmp_path):
    waiting = asyncio.get_running_loop().create_future()
    routes = {('GET', MAU_PHOTO): png('green'), ('GET', PROM_PHOTO): waiting,
              ('GET', EPICENTR_PHOTO): HttpResponse(403, b'', {})}
    cdn = ReplayTransport(routes)
    api = await open_client(postgres_dsn, data_dir=tmp_path, transport=cdn)
    await ready(api)
    service, _ = _online(api, clock, {
        ('GET', EPICENTR_URL): _response('epicentr_online/category.html'),
        ('GET', MAU_URL): _response('maudau/product.html'),
        ('GET', PROM): _response('prom/retail-and-wholesale.html'),
    })
    await service.save_selection({'revision': 0, 'targets': [
        _target('epicentr_online', CATEGORY, kind='category'), _target('maudau', MAU),
        _target('prom', PROM, kind='listing'),
    ]})
    for job in await service.jobs(clock.today()):
        await service.run(job, budget=_budget)
    accounts = api.app[ACCOUNTS]
    panel = create_panel(
        LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path), accounts,
        api.app[DATABASE], allowed_peer='127.0.0.1', discovery=api.app[DISCOVERY], images=api.app[IMAGES],
        clock=clock, online_service=service, catalog_access=CatalogAccess(ReplayTransport({}), 'synthetic'),
    )
    async with TestClient(TestServer(panel)) as client:
        yield client, service, api.app[DATABASE], cdn, waiting


async def _photo_offers(client):
    response = await client.get(PUBLIC_ONLINE_PATH, headers=PREFIX)
    assert response.status == 200 and response.headers['Cache-Control'] == 'no-store'
    return (await response.json())['offers']


async def test_online_photos_require_a_fresh_selected_variant_before_and_after_download(selected_photos, clock):
    client, service, db, cdn, waiting = selected_photos
    offers = await _photo_offers(client)
    assert not any('image' in row for row in offers)
    grants = {row['source']: PHOTO + row['photo_token'] for row in offers if 'photo_token' in row}
    assert grants.keys() == {'epicentr_online', 'maudau', 'prom'}
    path = grants['maudau']
    await photo(client, path)
    await photo(client, path, method='POST', status=400, json={'url': PROM_PHOTO})
    assert not cdn.requests
    jpeg = await photo(client, path, method='POST', status=200)
    assert jpeg.startswith(b'\xff\xd8') and await photo(client, path, status=200) == jpeg
    assert cdn.requests == [('GET', MAU_PHOTO)]

    # Під час запиту фото змінюється область збору. Навіть теплий кеш не дає доступу поза нею.
    pending = asyncio.create_task(photo(client, grants['prom'], method='POST'))
    async with asyncio.timeout(3):
        while ('GET', PROM_PHOTO) not in cdn.requests:
            await asyncio.sleep(0.01)
    async with db.acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key, value) VALUES ('policy_revision', '1'),
                ('policy.catalog_excluded_categories', '["tea", "toilet_paper"]')
        """)
    waiting.set_result(png('blue'))
    await pending
    await photo(client, path)
    await photo(client, grants['prom'], method='POST')
    assert not await _photo_offers(client)
    async with db.acquire() as conn:
        await conn.execute("""
            UPDATE settings SET value = '2' WHERE key = 'policy_revision';
            UPDATE settings SET value = '[]' WHERE key = 'policy.catalog_excluded_categories'
        """)
        await conn.execute("UPDATE online_observations SET closed_at=$1 WHERE source='prom'", clock.now())
    await photo(client, grants['prom'])
    assert not any(row.get('photo_token') for row in await _photo_offers(client) if row['source'] == 'prom')
    clock.advance(timedelta(minutes=16))
    await photo(client, path)
    mau, = (row for row in await _photo_offers(client) if row['source'] == 'maudau')
    current = PHOTO + mau['photo_token']
    assert await photo(client, current, status=200) == jpeg
    await service.save_selection({'revision': 1, 'targets': []})
    await photo(client, current, method='POST')
    assert cdn.requests == [('GET', MAU_PHOTO), ('GET', PROM_PHOTO)]


async def test_refused_online_photo_neither_retries_nor_hides_current_price(selected_photos, clock):
    client, _, db, cdn, _ = selected_photos
    row, = (item for item in await _photo_offers(client) if item['listing_id'] == '9141339')
    path = PHOTO + row['photo_token']
    await photo(client, path, method='POST')
    await photo(client, path, method='POST')
    await photo(client, path)
    assert cdn.requests == [('GET', EPICENTR_PHOTO)]
    async with db.acquire() as conn:
        await conn.execute("""
            UPDATE online_observations SET facts=jsonb_set(facts,'{image}',to_jsonb($1::text))
            WHERE product_key=$2
        """, MAU_PHOTO, row['product_key'])
    await photo(client, path, method='POST')
    again, = (item for item in await _photo_offers(client) if item['product_key'] == row['product_key'])
    assert 'photo_token' not in again and again['price_kop'] == 63000
    assert cdn.requests == [('GET', EPICENTR_PHOTO)]


async def test_admin_selection_is_confirmed_and_targets_are_bounded(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    service, replay = _online(api, clock, {})
    replies = {ROLE: HttpResponse(403, b"", {})}
    roles = ReplayTransport(replies)
    app = api.app
    accounts = app[ACCOUNTS]
    manager = LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path)
    async with TestClient(TestServer(create_panel(
        manager, accounts, app[DATABASE], allowed_peer="127.0.0.1", discovery=app[DISCOVERY],
        matching=app[MATCHING], clock=clock, online_service=service, catalog_access=CatalogAccess(roles, "token"),
    ))) as panel:
        public = await panel.get(PUBLIC_ONLINE_PATH, headers=PREFIX)
        assert public.status == 200 and not roles.requests
        sources = {item["source"]: item for item in (await public.json())["sources"]}
        rozetka = sources["rozetka"]
        assert (rozetka["title"], rozetka["reason"], rozetka["modes"], rozetka["kinds"]) == (
            "Rozetka", None, ["selection"], ["product"],
        )
        assert sources["olx"]["reason"] == "partner_api_only_own_ads_and_public_collection_permission_unconfirmed"
        assert not any(source["full_supported"] for source in sources.values())
        assert (await panel.get(SELECTION_PATH, headers=PREFIX)).status == 403
        body = {"revision": 0, "targets": [_target("maudau", MAU)]}
        assert (await panel.put(SELECTION_PATH, headers=MEMBER, json=body)).status == 403
        replies[ROLE] = HttpResponse(204, b"", {})
        for target, reason in [
            (_target("prom", "https://prom.ua.evil.example/ua/p123-x.html"), "unsupported_online_target"),
            (_target("rozetka", "123"), "unsupported_online_target"),
            (_target("rozetka", ROZETKA_LIST, kind="category"), "unsupported_online_target"),
            (_target("olx", "123"), sources["olx"]["reason"]),
        ]:
            reply = await panel.put(SELECTION_PATH, headers=ADMIN, json={**body, "targets": [*body["targets"], target]})
            assert reply.status == 400 and (await reply.json())["error"] == reason
        assert await service.jobs(clock.today()) == () and not replay.requests
        over = await panel.put(SELECTION_PATH, headers=ADMIN, json={**body, "targets": body["targets"] * 101})
        assert (await over.json())["error"] == "online_target_limit"
        saved = await panel.put(SELECTION_PATH, headers=ADMIN, json=body)
        assert (await saved.json())["revision"] == 1
        assert (await panel.put(SELECTION_PATH, headers=ADMIN, json=body)).status == 409
        selected = await panel.get(SELECTION_PATH, headers=ADMIN)
        assert (await selected.json())["targets"] == [dict(body["targets"][0], latest=None, scope_reason=None)]
    assert not replay.requests
