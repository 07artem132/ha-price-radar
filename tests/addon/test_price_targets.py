import asyncio
import shutil
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from uuid import uuid4
from zoneinfo import ZoneInfo

from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE
from price_radar.app.target_evaluation import public_fact, unit_price
from test_price_collection import MEGAMARKET, METRO, OTHER, ROOT, Catalogue, replay_json, request, wait_for_scan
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


async def configured(open_client, postgres_dsn, clock, *, chains=("metro", "megamarket"), **kwargs):
    catalog = Catalogue()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), **kwargs)
    async with asyncio.timeout(12):
        await client.app[DATABASE].wait_ready()
    await catalog.settings(client, chains=list(chains))
    await wait_for_scan(client, timeout=15)
    watch = await catalog.watch(client, clock)
    return catalog, client, watch["id"]


async def policy(client, *, status=200, **values):
    before = (await request(client, "GET", "/api/settings"))["policy"]
    return await request(client, "POST", "/api/settings", status=status, json={"policy": {
        "schema_version": 1, "revision": before["revision"], "values": values,
    }})


async def test_unit_target_uses_exact_public_price_and_keeps_pending_crossing(open_client, postgres_dsn, clock):
    catalog, client, watch_id = await configured(open_client, postgres_dsn, clock)
    target = await create(client, unit_target(watch_id))
    last = await wait_for_scan(client, timeout=15)
    catalog.responses["GET", f"{ROOT}{MEGAMARKET}/products/search/?q={catalog.ean.removeprefix('0')}"] = replay_json(
        200, {"results": []})
    await policy(client, **{SETTING: True})

    async def observe(price, status=200):
        nonlocal last
        catalog.offer(METRO, price=price, weight=2500, status=status)
        clock.advance(timedelta(seconds=5))
        await request(client, "POST", "/api/scan")
        last = await wait_for_scan(client, last, clock=clock, timeout=15)
        current, = (await request(client, "GET", PATH))["targets"]
        return current["evaluation"]

    async def pending():
        return (await request(client, "GET", PATH, params={"projection": "candidates"}))["candidates"]

    # 1750.01 / 2.5 = 700.004, although its display rounds to 700.00.
    assert (await observe(160000))["status"] == "at_or_below"
    assert not await pending()
    assert (await observe(175001))["status"] == "above"
    assert not await pending()
    assert (await observe(169000, 500))["status"] == "incomplete"
    assert (await observe(175000))["status"] == "at_or_below"
    first, = await pending()
    assert first["target_id"] == target["id"]
    assert (await observe(169000, 500))["status"] == "incomplete"
    assert not await pending()
    assert (await observe(169000))["status"] == "at_or_below"
    recovered, = await pending()
    assert recovered["key"] == first["key"]
    assert (await observe(175001))["status"] == "above"
    assert not await pending()
    await observe(175000)
    second, = await pending()
    assert second["key"] != first["key"]
    renamed = await request(client, "PUT", f"{PATH}/{target['id']}", json={
        **unit_target(watch_id, name="Зерна"), "revision": target["revision"],
    })
    preserved, = await pending()
    assert preserved["key"] == second["key"] and preserved["name"] == "Зерна"
    await client.close()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    async with asyncio.timeout(12):
        await client.app[DATABASE].wait_ready()
    resumed, = await pending()
    assert resumed["key"] == second["key"]
    clock.advance(timedelta(hours=24))
    assert not await pending()
    current, = (await request(client, "GET", PATH))["targets"]
    assert current["evaluation"]["issues"][0]["code"] == "stale"
    assert current["last_complete"]["amount_uah"] == "700.00"
    last = await wait_for_scan(client, last, clock=clock, timeout=15)
    changed = await request(client, "PUT", f"{PATH}/{target['id']}", json={
        **unit_target(watch_id, threshold_uah="701"), "revision": renamed["revision"],
    })
    assert not await pending()
    assert (await observe(175000))["status"] == "at_or_below"
    assert not await pending()
    await policy(client, **{SETTING: False})
    current, = (await request(client, "GET", PATH))["targets"]
    assert current["evaluation"] == {"status": "disabled"} and current["epoch"] > changed["epoch"]
    await policy(client, **{SETTING: True})
    assert (await observe(175000))["status"] == "at_or_below"
    assert not await pending()


async def test_unit_target_distinguishes_empty_scope_and_stale_unscanned_store(open_client, postgres_dsn, clock):
    catalog, client, watch_id = await configured(open_client, postgres_dsn, clock)
    target = await create(client, unit_target(watch_id, stores=[store(), store("megamarket", MEGAMARKET)]))
    last = await wait_for_scan(client, timeout=15)
    barcode = ("GET", f"{ROOT}{MEGAMARKET}/products/search/?q={catalog.ean.removeprefix('0')}")
    catalog.responses[barcode] = replay_json(200, {"results": []})
    catalog.offer(METRO, price=63000, weight=900)
    await policy(client, **{SETTING: True})
    clock.advance(timedelta(seconds=5))
    await request(client, "POST", "/api/scan")
    last = await wait_for_scan(client, last, clock=clock, timeout=15)
    current, = (await request(client, "GET", PATH))["targets"]
    assert current["evaluation"]["amount_uah"] == "700.00"
    assert current["evaluation"]["store"] == store()
    old_expiry = datetime.fromisoformat(current["evaluation"]["valid_until"])
    first_scan = datetime.fromisoformat(current["evaluation"]["observed_at"])

    metro_only = (clock.now() + timedelta(minutes=2)).astimezone(ZoneInfo("Europe/Kyiv")).strftime("%H:%M")
    await policy(client, scan_times_overrides={"metro": [metro_only]})
    requested = catalog.transport.requests.count(barcode)
    clock.advance(timedelta(minutes=2))
    last = await wait_for_scan(client, last, clock=clock, timeout=15)
    current, = (await request(client, "GET", PATH))["targets"]
    expiry = datetime.fromisoformat(current["evaluation"]["valid_until"])
    assert old_expiry <= expiry <= first_scan + timedelta(hours=24)
    assert catalog.transport.requests.count(barcode) == requested
    await catalog.settings(client, chains=["metro"])
    current, = (await request(client, "GET", PATH))["targets"]
    assert current["epoch"] > target["epoch"]
    assert current["evaluation"]["issues"] == [{"code": "store_unavailable", **store("megamarket", MEGAMARKET)}]


