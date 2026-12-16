import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.personal_offers import PersonalOffer
from price_radar.app.plan_inputs import prepare_plan_inputs
from price_radar.app.planning import PlanCriteria
from price_radar.app.providers.base import Offer
from price_radar.app.recipe_inputs import RecipeCandidate, RecipeNeed
from price_radar.app.recipe_search import RecipeSearchSettings
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, LOGIN_MANAGER, MATCHING

import test_atb as atb
import test_avrora as avrora
from test_price_collection import wait_for_scan
from test_providers import replay_json
from test_recipe_search import seen
from test_store_discovery import CENTER, body, drive, open_ready


def card(sku, title, price):
    return f'''<article class="catalog-item"><div data-productid="{sku}" data-shopid="200381"></div>
    <div class="catalog-item__title"><a href="/product/{sku}">{title}</a></div>
    <data class="product-price__top" value="{price}"></data></article>'''


def listing(*cards):
    content = ''.join(cards) or '<div class="info-page__text-title">В обраній категорії немає товарів</div>'
    return HttpResponse(200, ('<form class="header-search" data-search="1262"></form>'
                              '<input id="self-delivery" checked>' + content).encode(), {})


async def test_recipe_sku_and_one_off_collection(open_client, postgres_dsn, clock, tmp_path):
    _, _, routes, stock_url = atb.replay(clock)
    egg = card("97606", "Яйце 1 шт", 7)
    pack = card("135089", "Яйце 10 шт", 50)
    excluded = card("55555", "Яйце 6 шт", 36)
    routes[("GET", atb.search_url("яйце"))] = listing(egg, pack, excluded, pack)
    routes[("GET", atb.search_url("97606"))] = listing(egg)
    routes[("GET", atb.search_url("135089"))] = listing(pack)
    routes[("GET", stock_url.replace("97606", "135089"))] = replay_json(200, [{"id": 1262}])
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",), panel_port=0, data_dir=tmp_path)
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                                   "store_overrides": {"atb": "1262"}}))
    await wait_for_scan(client)
    app = client.app
    database, discovery, matching = app[DATABASE], app[DISCOVERY], app[MATCHING]
    enabled = True
    async with TestClient(TestServer(create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], database,
                                                  allowed_peer="127.0.0.1", matching=matching,
                                                  recipe_settings=lambda: RecipeSearchSettings(enabled=enabled)))) as panel:
        path = "/recipes/compare"
        request = {"product_key": "atb:97606", "query": "яйце"}
        response = await drive(clock, panel.post(path, json=request))
        assert response.status == 200, await response.text()
        assert response.headers["Cache-Control"] == "no-store"
        comparison = await response.json()
        assert not comparison["errors"]
        offer, = comparison["offers"]
        assert (offer["product_key"], offer["sale_kind"], offer["pack_count"]) == ("atb:97606", "piece", 1)
        assert (await client.post(path, json=request)).status == 404
        assert (await panel.post(path, json=request, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
        assert (await panel.post(path, data="query=яйце")).status == 415
        assert (await drive(clock, panel.post(path, json={**request, "query": "молоко"}))).status == 404
        enabled = False
        assert (await panel.post(path, json=request)).status == 403

    need = RecipeNeed("eggs", "яйце", known_keys=("atb:135089",), excluded=frozenset({"atb:55555"}))
    collect = dict(database=database, discovery=discovery, matching=matching, clock=clock, recipes=(need,))
    snapshot = await drive(clock, prepare_plan_inputs((), PlanCriteria(), **collect))
    row, = snapshot.rows
    assert row.status == "complete" and not row.reasons
    assert {candidate.offer.product_key: candidate.offer.pack_count for candidate in row.candidates} == {
        "atb:97606": 1, "atb:135089": 10,
    }
    assert len(row.candidates) == 2
    assert replay.requests.count(("GET", atb.search_url("135089"))) == 0
    assert await body(client, "GET", "/api/watchlist") == []
    for key in ("atb:97606", "atb:135089"):
        assert not (await body(client, "GET", "/api/history", params={"product_key": key}))["points"]
    requests = len(replay.requests)
    empty = await prepare_plan_inputs((), PlanCriteria(chains=frozenset({"eva"})), **collect)
    assert empty.rows == empty.stores == ()
    assert len(replay.requests) == requests

    async def fresh():
        return await drive(clock, prepare_plan_inputs((), PlanCriteria(), **collect))

    assert await snapshot.is_current(database, clock, revision=None)
    account = app[ACCOUNTS]
    expiry = clock.now() + timedelta(minutes=1)
    await account.connect("atb", {"session": "fixture"}, "АТБ", expiry)
    assert not await snapshot.is_current(database, clock, revision=None)
    connected_at = clock.now().isoformat()
    # Персональні умови належать відомому товару, але сам збір не додає каталог чи історію.
    await database.remember_products((row.candidates[0].offer,))
    key = row.candidates[0].offer.product_key
    await database.record_personal_offer("atb", key, PersonalOffer("personal", Decimal(5), True),
                                         clock.now(), connected_at)
    await database.record_personal_offer("atb", key, PersonalOffer("coupon", Decimal(1), False, "Після активації"),
                                         clock.now(), connected_at)
    connected = await fresh()
    matched = next(c for c in connected.rows[0].candidates if c.offer.product_key == key)
    assert (matched.price, matched.personal.kind, connected.valid_until) == (5, "personal", expiry)
    assert await connected.is_current(database, clock, revision=None)
    await account.logout("atb")
    assert not await connected.is_current(database, clock, revision=None)
    public = await fresh()
    assert next(c for c in public.rows[0].candidates if c.offer.product_key == key).price == matched.offer.price
    assert await public.is_current(database, clock, revision=None)
    policy = (await body(client, "GET", "/api/settings"))["policy"]
    await body(client, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": policy["revision"], "values": {"min_real_discount": 32},
    }})
    assert not await public.is_current(database, clock, revision=None)


