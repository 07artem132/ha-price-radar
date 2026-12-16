import asyncio
from datetime import datetime, timedelta
from uuid import uuid4

import pytest

from price_radar.app.http import HttpResponse, ReplayTransport

import test_atb as atb
import test_avrora as avrora
import test_eva as eva
from test_price_collection import wait_for_scan
from test_providers import replay_json
from test_six_chains import ATB_DETAIL, ATB_KEY, rescan, watch
from test_store_discovery import CENTER, body, drive, open_ready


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
