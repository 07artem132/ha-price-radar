import asyncio
from datetime import date, datetime, time, timedelta
from urllib.parse import quote

from price_radar.app.clock import KYIV
from price_radar.app.http import HttpResponse
from price_radar.app.server import DATABASE
from test_price_collection import Catalogue, METRO, read_png, request, scan, wait_for_scan
from test_storage import expect_database
from test_store_discovery import drive


async def policy(client):
    return (await request(client, "GET", "/api/settings"))["policy"]


async def patch(client, values, *, revision=None, confirmation=None, status=200):
    section = {"schema_version": 1, "revision": (await policy(client))["revision"] if revision is None else revision,
               "values": values}
    if confirmation is not None:
        section["confirm_retention"] = confirmation
    return await request(client, "POST", "/api/settings", status=status, json={"policy": section})


async def test_history_reduction_waits_for_next_scan_and_deletes_points(open_client, postgres_dsn, clock):
    catalog = Catalogue()

    async def start():
        client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
        await expect_database(client, "ok")
        return client

    client = await start()
    await catalog.settings(client)
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)
    last = await scan(client, clock, last)
    params = {"product_key": watch["product_key"], "store_id": METRO}

    async def history(days=None):
        return (await request(client, "GET", "/api/history", params={**params, **({"days": days} if days else {})}))[
            "points"
        ]

    first, = await history()
    longer = {"history_retention_days": 400}
    await patch(client, longer, confirmation=longer)
    last = await scan(client, clock, last)
    old, = await history()
    assert old["day"] == first["day"] and old["price"] == first["price"]
    assert old["seen_at"] > first["seen_at"]
    clock.advance(timedelta(days=190))
    last = await wait_for_scan(client, last, clock=clock)
    assert old in await history()
    assert await history(365) == await history()
    before = await policy(client)
    shorter = {"history_retention_days": 180}
    await patch(client, {**shorter, "plan_retention_days": 10}, status=400)
    await patch(client, shorter, confirmation={"history_retention_days": 181}, status=400)
    await patch(client, {"history_retention_days": True}, status=400)
    assert await policy(client) == before
    await patch(client, shorter, confirmation=shorter)
    assert old in await history()
    await patch(client, longer)
    assert (await policy(client))["pending_retention"] is None
    last = await scan(client, clock, last)
    assert old in await history()

    route = catalog.detail_route(METRO)
    response = catalog.responses[route]
    gate = asyncio.get_running_loop().create_future()
    catalog.responses[route] = gate
    catalog.transport.requests.clear()
    clock.advance(timedelta(seconds=1))
    try:
        assert await request(client, "POST", "/api/scan") == {"started": True}
        async with asyncio.timeout(3):
            while route not in catalog.transport.requests:
                await asyncio.sleep(0.001)
        before = await policy(client)
        await patch(client, shorter, revision=before["revision"] - 1, confirmation=shorter, status=409)
        saved = (await patch(client, shorter, confirmation=shorter))["policy"]
        assert saved["global"]["history_retention_days"]["value"] == 400
        assert saved["pending_retention"]["shortenings"] == shorter
    finally:
        gate.set_result(response)
        catalog.responses[route] = response
    last = await wait_for_scan(client, last)
    assert old in await history()
    await client.close()
    client = await start()
    assert await policy(client) == saved
    assert old in await history()  # Стартове очищення не активує очікування.
    midnight = datetime.combine(clock.today() + timedelta(days=1), time.min, KYIV)
    clock.advance(midnight - clock.now())
    assert await policy(client) == saved
    assert old in await history()
    last = await scan(client, clock, last)
    activated = await policy(client)
    assert activated["revision"] > saved["revision"]
    assert activated["pending_retention"] is None
    assert activated["global"]["history_retention_days"] == {"value": 180, "source": "ha_global"}
    remaining = await history(365)
    assert remaining and old not in remaining
    await client.app[DATABASE].prune_history_batch(clock.now())
    reset = (await patch(client, {"history_retention_days": None}))["policy"]
    assert reset["global"]["history_retention_days"] == {"value": "unlimited", "source": "default"}
    assert await history() == remaining  # Збільшення не повертає фізично видалений рядок.