async def test_recipe_store_scope_current_prices_and_collection_status(open_client, postgres_dsn, clock):
    _, _, routes, _ = atb.replay(clock)
    routes.update({("GET", atb.search_url(query)): listing() for query in ("яйце", "97606", "квасоля")})
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                                   "store_overrides": {"atb": "1262"}}))
    await wait_for_scan(client)
    app = client.app
    db = app[DATABASE]
    offer = Offer("atb", "1292", "store", "97606", "Яйце 1 шт", Decimal(4), atb.ROOT + "/product/97606",
                  "in_stock", clock.now(), stock_qty=40)
    await db.record_observation(offer, clock.now())
    # Залишити лише історичний ряд для вибраного магазину.
    await db.record_observation(replace(offer, store_id="1262", price=Decimal(1)), clock.now(), from_mcp=True)
    async with db.acquire() as connection:
        await connection.execute("DELETE FROM offers WHERE store_id = '1262' AND product_key = 'atb:97606'")
    needs = (RecipeNeed("eggs", "яйце", ("atb:97606",)), RecipeNeed("beans", "квасоля"),
             RecipeNeed("broken", "полуниця"))

    def collect(budget=20):
        return prepare_plan_inputs(
            (), PlanCriteria(), database=db, discovery=app[DISCOVERY], matching=app[MATCHING], clock=clock,
            recipes=needs, budget=budget,
        )

    routes[("GET", atb.search_url("полуниця"))] = HttpResponse(503, b"", {})
    snapshot = await drive(clock, collect())
    missing_price, missing_product, failed = snapshot.rows
    assert not missing_price.candidates and missing_price.reasons == {"no_price"}
    assert not missing_product.candidates and missing_product.reasons == {"no_product"}
    assert failed.status == snapshot.status == "error"
    assert not failed.reasons and not snapshot.stores

    # Дати минути інтервалу попереднього запиту, а тоді дочекатися пошуку
    # в уже вибраному магазині, не витрачаючи бюджет під час читання БД.
    search = ("GET", atb.search_url("яйце"))
    routes[search] = asyncio.get_running_loop().create_future()
    clock.advance(timedelta(seconds=2))
    expected_requests = len(replay.requests) + 1
    async with asyncio.timeout(5), asyncio.TaskGroup() as tasks:
        collecting = tasks.create_task(collect(budget=0.5))
        await seen(replay, expected_requests)
        assert replay.requests[-1] == search
        clock.advance(timedelta(seconds=0.5))
    partial = collecting.result()
    assert partial.status == "incomplete"
    first_row = partial.rows[0]
    assert first_row.need_key == "eggs" and first_row.status == "incomplete" and not first_row.reasons


