import asyncio
import shutil
from uuid import uuid4

from price_radar.app.server import DATABASE
from test_price_collection import MEGAMARKET, METRO, OTHER, Catalogue, request, wait_for_scan
from test_storage import MIGRATIONS, expect_database


PATH = "/api/price-targets"
SETTING = "price_targets_enabled"


def store(chain="metro", store_id=METRO):
    return {"chain": chain, "store_id": store_id}


def unit_target(watch_id, **changes):
    return {"name": "Кава", "enabled": True, "kind": "unit", "threshold_uah": "700.00",
            "stores": [store()], "watch_id": watch_id, "unit": "kg", **changes}


async def create(client, payload):
    async with client.post(PATH, json=payload) as response:
        assert response.status == 201, await response.text()
        assert "no-store" in response.headers["Cache-Control"]
        return await response.json()


async def configured(open_client, postgres_dsn, clock, **kwargs):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), **kwargs)
    async with asyncio.timeout(12):
        await client.app[DATABASE].wait_ready()
    await catalog.settings(client, chains=["metro", "megamarket"])
    await wait_for_scan(client, timeout=15)
    watch = await catalog.watch(client, clock)
    return catalog, client, watch["id"]


async def policy(client, *, status=200, **values):
    before = (await request(client, "GET", "/api/settings"))["policy"]
    return await request(client, "POST", "/api/settings", status=status, json={"policy": {
        "schema_version": 1, "revision": before["revision"], "values": values,
    }})


async def test_price_target_upgrade_preserves_watch_and_no_definitions(open_client, postgres_dsn, clock, tmp_path):
    old = tmp_path / "migrations"
    old.mkdir()
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    target_index = next(i for i, migration in enumerate(migrations) if migration.name.endswith("_price_targets.sql"))
    for migration in migrations[:target_index]:
        shutil.copyfile(migration, old / migration.name)
    catalog, client, watch_id = await configured(open_client, postgres_dsn, clock, migrations=old)
    await client.close()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    async with asyncio.timeout(12):
        await client.app[DATABASE].wait_ready()
    await expect_database(client, "ok", version=len(migrations))
    assert await request(client, "GET", PATH) == {"enabled": False, "targets": []}
    assert (await create(client, unit_target(watch_id)))["watch_id"] == watch_id


async def test_price_targets_crud_and_concurrent_revision(open_client, postgres_dsn, clock):
    catalog, client, watch_id = await configured(open_client, postgres_dsn, clock)
    milk = await request(client, "POST", "/api/watchlist", json={"kind": "need", "query": "молоко"})
    assert await request(client, "GET", PATH) == {"enabled": False, "targets": []}
    payload = unit_target(watch_id, stores=[store(), store("megamarket", MEGAMARKET)])
    coffee = await create(client, payload)
    basket = await create(client, {"name": "Закупівля", "kind": "list", "enabled": True,
                                   "threshold_uah": "600.00", "stores": [store()], "items": [
        {"watch_id": watch_id, "amount": "0.5", "unit": "kg"}, {"watch_id": milk["id"], "amount": "2", "unit": "l"},
    ]})
    path = f"{PATH}/{coffee['id']}"

    async def rename(name):
        async with client.put(path, json={**payload, "revision": coffee["revision"], "name": name}) as response:
            return response.status, await response.json()

    first, second = sorted(await asyncio.gather(rename("Кава 1"), rename("Кава 2")), key=lambda result: result[0])
    assert (first[0], second[0], second[1]["error"]) == (200, 409, "stale_revision")
    assert first[1]["epoch"] == coffee["epoch"]
    await request(client, "DELETE", path, params={"revision": coffee["revision"]}, status=409)
    await request(client, "DELETE", f"/api/watchlist/{milk['id']}", status=204)
    await client.close()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    async with asyncio.timeout(12):
        await client.app[DATABASE].wait_ready()
    await policy(client, **{SETTING: True})
    targets = {item["id"]: item for item in (await request(client, "GET", PATH))["targets"]}
    assert targets[coffee["id"]]["stores"] == payload["stores"]
    assert targets[coffee["id"]]["name"] == first[1]["name"]
    assert targets[basket["id"]]["items"] == basket["items"]
    assert targets[basket["id"]]["issue"] == {"code": "watch_unavailable", "watch_id": milk["id"]}
    await request(client, "DELETE", path, params={"revision": first[1]["revision"]}, status=204)
    await request(client, "DELETE", path, params={"revision": first[1]["revision"]}, status=404)