async def test_price_target_rejects_scan_started_before_threshold_edit(open_client, postgres_dsn, clock):
    catalog, client, watch_id = await configured(open_client, postgres_dsn, clock, chains=("metro",))
    last = await wait_for_scan(client, timeout=15)
    target = await create(client, unit_target(watch_id))
    await policy(client, **{SETTING: True})
    catalog.offer(METRO, price=70800, weight=1000)
    clock.advance(timedelta(seconds=5))
    await request(client, "POST", "/api/scan")
    last = await wait_for_scan(client, last, clock=clock, timeout=15)
    current, = (await request(client, "GET", PATH))["targets"]
    assert current["evaluation"]["status"] == "above"

    entered, release = asyncio.Event(), asyncio.Event()
    route = catalog.detail_route(METRO)
    catalog.offer(METRO, price=69900, weight=1000)
    answer = catalog.responses[route]

    async def blocked():
        entered.set()
        await release.wait()
        return answer

    catalog.responses[route] = blocked()
    clock.advance(timedelta(seconds=5))
    await request(client, "POST", "/api/scan")
    try:
        async with asyncio.timeout(10):
            await entered.wait()
        await request(client, "PUT", f"{PATH}/{target['id']}", json={
            **unit_target(watch_id, threshold_uah="710"), "revision": target["revision"],
        })
    finally:
        release.set()
    last = await wait_for_scan(client, last, clock=clock, timeout=15)
    current, = (await request(client, "GET", PATH))["targets"]
    assert current["evaluation"]["status"] == "incomplete"
    assert current["last_complete"] is None
    assert (await request(client, "GET", PATH, params={"projection": "candidates"}))["candidates"] == []


def test_strict_unit_basis_uses_public_price_and_known_packaging():
    at = datetime(2026, 1, 1, tzinfo=UTC)
    base = Offer("metro", METRO, "store", "sku", "Кава", Decimal(354), "https://example.invalid", "in_stock", at,
                 size_value=Decimal(500), size_unit="g", card_price=Decimal(245), conditional_offer="від трьох",
                 pack_count=2)
    assert unit_price(public_fact(base, at), "kg") == (Fraction(708), False)
    assert unit_price(public_fact(base, at), "pcs") == (Fraction(177), False)
    assert unit_price(public_fact(base, at), "l") == (None, False)
    assert unit_price(public_fact(replace(base, size_value=Decimal("NaN")), at), "kg") == (None, True)
    assert unit_price(public_fact(replace(base, weighted=True), at), "kg") == (Fraction(354), False)
    assert "price" not in public_fact(replace(base, stock="out_of_stock"), at)
    assert public_fact(replace(base, stock="unknown"), at) == {"issue": "unknown_stock"}
    until = at + timedelta(minutes=30)
    assert public_fact(replace(base, promotion_ends_at=until), at)["until"] == until.isoformat()


async def test_price_target_upgrade_preserves_watch_and_no_definitions(open_client, postgres_dsn, clock, tmp_path):
    old = tmp_path / "migrations"
    old.mkdir()
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    target_index = next(i for i, migration in enumerate(migrations) if migration.name.endswith("_price_targets.sql"))
    for migration in migrations[:target_index]:
        shutil.copyfile(migration, old / migration.name)
    catalog = Catalogue()
    key = f"metro:{catalog.ean}"
    with (old / migrations[target_index - 1].name).open("a", encoding="utf-8") as seed:
        seed.write(f"""
            INSERT INTO products (chain, product_id, title, title_norm, norm_version, size_value, size_unit, url, last_seen)
            VALUES ('metro', '{catalog.ean}', 'Гречка', 'гречка', 1, 1000, 'g', 'https://example.invalid/', now());
            WITH watch AS (
                INSERT INTO watches (kind, title, product_key, created_at)
                VALUES ('product', 'Гречка', '{key}', now()) RETURNING id
            ), manual AS (
                INSERT INTO watch_sources (watch_id, source, ref, added_at)
                SELECT id, 'manual', '', now() FROM watch
            )
            INSERT INTO watch_products (watch_id, product_key, role, refreshed_at)
            SELECT id, '{key}', 'self', now() FROM watch;
        """)
    client = await open_client(postgres_dsn, migrations=old, scan_times=("01:00",))
    await expect_database(client, "ok", version=target_index)
    await client.close()
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    await expect_database(client, "ok", version=len(migrations))
    await catalog.settings(client)
    await wait_for_scan(client, clock=clock)
    watch, = await request(client, "GET", "/api/watchlist")
    assert watch["product_key"] == key
    assert await request(client, "GET", PATH) == {"enabled": False, "targets": []}
    assert (await create(client, unit_target(watch["id"])))["watch_id"] == watch["id"]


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
    assert (await request(client, "GET", PATH))["targets"] == [
        {**target, "evaluation": {"status": "disabled"}, "last_complete": None},
    ]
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
