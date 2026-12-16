import asyncio
import json
import shutil
from datetime import timedelta
from pathlib import Path

from price_radar.app.http import HttpResponse

from test_price_collection import MEGAMARKET, METRO, Catalogue, request, wait_for_scan
from test_storage import MIGRATIONS, expect_database, health


async def test_settings_sources_atomic_patch_and_restart(open_client, postgres_dsn):
    catalog = Catalogue()
    kwargs = {"transport": catalog.transport, "scan_times": ("18:00", "08:00")}
    client = await open_client(postgres_dsn, **kwargs)
    await expect_database(client, "ok")

    async def read():
        return (await request(client, "GET", "/api/settings"))["policy"]

    async def write(values, version, *, status=200, **legacy):
        return await request(client, "POST", "/api/settings", status=status, json={
            **legacy, "policy": {"schema_version": 1, "revision": version, "values": values},
        })

    baseline = await read()
    assert baseline["global"]["scan_times"] == {"value": ["08:00", "18:00"], "source": "addon"}
    result = await write({"scan_times": ["19:00", "07:30"], "scan_times_overrides": {"metro": ["20:00"]}},
                         baseline["revision"])
    policy = result["policy"]
    assert policy["global"]["scan_times"] == {"value": ["07:30", "19:00"], "source": "ha_global"}
    assert policy["chains"]["metro"]["scan_times"] == {"value": ["20:00"], "source": "ha_chain"}
    assert policy["chains"]["megamarket"]["scan_times"] == policy["global"]["scan_times"]
    assert (await request(client, "GET", "/api/scan"))["last_scan"] is None

    for invalid in ({"scan_times": ["19:00", "19:00"]}, {"scan_times": ["24:00"]},
                    {"scan_times_overrides": {"unknown": ["20:00"]}}, {"unknown": 1}):
        rejected = await write({"scan_times": ["21:00"], **invalid}, policy["revision"], status=400)
        assert rejected["field"] == next(iter(invalid))
        assert await read() == policy
    await write({"scan_times_overrides": {}}, baseline["revision"], status=409)
    await write({"scan_times": ["21:00"]}, policy["revision"], status=400, radius_km=0)
    assert await read() == policy

    legacy = await catalog.settings(client, radius_overrides={"metro": 10}, min_real_discount=21)
    assert "policy" not in legacy
    assert legacy["stores"][0]["chain"] == "metro"
    await wait_for_scan(client)
    persisted = await read()
    assert persisted["global"]["min_real_discount"] == {"value": 21, "source": "ha_global"}
    assert persisted["chains"]["metro"]["radius_km"] == {"value": 10, "source": "ha_chain"}
    await client.close()
    client = await open_client(postgres_dsn, **kwargs)
    await expect_database(client, "ok")
    assert await read() == persisted

    inherited = (await write({"scan_times_overrides": {}}, persisted["revision"]))["policy"]
    assert inherited["chains"]["metro"]["scan_times"] == policy["global"]["scan_times"]
    reset = (await write({"scan_times": None}, inherited["revision"]))["policy"]
    assert reset["global"]["scan_times"] == baseline["global"]["scan_times"]


async def test_live_policy_golden_and_atomic_analysis_bounds(open_client, postgres_dsn):
    golden = json.loads((Path(__file__).parents[1] / "fixtures/api/settings-policy.json").read_text(encoding="utf-8"))
    expected = golden["policy"]
    client = await open_client(postgres_dsn, transport=Catalogue().transport, scan_times=("09:00", "21:00"))
    await expect_database(client, "ok")

    async def write(values, revision, status=200):
        return await request(client, "POST", "/api/settings", status=status, json={
            "policy": {"schema_version": expected["schema_version"], "revision": revision, "values": values},
        })

    updated = (await write(expected["values"], 0))["policy"]
    assert {key: updated[key] for key in ("revision", "schema_version", "values")} == {
        key: expected[key] for key in ("revision", "schema_version", "values")
    }
    assert {key: updated["global"][key] for key in expected["global"]} == expected["global"]
    for chain, effective in expected["chains"].items():
        assert {key: updated["chains"][chain][key] for key in effective} == effective

    for key, invalid in (("need_match_interval_days", 6), ("need_match_interval_days", 7.5),
                         ("need_candidate_limit_overrides", {"metro": 6}), ("need_candidate_limit", True),
                         ("min_real_discount_overrides", {"metro": -1}), ("min_real_discount", 101),
                         ("plan_mode", "unsupported"), ("plan_max_stores", 4), ("plan_max_distance_km", -1),
                         ("plan_store_penalty_uah", 1001), ("plan_deals_premium_pct", 101),
                         ("plan_max_overbuy_ratio", 0.9)):
        assert (await write({"scan_times": ["11:00"], key: invalid}, updated["revision"], 400))["field"] == key
    assert (await request(client, "GET", "/api/settings"))["policy"] == updated

    unlimited = (await write({"plan_max_distance_km": "unlimited"}, updated["revision"]))["policy"]
    assert unlimited["global"]["plan_max_distance_km"] == {"value": None, "source": "ha_global"}
    removed = (await write({"plan_max_distance_km": None}, unlimited["revision"]))["policy"]
    assert removed["global"]["plan_max_distance_km"] == updated["global"]["plan_max_distance_km"]


