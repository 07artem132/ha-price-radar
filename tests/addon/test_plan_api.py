import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.server import ACCOUNTS, DATABASE

import test_atb as atb
import test_avrora as avrora
import test_eva as eva
from test_price_collection import wait_for_scan
from test_providers import replay_json
from test_silpo import LOCAL, OTHER, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_silpo_account import run
from test_six_chains import ATB_DETAIL, ATB_KEY, rescan, watch
from test_store_discovery import CENTER, body, drive, health, open_ready


async def test_plan_checks_atb_stock_and_survives_restart(open_client, postgres_dsn, clock):
    _, _, routes, stock_url = atb.replay(clock)
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                                   "store_overrides": {"atb": "1262"}}))
    last = await wait_for_scan(client)
    await watch(client, clock, ATB_KEY, "молоко")
    await rescan(client, clock, last)
    detail_count = replay.requests.count(ATB_DETAIL)
    stock = ("GET", stock_url)
    assert stock not in replay.requests

    plan = await drive(clock, body(client, "POST", "/api/plan", json={"items": [{"product_key": ATB_KEY, "amount": 2}]}))
    store, = plan["stores"]
    item, = store["items"]
    assert (item["product_key"], item["stock"], item["packs"], item["sum"]) == (ATB_KEY, "in_stock", 2, 139)
    assert store["store"]["site"] == atb.ROOT
    assert store["store"]["account"] == "unsupported"
    assert "Самовивіз" in store["store"]["pickup_hint"]
    assert plan["total"] == 139 and not plan["stale"]
    assert replay.requests.count(stock) == 1
    assert replay.requests.count(ATB_DETAIL) == detail_count
    path = f"/api/plan/{plan['plan_id']}"
    await client.close()

    clock.advance(timedelta(days=6))
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes), scan_times=("01:00",))
    assert await body(client, "GET", path) == plan
    clock.advance(timedelta(days=2))
    error = {"error": "План не знайдено або він застарів"}
    for unknown in (path, f"/api/plan/{uuid4()}", "/api/plan/невідомий"):
        assert await body(client, "GET", unknown, status=404) == error


async def set_quantity_explanations(client, enabled):
    path = "/api/settings"
    revision = (await body(client, "GET", path))["policy"]["revision"]
    await body(client, "POST", path, json={"policy": {
        "schema_version": 1, "revision": revision, "values": {"conditional_explanations_enabled": enabled},
    }})


async def test_plan_explanation_uses_public_store_cache_and_expires_without_replanning(open_client, postgres_dsn, clock):
    product = {**fixture("product"), "stock": 10, "specialPrices": [{"type": "from", "count": 3, "price": 10}]}
    sku = str(product["externalProductId"])
    key = f"silpo:{sku}"
    replay = ReplayTransport({
        **catalog(), control(LOCAL): catalog_ready(LOCAL), control(OTHER): catalog_ready(OTHER),
        detail_route(LOCAL, sku): replay_json(200, product),
        search_route(LOCAL, "гречка", 20): replay_json(200, {"items": [product]}),
    })
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={
        **CENTER, "chains": ["silpo"], "store_overrides": {"silpo": LOCAL},
    }))
    last = await wait_for_scan(client)
    await watch(client, clock, key, "гречка")
    await rescan(client, clock, last)
    args = {"items": [{"product_key": key, "amount": 4}]}
    off = await drive(clock, body(client, "POST", "/api/plan", json=args))
    assert off["total"] == 656 and "quantity_explanations" not in off["stores"][0]
    path = f"/api/plan/{off['plan_id']}"

    await set_quantity_explanations(client, True)
    calls = list(replay.requests)
    saved = await body(client, "GET", path)
    row, = saved["stores"][0].pop("quantity_explanations")
    assert (row["selected"], row["threshold"], row["reached"], row["extra_price_unknown"]) == (4, 3, True, True)
    assert saved == off and replay.requests == calls
    on = await drive(clock, body(client, "POST", "/api/plan", json=args))
    assert on["stores"][0].pop("quantity_explanations") == [row]
    assert on.pop("plan_id") != off["plan_id"]
    assert on == {key: value for key, value in off.items() if key != "plan_id"}

    clock.advance(timedelta(hours=25))
    saved = await body(client, "GET", path)
    expired, = saved["stores"][0].pop("quantity_explanations")
    assert expired == {**{key: row[key] for key in ("product_key", "title", "text")}, "kind": "reference"}
    assert saved == off