async def test_recipe_chain_price_and_revisions(open_client, postgres_dsn, clock):
    routes = avrora.catalog()
    routes[avrora.SEARCH] = avrora.response(
        '<div class="not-found-search"><p>По вашому запиту нічого не знайдено.</p></div>')
    routes[avrora.DETAIL] = avrora.response(avrora.fixture("product.html"))
    routes[avrora.STOCK] = avrora.response(avrora.fixture("stock.html"))
    unknown_key = "avrora:99999"
    routes[avrora.route("products.view", product_id="99999")] = HttpResponse(404, b"", {})
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["avrora"],
                                                                   "store_overrides": {"avrora": avrora.LOCAL}}))
    await wait_for_scan(client)
    app = client.app
    database = app[DATABASE]
    offer = Offer("avrora", avrora.OTHER, "chain", avrora.PRODUCT, "Каша гречана", Decimal(64),
                  avrora.CANONICAL[1], "in_stock", clock.now(), stock_qty=40)
    await database.record_observation(offer, clock.now())
    await database.record_observation(replace(offer, product_id="99999"), clock.now())
    needs = (RecipeNeed("grain", "гречана", (avrora.KEY, unknown_key)),)
    snapshot = await drive(clock, prepare_plan_inputs(
        (), PlanCriteria(), database=database, discovery=app[DISCOVERY], matching=app[MATCHING], clock=clock,
        recipes=needs, recipe_revision=("pantry", 1),
    ))
    row, = snapshot.rows
    candidate, unknown = row.candidates
    assert row.status == snapshot.status == "complete"
    assert candidate.price == 64 and candidate.offer.price_scope == "chain"
    assert candidate.offer.store_id == avrora.LOCAL
    assert candidate.offer.stock == "running_out" and candidate.offer.stock_qty is None
    assert avrora.STOCK in replay.requests
    assert row.reasons == {"unknown_stock"}
    assert unknown.price == 64 and unknown.offer.stock == "unknown" and unknown.offer.stock_qty is None
    assert not unknown.purchasable
    assert await snapshot.is_current(database, clock, revision=("pantry", 1))
    assert not await snapshot.is_current(database, clock, revision=("pantry", 2))
    await database.record_availability(avrora.OTHER, {avrora.KEY: ("out_of_stock", None)}, clock.now())
    assert not await snapshot.is_current(database, clock, revision=("pantry", 1))


def test_recipe_expiry_and_automatic_price(clock):
    now = clock.now()
    offer = Offer("atb", "1262", "store", "97606", "Яйце 1 шт", Decimal(60), atb.ROOT + "/product/97606",
                  "in_stock", now)
    assert RecipeCandidate.from_offer(offer, now).valid_until == now + timedelta(hours=24)
    assert RecipeCandidate.from_offer(offer, now + timedelta(hours=24)).price is None
    promo_until = now + timedelta(hours=6)
    personal_until = now + timedelta(hours=3)
    personal = PersonalOffer("personal", Decimal(40), True, valid_until=personal_until)
    coupon = PersonalOffer("coupon", Decimal(20), True, valid_until=promo_until)
    promo = replace(offer, old_price=Decimal(90), promotion_ends_at=promo_until, personal=(personal, coupon))
    price = RecipeCandidate.from_offer(promo, now)
    assert (price.price, price.personal, price.valid_until) == (40, personal, personal_until)
    assert RecipeCandidate.from_offer(promo, personal_until).price == 60
    assert RecipeCandidate.from_offer(promo, promo_until).price is None
