import asyncio
import os
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import asyncpg
import pytest_asyncio

from price_radar.app.history.contract import QuantityTier
from price_radar.app.history.reader import iter_archive
from price_radar.app.history.storage import write_page
from price_radar.app.http import ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE, MATCHING

from test_history_contract import _price, sample  # noqa: F401
from test_package_history import enable
from test_price_collection import read_png, request
from test_storage import expect_database


async def _write(db, clock, *points):
    async with db.acquire() as conn, conn.transaction():
        result = await write_page(conn, points, retention_day=clock.today())
    assert not result.conflicts and not result.expired


async def _read_archive(connection, today, **filters):
    async with connection.transaction(isolation="repeatable_read", readonly=True):
        return [point async for point in iter_archive(connection, today=today, **filters)]


async def _history(api, product, scope):
    return await request(api, "GET", "/api/history", params={"product_key": product, "store_id": scope})


@pytest_asyncio.fixture
async def daily_history(open_client, postgres_dsn, clock, sample):
    header, card, own, other, _ = sample["archive_rows"]
    clock.advance(datetime.fromisoformat(header["exported_at"]) - clock.now())
    transport = ReplayTransport({})
    api = await open_client(postgres_dsn, transport=transport, scan_times=("00:01",), panel_port=0)
    await expect_database(api, "ok")
    await enable(api, True)
    kyiv, lviv = _price(own), _price(other)
    offer = Offer(chain=card["chain"], store_id=kyiv.scope_id, price_scope="store", product_id=card["product_id"],
                  title=card["title"], price=Decimal("99.00"), url="https://example.org/milk", stock="in_stock",
                  seen_at=datetime.fromisoformat(card["last_seen"]), ean=card["ean"],
                  size_value=Decimal(card["size_value"]), size_unit=card["size_unit"])
    other_product = replace(offer, product_id="milk-002")
    db = api.app[DATABASE]
    await db.remember_products([offer, other_product])
    tiers = tuple(QuantityTier(minimum=Decimal(raw["minimum"]),
                               maximum=None if raw["maximum"] is None else Decimal(raw["maximum"]),
                               step=Decimal(raw["step"]), unit=raw["unit"], pack_size=Decimal(raw["pack_size"]),
                               price=Decimal(raw["price"]), mode=raw["mode"]) for raw in sample["quantity_terms"])
    with_tiers = replace(lviv, product_key=other_product.product_key, facts=replace(
        lviv.facts, price=tiers[0].price, package=None, quantity_terms=tiers,
    ))
    catalog = _price(sample["observations"]["catalog"])
    package = {**catalog.facts.package, "family": '{"brand":"Тест","name":"Молоко"}', "available": True}
    catalog = replace(catalog, facts=replace(catalog.facts, package=package))
    kyiv = replace(kyiv, facts=replace(kyiv.facts, package=package))
    await _write(db, clock, lviv, with_tiers, _price(sample["observations"]["watch_mcp"]), catalog)
    yield api, transport, offer, kyiv, lviv, with_tiers
    assert not transport.requests


async def test_shared_history_scopes_feed_charts_and_evaluation(daily_history, clock):
    api, _, offer, kyiv, lviv, _ = daily_history
    key = offer.product_key
    scopes = (kyiv.key[:2], lviv.key[:2], kyiv.key[:2])
    db = api.app[DATABASE]
    histories = await db.history_batch(scopes, clock.today(), price_class="watch")
    assert histories == {kyiv.key[:2]: [{"day": kyiv.day, "price": Decimal("105.25"), "old_price": Decimal("125.00")}]}
    catalog = await db.history_batch(scopes, clock.today(), price_class="catalog")
    assert {scope: [row["price"] for row in points] for scope, points in catalog.items()} == {
        kyiv.key[:2]: [Decimal("105.25")], lviv.key[:2]: [Decimal("107.50")],
    }

    for expected in (kyiv, lviv):
        result = await _history(api, key, expected.scope_id)
        point, = result["points"]
        assert (result["scope_id"], result["title"], result["ref_price"]) == (
            expected.scope_id, "Молоко 850 г", float(expected.facts.price),
        )
        assert point["package"]["size_value"] == 900 and point["package"]["store_id"] == expected.scope_id
        assert (point["price"], point["seen_at"], point["winner_source"], point["watch_seen"], point["catalog_seen"]) == (
            float(expected.facts.price), expected.facts.seen_at.isoformat(), "catalog", expected.watch_seen, True,
        )
        assert point["public_quantity"] == (
            {"text": "2+1", "terms": [{"kind": "two_plus_one", "unit": "piece", "threshold": None, "max_bundles": 1}]}
            if expected is kyiv else None
        )
        package_info = await db.package_details(key, expected.scope_id)
        version, = package_info["versions"]
        version_point, = version["points"]
        assert (version["size_value"], version_point["day"], version_point["price"]) == (
            900, expected.day.isoformat(), float(expected.facts.price),
        )
    evaluated = await api.app[MATCHING].evaluate_groups({
        1: [offer], 2: [replace(offer, store_id=lviv.scope_id)],
    }, {"silpo": 15})
    assert {group: pairs[0][1].ref_price for group, pairs in evaluated.items()} == {
        1: Decimal("105.25"), 2: Decimal("107.50"),
    }

    path = f"/api/chart/{key}.png"
    before = await read_png(api, path, (800, 400), params={"store_id": kyiv.scope_id, "days": "all"})
    other = await read_png(api, path, (800, 400), params={"store_id": lviv.scope_id, "days": "all"})
    # Каталог доповнює історію без скану, тож last_scan не може бути ключем свіжості графіка.
    await _write(db, clock, replace(kyiv, watch_seen=False, facts=replace(
        kyiv.facts, seen_at=kyiv.facts.seen_at + timedelta(days=1), price=Decimal("73.51"),
    )))
    assert await read_png(api, path, (800, 400), params={"store_id": kyiv.scope_id, "days": "all"}) != before
    assert await read_png(api, path, (800, 400), params={"store_id": lviv.scope_id, "days": "all"}) == other