async def test_policy_plan_distance_and_explicit_no_limit(open_client, postgres_dsn, clock):
    _, _, routes, _ = atb.replay(clock)
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes), scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={
        **CENTER, "latitude": 50.46, "chains": ["atb"], "store_overrides": {"atb": "1262"},
    }))
    last = await wait_for_scan(client)
    await watch(client, clock, ATB_KEY, "молоко")
    await rescan(client, clock, last)
    api = "/api/settings"
    policy = (await body(client, "GET", api))["policy"]
    params = {"items": [{"product_key": ATB_KEY, "amount": 2}]}
    old = await drive(clock, body(client, "POST", "/api/plan", json=params))
    assert old["total"] == 139

    updated = (await body(client, "POST", api, json={"policy": {
        "schema_version": 1, "revision": policy["revision"], "values": {
            "plan_max_distance_km": 0, "plan_max_stores": 1, "plan_mode": "deals_first",
        },
    }}))["policy"]
    assert updated["global"]["plan_max_distance_km"] == {"value": 0, "source": "ha_global"}
    current = await body(client, "POST", "/api/plan", json=params)
    assert not current["stores"] and current["unavailable"]
    override = await drive(clock, body(client, "POST", "/api/plan", json={
        **params, "criteria": {"max_distance_km": None, "mode": "cheapest", "max_stores": 9},
    }))
    assert override["total"] == 139
    assert await body(client, "GET", f"/api/plan/{old['plan_id']}") == old


async def test_card_price_changes_store_selection_without_changing_public_evaluation(open_client, postgres_dsn,
                                                                                        clock, tmp_path):
    _, _, routes, stock_url = atb.replay(clock)
    card = routes[ATB_DETAIL].body.replace(b"69.50", b"49.90").replace(b"65.96", b"45.90")
    routes[ATB_DETAIL] = routes[("GET", atb.search_url("молоко"))] = HttpResponse(200, card, {})
    routes[("GET", stock_url.replace("97606", "135089"))] = replay_json(200, [])
    milk = {**fixture("product"), "title": "Молоко згущене 300 г", "displayRatio": "300г",
            "price": 47.90, "stock": 10}
    routes.update({
        **catalog(), control(LOCAL): catalog_ready(LOCAL), control(OTHER): catalog_ready(OTHER),
        search_route(LOCAL, "молоко", 20): replay_json(200, {"items": [milk]}),
        search_route(LOCAL, "молоко ічня", 20): replay_json(200, {"items": []}),
    })
    client = await open_client(postgres_dsn, transport=ReplayTransport(routes), scan_times=("01:00",), data_dir=tmp_path)
    async with asyncio.timeout(10):
        await client.app[DATABASE].wait_ready()
    await drive(clock, body(client, "POST", "/api/settings", json={
        **CENTER, "chains": ["atb", "silpo"], "store_overrides": {"atb": "1262", "silpo": LOCAL},
    }))

    async def scanned(previous=None):
        while (seen := (await health(client)).get("last_scan")) is None or seen == previous:
            await asyncio.sleep(0.01)
        return seen

    last = await run(clock, scanned())
    await watch(client, clock, ATB_KEY, "молоко")
    clock.advance(timedelta(seconds=1))
    assert await body(client, "POST", "/api/scan") == {"started": True}
    await run(clock, scanned(last))
    params = {"items": [{"query": "молоко", "amount": 2}], "criteria": {"mode": "cheapest"}}

    async def pickup():
        return await drive(clock, body(client, "POST", "/api/plan", json=params))

    public = await pickup()
    store, = public["stores"]
    assert store["store"]["chain"] == "silpo" and public["total"] == 95.80
    (before,) = await body(client, "GET", "/api/watchlist")

    await client.app[ACCOUNTS].connect("atb", {"session": "synthetic"}, "АТБ", None)
    (after,) = await body(client, "GET", "/api/watchlist")
    assert after["best"]["evaluation"] == before["best"]["evaluation"]
    assert after["best"]["price"] == 49.90
    card_offer, = after["best"]["personal"]
    assert (card_offer["kind"], card_offer["price"], card_offer["auto_applied"]) == ("card", 45.90, True)
    result = await pickup()
    store, = result["stores"]
    row, = store["items"]
    assert store["store"]["chain"] == "atb"
    assert (row["price"], row["public_price"], row["personal"], row["sum"], result["total"]) == (
        45.90, 49.90, True, 91.80, 91.80,
    )