async def test_price_target_rejects_invalid_definitions_atomically(open_client, postgres_dsn, clock):
    _, client, watch_id = await configured(open_client, postgres_dsn, clock)
    payload = unit_target(watch_id)
    target = await create(client, payload)
    path = f"{PATH}/{target['id']}"
    row = {"watch_id": watch_id, "unit": "kg", "amount": "1"}
    basket = {key: value for key, value in payload.items() if key not in {"watch_id", "unit"}}
    basket["kind"] = "list"
    for invalid in ({"enabled": 1}, {"extra": False}, {"threshold_uah": True}, {"threshold_uah": "NaN"},
                    {"threshold_uah": "Infinity"}, {"threshold_uah": "700.001"}, {"threshold_uah": "0"},
                    {"threshold_uah": "1000000"}, {"unit": "pack"}, {"watch_id": True}, {"watch_id": 99999},
                    {"stores": []}, {"stores": [store(), store()]}, {"stores": [store(store_id=OTHER)]},
                    {"stores": [store(store_id=str(i)) for i in range(7)]}, {"revision": True}):
        await request(client, "PUT", path, json={**payload, "revision": target["revision"], **invalid}, status=400)
    for items in ([row, row], [row] * 31, [{**row, "amount": False}], [{**row, "amount": "0.5", "unit": "pcs"}]):
        await request(client, "POST", PATH, json={**basket, "items": items}, status=400)
    await request(client, "PUT", f"{PATH}/{uuid4()}", json={**payload, "revision": 1}, status=404)
    assert (await request(client, "GET", PATH))["targets"] == [target]
    changed = await request(client, "PUT", path, json={
        **payload, "revision": target["revision"], "threshold_uah": "750",
    })
    assert changed["threshold_uah"] == "750.00" and changed["epoch"] > target["epoch"]


async def test_price_targets_live_toggle_and_store_epoch(open_client, postgres_dsn, clock):
    catalog, client, watch_id = await configured(open_client, postgres_dsn, clock)
    target = await create(client, unit_target(watch_id))
    traffic = tuple(catalog.transport.requests)
    await policy(client, status=400, **{SETTING: 1})
    assert (await request(client, "GET", PATH))["enabled"] is False
    await policy(client, **{SETTING: True})
    state = await request(client, "GET", PATH)
    assert state["enabled"] is True
    (active,) = state["targets"]
    assert active["epoch"] > target["epoch"]
    await policy(client, **{SETTING: False})
    state = await request(client, "GET", PATH)
    assert state["enabled"] is False
    assert state["targets"][0]["epoch"] > active["epoch"]
    assert tuple(catalog.transport.requests) == traffic
    await catalog.settings(client, chains=["metro", "megamarket"], store_overrides={"metro": OTHER})
    await policy(client, **{SETTING: True})
    (missing,) = (await request(client, "GET", PATH))["targets"]
    assert missing["stores"] == [store()]
    assert missing["issue"] == {"code": "store_unavailable", **store()}
    await catalog.settings(client, chains=["metro", "megamarket"], store_overrides={"metro": METRO})
    (restored,) = (await request(client, "GET", PATH))["targets"]
    assert restored["epoch"] > missing["epoch"] and restored["issue"]["code"] == "insufficient_coverage"


async def test_price_target_cap_is_checked_under_concurrent_creation(open_client, postgres_dsn, clock):
    _, client, watch_id = await configured(open_client, postgres_dsn, clock)
    payload = unit_target(watch_id)
    first = await create(client, payload)
    async with client.app[DATABASE].acquire() as connection:
        await connection.execute("""
            INSERT INTO price_targets (id, name, enabled, threshold_cents, definition)
            SELECT gen_random_uuid(), name, enabled, threshold_cents, definition
            FROM price_targets CROSS JOIN generate_series(1, 98) WHERE id = $1::text::uuid
            """, first["id"])

    async def attempt():
        async with client.post(PATH, json=payload) as response:
            return response.status, await response.json()

    added, rejected = sorted(await asyncio.gather(attempt(), attempt()), key=lambda result: result[0])
    assert added[0] == 201
    assert rejected == (400, {"error": "target_limit", "limit": 100})
    assert len((await request(client, "GET", PATH))["targets"]) == 100