async def test_archive_reader_scope_retention_and_exact_contract(daily_history, clock, schema, postgres_dsn):
    api, _, offer, kyiv, lviv, with_tiers = daily_history
    db = api.app[DATABASE]
    at_cutoff = clock.now() - timedelta(days=90)
    shared = replace(kyiv, facts=replace(kyiv.facts, seen_at=at_cutoff))
    watch_expired = replace(lviv, watch_seen=True, catalog_seen=False, facts=replace(
        lviv.facts, seen_at=at_cutoff, winner_source="watch",
    ))
    catalog_expired = replace(lviv, facts=replace(lviv.facts, seen_at=at_cutoff - timedelta(days=1)))
    await _write(db, clock, shared, watch_expired, catalog_expired)
    async with db.acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key, value) VALUES ('policy.history_retention_days', '90'),
                                                      ('policy.catalog_retention_days', '91')
            ON CONFLICT (key) DO UPDATE SET value = excluded.value
            """)
    conn = await asyncpg.connect(postgres_dsn, server_settings={"search_path": schema})
    try:
        assert await _read_archive(conn, clock.today()) == [shared, kyiv, lviv, with_tiers]
        assert await _read_archive(conn, clock.today(), product_keys=[offer.product_key]) == [shared, kyiv, lviv]
        assert await _read_archive(conn, clock.today(), product_keys=()) == []
    finally:
        await conn.close()
    # Клас фільтрує саме членство: спільну точку досі утримує каталог.
    watch = await db.history_batch((kyiv.key[:2], lviv.key[:2]), clock.today(), None, price_class="watch")
    assert [row["day"] for row in watch[kyiv.key[:2]]] == [shared.day, kyiv.day]
    assert lviv.key[:2] not in watch
    assert [point["day"] for point in (await _history(api, offer.product_key, kyiv.scope_id))["points"]] == [
        shared.day.isoformat(), kyiv.day.isoformat(),
    ]
    assert [point["day"] for point in (await _history(api, offer.product_key, lviv.scope_id))["points"]] == [
        lviv.day.isoformat(),
    ]


async def _pg_tool(dsn, name, *args, **streams):
    if container := os.environ.get("PRICE_RADAR_TEST_PG_CONTAINER"):
        command = ("docker", "exec", "-i", container, name, "--dbname=postgresql://postgres@/postgres")
    else:
        command = (name, f"--dbname={dsn}")
    process = await asyncio.create_subprocess_exec(*command, *args, stderr=asyncio.subprocess.PIPE, **streams)
    _, errors = await process.communicate()
    assert process.returncode == 0, errors.decode(errors="replace")


async def test_pg_dump_restore_preserves_two_scoped_histories(daily_history, open_client, postgres_dsn, schema,
                                                              clock, tmp_path):
    api, transport, offer, kyiv, lviv, with_tiers = daily_history
    before = [await _history(api, offer.product_key, point.scope_id) for point in (kyiv, lviv)]
    dump = tmp_path / "history.dump"
    with dump.open("wb") as output:
        await _pg_tool(postgres_dsn, "pg_dump", "--format=custom", f"--schema={schema}", stdout=output)
    await api.close()
    conn = await asyncpg.connect(postgres_dsn)
    try:
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
    finally:
        await conn.close()
    with dump.open("rb") as source:
        await _pg_tool(postgres_dsn, "pg_restore", "--exit-on-error", "--single-transaction", "--no-owner",
                       "--no-privileges", stdin=source)
    restored = await open_client(postgres_dsn, transport=transport, scan_times=("00:01",), panel_port=0)
    await expect_database(restored, "ok")
    async with restored.app[DATABASE].acquire() as conn:
        assert await _read_archive(conn, clock.today()) == [kyiv, lviv, with_tiers]
    assert [await _history(restored, offer.product_key, point.scope_id) for point in (kyiv, lviv)] == before
