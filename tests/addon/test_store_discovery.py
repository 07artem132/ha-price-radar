import json
from datetime import timedelta

import pytest

from price_radar.app.http import HttpResponse, ReplayTransport

from test_providers import FIXTURES, ROOT, replay_json
from test_storage import expect_database, health

CENTER = {"latitude": 50.4501, "longitude": 30.5234}
CATALOG = ("GET", ROOT)
CHAIN = "megamarket"
LOCAL = "482676003"


async def body(client, method, path, *, status=200, **kwargs):
    async with client.request(method, path, **kwargs) as response:
        assert response.status == status, await response.text()
        return await response.json()


@pytest.fixture
def catalog():
    return json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))


async def open_ready(open_client, dsn, transport):
    client = await open_client(dsn, transport=transport)
    await expect_database(client, "ok")
    return client


async def test_discovery_cache_manual_selection_and_restart(open_client, postgres_dsn, clock, catalog):
    client = await open_ready(open_client, postgres_dsn, ReplayTransport({CATALOG: replay_json(200, catalog)}))
    assert CHAIN in {chain["id"] for chain in await body(client, "GET", "/api/chains")}
    result = await body(client, "POST", "/api/settings", json={**CENTER, "chains": [CHAIN, "novus"]})
    assert result["city"] == "Київ"
    assert result["missing"] == ["novus"]
    store, = result["stores"]
    assert store["store_id"] == LOCAL
    assert store["distance_km"] == pytest.approx(2.13, abs=0.03)
    assert not store["manual"]
    chosen = await body(client, "GET", "/api/stores")
    golden = json.loads((FIXTURES.parents[1] / "api/stores.json").read_text(encoding="utf-8"))
    assert chosen == result == golden

    await client.close()
    replay = ReplayTransport({})
    client = await open_ready(open_client, postgres_dsn, replay)
    clock.advance(timedelta(hours=23, minutes=59))
    assert await body(client, "GET", "/api/stores") == chosen
    all_stores = await body(client, "GET", f"/api/stores?chain={CHAIN}&all=true")
    other = next(store for store in all_stores["stores"] if store["distance_km"] > 5)
    result = await body(client, "POST", "/api/settings", json={
        "city_override": "Дніпро", "store_overrides": {CHAIN: other["store_id"]},
    })
    assert result["city"] == "Дніпро"
    manual, = result["stores"]
    assert manual["store_id"] == other["store_id"] and manual["manual"]
    await client.close()
    client = await open_ready(open_client, postgres_dsn, replay)
    assert (await body(client, "GET", "/api/stores"))["stores"] == [manual]
    adjusted = await body(client, "POST", "/api/settings", json={"radius_km": 6})
    assert adjusted["stores"][0] == manual
    await body(client, "POST", "/api/settings", status=400, json={"store_overrides": {CHAIN: "missing"}})
    assert (await body(client, "GET", "/api/stores"))["stores"] == adjusted["stores"]
    restored = await body(client, "POST", "/api/settings", json={"store_overrides": {}, "city_override": None})
    assert restored["city"] == "Київ"
    assert restored["stores"][0] == store

    wider = await body(client, "POST", "/api/settings", json={"radius_km": 10, "chains": ["metro"]})
    metro, = wider["stores"]
    assert metro["store_id"] == "48215633"
    assert metro["distance_km"] == pytest.approx(9.809, abs=0.001)
    assert wider["missing"] == []
    assert replay.requests == []


async def test_failed_refresh_does_not_drop_selection_and_success_can_replace_it(
    open_client, postgres_dsn, clock, catalog,
):
    responses = {CATALOG: replay_json(200, catalog)}
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(responses))
    original = await body(client, "POST", "/api/settings", json={**CENTER, "chains": []})
    assert {"novus", "metro"} <= set(original["missing"])
    assert {"auchan", CHAIN} <= {store["chain"] for store in original["stores"]}

    # Новий ближчий магазин не скидає чинний вибір після оновлення каталогу.
    nearby = {
        "id": "synthetic-new", "name": "Тестовий магазин", "retail_chain": CHAIN,
        "address": {"city": "Київ", "street": "Тестова", "coords": {"lat": 50.4502, "lng": 30.5235}},
    }
    clock.advance(timedelta(hours=24))
    responses[CATALOG] = replay_json(200, [nearby, *catalog])
    assert await body(client, "GET", "/api/stores") == original

    # Пошкоджений запис не означає, що магазин зник із переліку.
    clock.advance(timedelta(hours=24))
    responses[CATALOG] = replay_json(200, [{**nearby, "address": {}}, *catalog])
    assert await body(client, "GET", "/api/stores") == original
    assert (await health(client))["providers"][CHAIN] == {"kind": "format_changed"}

    clock.advance(timedelta(seconds=1))
    responses[CATALOG] = replay_json(429, {})
    assert (await body(client, "GET", "/api/stores"))["stores"] == original["stores"]
    assert (await health(client))["providers"][CHAIN]["kind"] == "paused"
    clock.advance(timedelta(hours=1))
    responses[CATALOG] = replay_json(200, [row for row in catalog if row["id"] != LOCAL])
    result = await body(client, "GET", "/api/stores")
    assert next(store for store in result["stores"] if store["chain"] == CHAIN)["store_id"] == "48267601"
    assert CHAIN not in result["missing"]
    assert (await health(client))["host_pauses"] == {}


async def test_host_pause_survives_restart_and_resets_after_success(open_client, postgres_dsn, clock):
    responses = {CATALOG: HttpResponse(503, b"", {"cf-mitigated": "challenge"})}
    transport = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, transport)
    host = "stores-api.zakaz.ua"
    for hours in (1, 2, 4, 6, 6):
        start = clock.now()
        await body(client, "POST", "/api/settings", json={**CENTER, "chains": ["metro"]})
        until = (start + timedelta(hours=hours)).isoformat()
        current = await health(client)
        assert current["host_pauses"][host]["until"] == until
        assert current["providers"]["metro"] == {"kind": "paused", "until": until}
        await client.close()
        transport.requests.clear()
        client = await open_ready(open_client, postgres_dsn, transport)
        await body(client, "GET", "/api/stores")
        assert transport.requests == []
        responses[CATALOG] = replay_json(403, {})
        clock.advance(timedelta(hours=hours))

    responses[CATALOG] = replay_json(200, [])
    await body(client, "GET", "/api/stores")
    assert (await health(client))["host_pauses"] == {}
    clock.advance(timedelta(hours=24))
    responses[CATALOG] = replay_json(429, {})
    await body(client, "GET", "/api/stores")
    assert (await health(client))["host_pauses"][host]["until"] == (clock.now() + timedelta(hours=1)).isoformat()