async def test_upgrade_keeps_discovery_without_replaying_old_ha_values(open_client, postgres_dsn, tmp_path):
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    for path in migrations:
        shutil.copy(path, tmp_path)
    with (tmp_path / migrations[-1].name).open("a", encoding="utf-8") as seed:
        seed.write("""
            INSERT INTO settings (key, value) VALUES ('discovery', '{
                "latitude":50.4501,"longitude":30.5234,"city_override":"Київ","radius_km":15,
                "radius_overrides":{"metro":7},"chains":["metro"],"min_real_discount":24
            }');
        """)
    catalog = Catalogue()
    version = len(migrations)
    client = await open_client(postgres_dsn, migrations=tmp_path, transport=catalog.transport)
    await expect_database(client, "ok", version=version)
    result = await request(client, "GET", "/api/settings")
    policy = result["policy"]
    assert policy["global"]["scan_times"] == {"value": ["08:00", "18:00"], "source": "default"}
    assert policy["values"]["min_real_discount"] == 24
    assert policy["global"]["radius_km"] == {"value": 15, "source": "ha_global"}
    assert policy["chains"]["metro"]["radius_km"] == {"value": 7, "source": "ha_chain"}
    assert "Київ" not in str(result) and "50.4501" not in str(result)
    await request(client, "POST", "/api/settings?initialize=true", json={
        "latitude": 50.4501, "longitude": 30.5234, "radius_km": 9, "radius_overrides": {"metro": 9},
        "chains": ["eva"], "min_real_discount": 30, "store_overrides": {"metro": "stale"},
    })
    assert await request(client, "GET", "/api/settings") == result
    await request(client, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": policy["revision"], "values": {"min_real_discount": None},
    }})
    await client.close()

    client = await open_client(postgres_dsn, transport=catalog.transport)
    await expect_database(client, "ok", version=version)
    effective = (await request(client, "GET", "/api/settings"))["policy"]
    assert effective["global"]["min_real_discount"]["source"] == "default"


async def test_schedule_moves_and_scans_only_due_chains(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("09:00",))
    await expect_database(client, "ok")
    await catalog.settings(client, chains=["metro", "megamarket"])
    last = await wait_for_scan(client)
    metro = await catalog.watch(client, clock)
    megamarket = await catalog.watch(client, clock, "megamarket")
    current = (await request(client, "GET", "/api/settings"))["policy"]
    await request(client, "POST", "/api/settings?scan=true", json={"policy": {
        "schema_version": 1, "revision": current["revision"], "values": {
            "scan_times": ["10:00"], "scan_times_overrides": {"megamarket": ["11:00"]},
        },
    }})
    catalog.transport.requests.clear()
    clock.advance(timedelta(hours=1))
    assert await request(client, "GET", "/api/scan") == {"running": False, "last_scan": last}
    assert not catalog.transport.requests
    clock.advance(timedelta(hours=1))
    last = await wait_for_scan(client, last)
    assert catalog.detail_route("48215633") in catalog.transport.requests
    assert catalog.detail_route("482676003") not in catalog.transport.requests
    catalog.transport.requests.clear()
    clock.advance(timedelta(hours=1))
    await wait_for_scan(client, last)
    assert catalog.detail_route("482676003") in catalog.transport.requests
    assert catalog.detail_route("48215633") not in catalog.transport.requests
    watches = {item["id"]: item for item in await request(client, "GET", "/api/watchlist")}
    assert watches[metro["id"]]["best"]["price"] == 100
    assert watches[megamarket["id"]]["best"]["price"] == 100


async def test_shared_hour_keeps_host_limits_and_finishes_after_replanning(open_client, postgres_dsn, clock):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("08:10", "08:20"))
    await expect_database(client, "ok")
    await catalog.settings(client, chains=["metro", "megamarket"])
    last = await wait_for_scan(client)
    await catalog.watch(client, clock)
    await catalog.watch(client, clock, "megamarket")
    routes = {catalog.detail_route(store) for store in (METRO, MEGAMARKET)}
    gates = {route: asyncio.get_running_loop().create_future() for route in routes}
    originals = {route: catalog.responses[route] for route in routes}
    catalog.responses.update(gates)
    catalog.transport.requests.clear()

    async def observe(count):
        async with asyncio.timeout(3):
            while len(catalog.transport.requests) < count:
                await asyncio.sleep(0.001)

    try:
        clock.advance(timedelta(minutes=10) - timedelta(seconds=2))
        await observe(1)
        first, = catalog.transport.requests
        assert first in routes
        assert await request(client, "GET", "/api/scan") == {"running": True, "last_scan": last}
        revision = (await request(client, "GET", "/api/settings"))["policy"]["revision"]
        await request(client, "POST", "/api/settings", json={"policy": {
            "schema_version": 1, "revision": revision, "values": {"scan_times": ["08:30"]},
        }})
        assert catalog.transport.requests == [first]
        gates[first].set_result(originals[first])
        clock.advance(timedelta(milliseconds=999))
        assert await request(client, "GET", "/api/scan") == {"running": True, "last_scan": last}
        assert catalog.transport.requests == [first]
        clock.advance(timedelta(milliseconds=1))
        await observe(2)
        second = catalog.transport.requests[1]
        assert {first, second} == routes
        gates[second].set_result(HttpResponse(429, b"", {}))
    finally:
        for route, gate in gates.items():
            if not gate.done():
                gate.set_result(originals[route])

    finished = await wait_for_scan(client, last)
    assert (await health(client))["host_pauses"]["stores-api.zakaz.ua"]["step"] == 0
    assert await request(client, "GET", "/api/scan") == {"running": False, "last_scan": finished}
    clock.advance(timedelta(minutes=9, seconds=59))
    assert await request(client, "GET", "/api/scan") == {"running": False, "last_scan": finished}
    clock.advance(timedelta(minutes=10))
    await wait_for_scan(client, finished)
    assert catalog.transport.requests == [first, second]
    providers = (await health(client))["providers"]
    assert providers["metro"] == providers["megamarket"]
    assert providers["metro"]["kind"] == "paused"