@pytest.mark.parametrize("times_out", [False, True], ids=["оновлення", "дедлайн"])
async def test_plan_refreshes_stale_price_without_writing_history(open_client, postgres_dsn, clock, times_out):
    routes = {**avrora.catalog(), avrora.DETAIL: avrora.response(avrora.fixture("product.html")),
              avrora.STOCK: avrora.response(avrora.fixture("stock.html"))}
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["avrora"]}))
    last = await wait_for_scan(client)
    await watch(client, clock, avrora.KEY, "гречана")
    scanned_at = await rescan(client, clock, last)
    # За 30 годин запланований скан не має встигнути підмінити стан перевірки.
    await client.close()
    clock.advance(timedelta(hours=30))
    client = await open_ready(open_client, postgres_dsn, replay)
    detail_count = replay.requests.count(avrora.DETAIL)
    stock_count = replay.requests.count(avrora.STOCK)
    stalled = asyncio.get_running_loop().create_future()
    routes[avrora.DETAIL] = stalled if times_out else avrora.response(avrora.fixture("product.html").replace(
        ">64</span>", ">50</span>"))
    request = body(client, "POST", "/api/plan", json={"items": [{"product_key": avrora.KEY, "amount": 1}]})
    if times_out:
        async def advance_to_deadline():
            async with asyncio.timeout(3):
                while replay.requests.count(avrora.DETAIL) == detail_count:
                    await asyncio.sleep(0.01)
            # Відлік від початку планування, не до запису готового плану в БД.
            clock.advance(timedelta(seconds=19))
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(stalled), timeout=0.01)
            clock.advance(timedelta(seconds=1))

        async with asyncio.TaskGroup() as tasks:
            result = tasks.create_task(asyncio.wait_for(request, timeout=4))
            tasks.create_task(advance_to_deadline())
        plan = result.result()
    else:
        plan = await drive(clock, request)
    store, = plan["stores"]
    item, = store["items"]
    if times_out:
        assert replay.requests.count(avrora.DETAIL) == detail_count + 1
        assert stalled.cancelled()
        assert item["price"] == 64
        stale, = plan["stale"]
        last_seen = datetime.fromisoformat(stale["last_seen"])
        assert last_seen <= datetime.fromisoformat(scanned_at)
        assert stale["product_key"] == avrora.KEY
    else:
        assert replay.requests.count(avrora.DETAIL) > detail_count
        assert replay.requests.count(avrora.STOCK) == stock_count + 1
        assert (item["price"], item["stock"], plan["stale"]) == (50, "running_out", [])
    history = await body(client, "GET", "/api/history", params={"product_key": avrora.KEY})
    assert [entry["price"] for entry in history["points"]] == [64]