async def test_default_is_unlimited_after_scan_and_restart(open_client, postgres_dsn, clock):
    catalog = Catalogue()

    async def start():
        client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
        await expect_database(client, "ok")
        return client

    client = await start()
    await catalog.settings(client)
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)
    last = await scan(client, clock, last)
    params = {"product_key": watch["product_key"], "store_id": METRO}
    old, = (await request(client, "GET", "/api/history", params=params))["points"]

    clock.advance(timedelta(days=401))
    last = await wait_for_scan(client, last, clock=clock)
    await client.close()
    client = await start()
    current = await policy(client)
    assert "history_retention_days" not in current["values"]
    assert current["global"]["history_retention_days"] == {"value": "unlimited", "source": "default"}
    assert old in (await request(client, "GET", "/api/history", params=params))["points"]

    limit = {"history_retention_days": date.max.toordinal()}
    await patch(client, limit, confirmation=limit)
    await scan(client, clock, last)
    assert (await policy(client))["global"]["history_retention_days"] == {
        "value": date.max.toordinal(), "source": "ha_global",
    }
    assert old in (await request(client, "GET", "/api/history", params={**params, "days": date.max.toordinal()}))["points"]


async def test_empty_scan_activates_explicit_retention(open_client, postgres_dsn):
    client = await open_client(postgres_dsn, transport=Catalogue().transport, scan_times=("01:00",))
    await expect_database(client, "ok")
    limit = {"history_retention_days": 180}
    await patch(client, limit, status=400)
    saved = (await patch(client, limit, confirmation=limit))["policy"]
    assert saved["global"]["history_retention_days"] == {"value": "unlimited", "source": "default"}
    assert await request(client, "POST", "/api/scan") == {"started": True}
    async with asyncio.timeout(3):
        while (await request(client, "GET", "/api/scan"))["running"]:
            await asyncio.sleep(0.001)
    active = await policy(client)
    assert active["pending_retention"] is None
    assert active["revision"] == saved["revision"] + 1
    assert active["global"]["history_retention_days"] == {"value": 180, "source": "ha_global"}
    unlimited = (await patch(client, {"history_retention_days": "unlimited"}))["policy"]
    assert unlimited["global"]["history_retention_days"] == {"value": "unlimited", "source": "ha_global"}
    queued = (await patch(client, limit, confirmation=limit))["policy"]
    assert queued["pending_retention"]["shortenings"] == limit
    reset = (await patch(client, {"history_retention_days": None}))["policy"]
    assert reset["pending_retention"] is None
    assert reset["global"]["history_retention_days"] == {"value": "unlimited", "source": "default"}


async def test_deal_and_plan_reductions_expire_saved_data(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()

    async def start():
        client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
        await expect_database(client, "ok")
        return client

    client = await start()
    await catalog.settings(client)
    last = await wait_for_scan(client)
    watch = await catalog.watch(client, clock)
    key = watch["product_key"]
    last = await scan(client, clock, last)
    for _ in range(13):
        clock.advance(timedelta(days=1))
        await request(client, "POST", "/api/scan")
        last = await wait_for_scan(client, last, clock=clock)
    catalog.offer(METRO, price=7990)
    clock.advance(timedelta(days=1))
    await request(client, "POST", "/api/scan")
    last = await wait_for_scan(client, last, clock=clock)
    deal, = (await request(client, "GET", "/api/deals"))["deals"]
    catalog.responses["GET", deal["offer"]["image"]] = HttpResponse(404, b"", {})
    card_path = f"/api/deals/{quote(deal['id'], safe='')}/card.png"
    plan = await drive(clock, request(client, "POST", "/api/plan", json={"items": [{"product_key": key, "amount": 1}]}))
    plan_path = f"/api/plan/{plan['plan_id']}"
    # Стара пропозиція не має повторно спостерігатися після видалення.
    catalog.offer(METRO, status=404)
    await client.close()
    clock.advance(timedelta(days=2))
    client = await start()
    limits = {"deal_retention_days": 1, "plan_retention_days": 1}
    await patch(client, limits, confirmation=limits)
    assert (await request(client, "GET", "/api/deals"))["deals"] == [deal]
    retired_card = await read_png(client, card_path, (800, 420))
    assert await request(client, "GET", plan_path) == plan
    assert await request(client, "POST", "/api/scan") == {"started": True}
    last = await wait_for_scan(client, last, clock=clock)
    for increase in ({}, {"deal_retention_days": 30, "plan_retention_days": 7}):
        if increase:
            await patch(client, increase)
        assert (await request(client, "GET", "/api/deals"))["deals"] == []
        await request(client, "GET", card_path, status=404)
        await request(client, "GET", plan_path, status=404)

    # A new scan can publish the same ID while the retired card file is still young.
    catalog.offer(METRO, price=7990, title="Оновлена назва")
    await scan(client, clock, last)
    successor, = (await request(client, "GET", "/api/deals"))["deals"]
    assert successor["id"] == deal["id"]
    assert await read_png(client, card_path, (800, 420)) != retired_card