async def test_one_off_plan_does_not_start_tracking(open_client, postgres_dsn, clock):
    _, _, routes, stock_url = atb.replay(clock)
    routes[("GET", stock_url.replace("97606", "135089"))] = HttpResponse(200, b"[]", {})
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(routes), scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                                   "store_overrides": {"atb": "1262"}}))
    await wait_for_scan(client)
    result = await drive(clock, body(client, "POST", "/api/plan", json={"items": [{"query": "молоко", "amount": 1}]}))
    store, = result["stores"]
    item, = store["items"]
    assert item["price"] == 69.5  # Дешевша пропозиція без підтвердженої наявності відсутня в магазині.
    assert item["savings"] is None and any("додати у стеження" in note for note in item["notes"])
    assert await body(client, "GET", "/api/watchlist") == []
    history = await body(client, "GET", "/api/history", params={"product_key": ATB_KEY})
    assert not history["points"]


async def test_eva_plan_calculates_shipping_on_store_subtotal(open_client, postgres_dsn, clock):
    shipping = ("GET", eva.SHIPPING)
    replay = ReplayTransport({**eva.locations(), shipping: replay_json(200, eva.fixture("shipping")),
                              ("GET", eva.PRODUCT): replay_json(200, eva.fixture("product"))})
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["eva"]}))
    await wait_for_scan(client)

    for quantity, expected_fee, expected_total in ((1, 69, 316), (3, 0, 741)):
        plan = await drive(clock, body(client, "POST", "/api/plan", json={
            "items": [{"product_key": "eva:1354171", "amount": quantity}], "criteria": {"chains": ["eva"]},
        }))
        store, = plan["stores"]
        assert (store["fee"], store["sum"], plan["total"]) == (expected_fee, expected_total, expected_total)
        assert store["store"]["pickup_mode"] == "online_pickup"
        assert "Точки видачі EVA.UA" in store["store"]["pickup_hint"]
    assert replay.requests.count(shipping) == 1  # Умови публічної видачі кешуються до кінця доби.


async def test_plan_does_not_resuggest_excluded_need_candidate(open_client, postgres_dsn, clock):
    _, _, routes, _ = atb.replay(clock)
    routes[("GET", atb.search_url("135089"))] = routes[ATB_DETAIL]
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                                   "store_overrides": {"atb": "1262"}}))
    last = await wait_for_scan(client)
    need = await body(client, "POST", "/api/watchlist", json={"kind": "need", "query": "молоко"})
    await rescan(client, clock, last)
    tracked, = await body(client, "GET", "/api/watchlist")
    assert ATB_KEY in {item["product_key"] for item in tracked["candidates"]}
    for item in tracked["candidates"]:
        async with client.post(f"/api/watchlist/{need['id']}/reject", json={"product_key": item["product_key"]}) as response:
            assert response.status == 204, await response.text()
    search_count = replay.requests.count(("GET", atb.search_url("молоко")))

    plan = await body(client, "POST", "/api/plan", json={"items": [{"query": "молоко", "amount": 1}]})
    assert plan["stores"] == []
    unavailable, = plan["unavailable"]
    assert unavailable["query"] == "молоко" and unavailable["reason"]
    assert replay.requests.count(("GET", atb.search_url("молоко"))) == search_count


@pytest.mark.parametrize("payload", [
    {"items": [{"query": "молоко", "amount": 0}]},
    {"items": [{"query": "молоко", "amount": True}]},
    {"items": [{"query": "молоко", "amount": 1, "unit": "г"}]},
    {"items": [{"query": "молоко", "product_key": ATB_KEY, "amount": 1}]},
    {"items": [{"query": "молоко", "amount": 1}], "criteria": {"max_stores": 0}},
    {"items": [{"query": "молоко", "amount": 1}], "criteria": {"chains": ["невідома"]}},
])
async def test_invalid_plan_request(open_client, postgres_dsn, payload):
    client = await open_ready(open_client, postgres_dsn, ReplayTransport({}))
    result = await body(client, "POST", "/api/plan", status=400, json=payload)
    assert "error" in result
