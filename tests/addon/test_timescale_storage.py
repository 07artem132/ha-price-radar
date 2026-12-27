"""S1: той самий застосунок на plain PostgreSQL і справжній TimescaleDB."""

import asyncio
import os
import shutil
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.clock import KYIV, ManualClock
from price_radar.app.db import MIGRATIONS
from price_radar.app.history.contract import DailyFacts, DailyPoint
from price_radar.app.history.storage import write_page
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE, create_app
from price_radar.app.settings import PolicyRegistry
from test_archive import _EXPORT, _archive, _import, _rows, four_offer_records, sample
from test_price_collection import METRO, OTHER, Catalogue, request
from test_retention import patch
from test_storage import expect_database

WATCH = "history_retention_days"
CATALOG = "catalog_retention_days"
COMPRESS = "catalog_compression_enabled"
COMPRESS_AFTER = "catalog_compression_after_days"
KEY = "metro:timescale-history"


@pytest_asyncio.fixture
async def storage_case(request, socket_enabled, tmp_path):
    enabled = os.environ.get("PRICE_RADAR_TEST_TIMESCALE_DSN")
    plain = os.environ.get("PRICE_RADAR_TEST_TIMESCALE_PLAIN_DSN")
    if not enabled and not plain and os.environ.get("PRICE_RADAR_TEST_TIMESCALE_REQUIRED") != "1":
        pytest.skip("Потрібні дві ізольовані бази з tools/timescale-test-bootstrap.sql.")
    assert plain and enabled, "Задайте обидві тестові адреси"
    dsn = plain if getattr(request, "param", None) == "plain" else enabled
    parsed = urlsplit(dsn)
    assert parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    assert parsed.username == "radar_ts_test"
    assert parsed.path == ("/radar_plain_storage" if dsn == plain else "/radar_ts_storage")
    schema = f"radar_ts_test_{uuid4().hex}"
    setup = await asyncpg.connect(dsn, server_settings={"search_path": f'"{schema}"'})
    try:
        assert setup.get_server_version().major == 17
        assert not await setup.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        # Реєструється завантажувачем навіть у базі без самого розширення.
        assert int(await setup.fetchval("SHOW timescaledb.max_background_workers")) >= 3
        assert await setup.fetchval("SELECT default_version FROM pg_available_extensions WHERE name = 'timescaledb'") == "2.31.0"
        installed = await setup.fetchrow("""
            SELECT extversion, nspname FROM pg_extension JOIN pg_namespace ON extnamespace = pg_namespace.oid
            WHERE extname = 'timescaledb'
            """)
        assert (tuple(installed) if installed else None) == (None if dsn == plain else ("2.31.0", "radar_ts_api"))
        assert not await setup.fetchval("SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'timescaledb_toolkit')")
        clock = ManualClock(datetime.combine(datetime.now(KYIV).date(), time(9), KYIV))

        @asynccontextmanager
        async def open_app(*, migrations=MIGRATIONS, address=dsn):
            app = create_app(address, schema=schema, migrations=migrations, clock=clock,
                             data_dir=tmp_path / "addon", archive_dir=tmp_path / "share",
                             transport=Catalogue().transport,
                             browser_fallback=False, scan_times=("23:59",))
            async with TestClient(TestServer(app)) as client:
                yield client

        yield dsn, schema, setup, clock, open_app
    finally:
        try:
            await setup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await setup.close()


def before_0046(tmp_path):
    older = tmp_path / "migrations"
    older.mkdir()
    for path in sorted(MIGRATIONS.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        if int(path.name[:4]) < 46:
            shutil.copyfile(path, older / path.name)
    return older


def point(clock, age, *, scope=METRO, watch=True, catalog=False, price=100):
    seen = datetime.combine(clock.today() - timedelta(days=age), time(3), KYIV)
    return DailyPoint(KEY, scope, DailyFacts(price=Decimal(price), old_price=Decimal(125), seen_at=seen,
                                            from_mcp=False, winner_source="watch" if watch else "catalog"),
                      watch_seen=watch, catalog_seen=catalog)


async def write(client, clock, *points):
    async with client.app[DATABASE].acquire() as connection, connection.transaction():
        result = await write_page(connection, points, retention_day=clock.today())
    assert not result.expired and not result.conflicts


async def seed(client, clock, *points):
    async with client.app[DATABASE].acquire() as connection:
        await connection.execute("""
            INSERT INTO products (chain, product_id, title, title_norm, norm_version, url, last_seen)
            VALUES ('metro', 'timescale-history', 'fixture', 'fixture', 1, 'https://example.invalid/sku', $1)
            """, clock.now())
        # Завантажуємо історичну схему без колонок із пізніших міграцій.
        await connection.executemany("""
            INSERT INTO prices (product_key, scope_id, day, price, old_price, seen_at,
                                from_mcp, winner_source, watch_seen, catalog_seen)
            VALUES ($1, $2, $3, $4, $5, $6, false, $7, $8, $9)
            """, [(p.product_key, p.scope_id, p.day, p.facts.price, p.facts.old_price, p.facts.seen_at,
                   p.facts.winner_source, p.watch_seen, p.catalog_seen) for p in points])


def expected_history(*points):
    return [{"day": p.day.isoformat(), "price": float(p.facts.price), "old_price": float(p.facts.old_price),
             "seen_at": p.facts.seen_at.isoformat(), "from_mcp": False, "winner_source": p.facts.winner_source,
             "watch_seen": p.watch_seen, "catalog_seen": p.catalog_seen, "conditional_offer": None,
             "unit_price_unit": None, "public_quantity": None, "quantity_terms": []} for p in points]


async def history(client, scope=METRO):
    data = await request(client, "GET", "/api/history", params={"product_key": KEY, "store_id": scope})
    return data["points"]


async def rows(connection):
    return [row[0] for row in await connection.fetch("""
        SELECT jsonb_build_object('archive_source', NULL) || to_jsonb(p) FROM prices p ORDER BY scope_id, day
        """)]


async def jobs(connection, schema):
    data = await connection.fetch("""
        SELECT proc_name, job_id, scheduled, (config->>'compress_after')::interval AS compress_after,
            (config->>'drop_after')::interval AS drop_after
        FROM timescaledb_information.jobs WHERE hypertable_schema = $1 AND hypertable_name = 'prices'
        """, schema)
    return {row["proc_name"]: row for row in data}


async def chunk_status(connection, schema, day):
    return await connection.fetchval("""
        SELECT c.status FROM timescaledb_information.chunks v
        JOIN _timescaledb_catalog.chunk c ON c.relid = format('%I.%I', v.chunk_schema, v.chunk_name)::regclass
        WHERE v.hypertable_schema = $1 AND v.hypertable_name = 'prices'
            AND (v.range_start AT TIME ZONE 'UTC')::date <= $2::date
            AND (v.range_end AT TIME ZONE 'UTC')::date > $2::date
        """, schema, day)


async def test_archive_replay_reopens_compressed_prices_but_not_another_hypertable(storage_case):
    from price_radar.app.archive_collector import ARCHIVE_REPLAY_SCHEMA, ArchiveReplayError
    from test_archive_collector import EXAMPLE, collect_to, complete, facts

    dsn, _, conn, _, _ = storage_case
    clock = ManualClock(datetime(2025, 1, 20, 8, tzinfo=KYIV))
    data = EXAMPLE.read_bytes()
    schema = ARCHIVE_REPLAY_SCHEMA
    # Збирач має фіксовану схему. Не використовувати і не видаляти чужу за збігу.
    await conn.execute(f'CREATE SCHEMA "{schema}"')
    try:
        before = await collect_to(dsn, clock, data, complete)
        original, = await facts(dsn, clock)
        assert before['pages'] == 1 and before['remaining'] == 0
        assert await conn.fetchval("""
            SELECT radar_ts_api.compress_chunk(format('%I.%I', chunk_schema, chunk_name)::regclass)
            FROM timescaledb_information.chunks WHERE hypertable_schema = $1 AND hypertable_name = 'prices'
            """, schema)
        clock.advance(timedelta(minutes=1))
        assert await collect_to(dsn, clock, data, complete) == before
        assert await facts(dsn, clock) == [original]

        # Та сама службова схема TimescaleDB не доводить належності тижня цінам збирача.
        await conn.execute(f"""
            CREATE TABLE {schema}.unrelated(day date NOT NULL);
            SELECT radar_ts_api.create_hypertable('{schema}.unrelated', 'day');
            INSERT INTO {schema}.unrelated VALUES ('2025-01-01')
        """)
        with pytest.raises(ArchiveReplayError, match='^archive_database_not_dedicated$'):
            await collect_to(dsn, clock, data, complete)
    finally:
        await conn.execute(f'DROP SCHEMA "{schema}" CASCADE')


async def test_concurrent_first_watch_prices_share_chunk_and_warm_writes_remain_parallel(storage_case):
    _, _, blocker, clock, open_app = storage_case
    async with open_app() as client:
        await expect_database(client, "ok")
        db = client.app[DATABASE]
        assert db.history_storage == "timescaledb"
        first = Offer(chain="metro", product_id="cold-a", title="Молоко", price=Decimal("43.25"),
                      store_id=METRO, price_scope="store", stock="in_stock", seen_at=clock.now(),
                      url="https://example.org/cold-a")
        second = replace(first, store_id=OTHER, product_id="cold-b", price=Decimal("44.30"))
        async with asyncio.TaskGroup() as tasks:
            async with blocker.transaction():
                # Запускаємо обох дописувачів до завершення створення першого тижня.
                await blocker.execute("LOCK TABLE ONLY prices IN SHARE UPDATE EXCLUSIVE MODE")
                for offer in (first, second):
                    tasks.create_task(db.record_observation(offer, clock.now()))
                async with asyncio.timeout(8):
                    while await blocker.fetchval("""
                        SELECT count(DISTINCT pid) FROM pg_locks WHERE NOT granted
                            AND relation IN ('products'::regclass, 'prices'::regclass)
                        """) < 2:
                        await asyncio.sleep(0.02)

        async with blocker.transaction(), asyncio.timeout(5):
            # На готовому тижні чужий запис незалежного товару не затримує скан.
            await blocker.execute("LOCK TABLE products IN ROW EXCLUSIVE MODE")
            await db.record_observation(replace(second, price=Decimal("42.50")), clock.now() + timedelta(minutes=5))
        saved = await blocker.fetch("SELECT product_key, scope_id, day, price FROM prices ORDER BY product_key")
        assert [tuple(row) for row in saved] == [
            (first.product_key, METRO, clock.today(), Decimal("43.25")),
            (second.product_key, OTHER, clock.today(), Decimal("42.50")),
        ]


@pytest.mark.parametrize("storage_case", ["plain", "timescale"], indirect=True)
async def test_replay_and_cleanup_keep_new_membership_on_compressed_history(storage_case):
    dsn, schema, connection, clock, open_app = storage_case
    async with open_app() as client:
        await expect_database(client, "ok")
        db = client.app[DATABASE]
        older, recent = (point(clock, age, watch=False, catalog=True) for age in (245, 244))
        await seed(client, clock, older, recent)
        if urlsplit(dsn).path == "/radar_ts_storage":
            job = (await jobs(connection, schema))["policy_compression"]
            await connection.execute(f"CALL radar_ts_api.run_job({job['job_id']})")
            assert await chunk_status(connection, schema, older.day) == 1
        await write(client, clock, older, recent)
        await patch(client, {CATALOG: 91}, confirmation={CATALOG: 91})
        await db.prune(clock.now(), PolicyRegistry(("metro",), {}), activate=True)
        shared = replace(older, watch_seen=True)
        async with connection.transaction():
            result = await write_page(connection, [shared], retention_day=clock.today())
            assert not result.expired and not result.conflicts
            # Інша транзакція ще бачить старе членство, але вже не має права видаляти точку.
            async with asyncio.timeout(5):
                assert await db.prune_history_batch(clock.now(), batch_size=1) == (0, 0)
        assert await db.prune_history_batch(clock.now(), batch_size=1) == (1, 0)
        assert await history(client) == expected_history(shared)
        assert await connection.fetchval("SELECT count(*) FROM prices") == 1


@pytest.mark.parametrize("storage_case", ["plain", "timescale"], indirect=True)
async def test_migrates_populated_prices_and_keeps_active_policies(storage_case, tmp_path):
    dsn, schema, connection, clock, open_app = storage_case
    plain = urlsplit(dsn).path == "/radar_plain_storage"
    ancient = point(clock, 730, catalog=True)
    boundary = point(clock, 119)
    recent = point(clock, 1, scope=OTHER, watch=False, catalog=True, price=99)
    async with open_app(migrations=before_0046(tmp_path)) as client:
        await expect_database(client, "ok", version=45)
        await seed(client, clock, ancient, boundary, recent)
        exact = await rows(connection)
        expected = expected_history(ancient, boundary), expected_history(recent)

    async with open_app() as client:
        await expect_database(client, "ok")
        status = await request(client, "GET", "/health")
        assert status["history_storage"] == ("postgresql" if plain else "timescaledb")
        assert status["history_storage_reason"] == ("timescaledb_not_installed" if plain else None)
        assert await rows(connection) == exact
        assert (await history(client), await history(client, OTHER)) == expected
        assert await connection.fetchval("""
            SELECT convalidated FROM pg_constraint WHERE conrelid = 'prices'::regclass AND contype = 'f'
            """)
        if plain:
            assert not await connection.fetchval("SELECT EXISTS (SELECT FROM pg_extension WHERE extname='timescaledb')")
            await client.app[DATABASE].maintain_history_storage()
            assert await rows(connection) == exact
            return

        assert await connection.fetchval("""
            SELECT time_interval FROM timescaledb_information.dimensions
            WHERE hypertable_schema = $1 AND hypertable_name = 'prices' AND column_name = 'day'
            """, schema) == timedelta(days=7)
        compression = (await jobs(connection, schema))["policy_compression"]
        assert compression["compress_after"] == timedelta(days=14) and compression["scheduled"]
        await connection.execute(f"CALL radar_ts_api.run_job({compression['job_id']})")
        assert await chunk_status(connection, schema, ancient.day) == 1  # стиснений, без rowstore-хвоста
        assert await chunk_status(connection, schema, recent.day) == 0
        assert (await history(client), await history(client, OTHER)) == expected
        assert await rows(connection) == exact

    async with open_app() as client:
        await expect_database(client, "ok")
        assert (await request(client, "GET", "/health"))["history_storage"] == "timescaledb"
        assert (await history(client), await history(client, OTHER)) == expected
        assert (await jobs(connection, schema))["policy_compression"]["job_id"] == compression["job_id"]
        await patch(client, {CATALOG: 91}, confirmation={CATALOG: 91})
        db = client.app[DATABASE]
        await db.maintain_history_storage()
        assert "policy_retention" not in await jobs(connection, schema)
        assert await history(client) == expected[0]  # watch досі безстрокове

        overwrite = replace(ancient, facts=replace(ancient.facts, price=Decimal(81),
                                                   seen_at=ancient.facts.seen_at + timedelta(hours=1)))
        await write(client, clock, overwrite)
        await connection.execute(f"CALL radar_ts_api.run_job({compression['job_id']})")
        assert await chunk_status(connection, schema, ancient.day) == 1
        assert [entry["price"] for entry in await history(client)] == [81, 100]
        assert await connection.fetchval("SELECT price FROM prices WHERE day = $1", ancient.day) == Decimal(81)

        await patch(client, {COMPRESS_AFTER: 30})
        changed = (await jobs(connection, schema))["policy_compression"]
        assert changed["compress_after"] == timedelta(days=30)
        await patch(client, {COMPRESS: False})
        assert "policy_compression" not in await jobs(connection, schema)
        assert await chunk_status(connection, schema, ancient.day) == 1

        await patch(client, {WATCH: 120}, confirmation={WATCH: 120})
        assert "policy_retention" not in await jobs(connection, schema)  # watch тільки pending
        await db.prune(clock.now(), PolicyRegistry(("metro",), {}), activate=True)
        retention = (await jobs(connection, schema))["policy_retention"]
        assert retention["drop_after"] == timedelta(days=120) and not retention["scheduled"]
        await patch(client, {CATALOG: 150})
        retention = (await jobs(connection, schema))["policy_retention"]
        assert retention["drop_after"] == timedelta(days=150) and not retention["scheduled"]
        assert await chunk_status(connection, schema, ancient.day) == 1
        # Окремий виклик планувальника виконує реальний native job без API скану.
        await db.maintain_history_storage()
        assert await chunk_status(connection, schema, ancient.day) is None
        assert len(await history(client)) == 1
        assert await connection.fetchval("SELECT count(*) FROM prices WHERE day = $1", boundary.day) == 1
        assert await history(client, OTHER) == expected[1]
        await patch(client, {WATCH: "unlimited"})
        assert "policy_retention" not in await jobs(connection, schema)


async def test_failed_conversion_rolls_back_history_and_migration(storage_case, tmp_path):
    _, schema, connection, clock, open_app = storage_case
    async with open_app(migrations=before_0046(tmp_path)) as client:
        await expect_database(client, "ok", version=45)
        original = point(clock, 10)
        await seed(client, clock, original)
        expected = expected_history(original)
        exact = await rows(connection)
    # Реальна заборона TimescaleDB: унікальний індекс без day не сумісний із чанками.
    await connection.execute("CREATE UNIQUE INDEX fixture_bad_unique ON prices (product_key, scope_id)")
    async with open_app() as client:
        await expect_database(client, "migration_failed", version=45)
        health = await request(client, "GET", "/health")
        assert health["history_storage"] is None
        assert health["history_storage_reason"].startswith("timescale_migration_failed:")
        assert not await connection.fetchval("SELECT to_regclass('history_storage') IS NOT NULL")
        assert not await connection.fetchval("SELECT EXISTS (SELECT FROM schema_migrations WHERE version=46)")
        assert not await connection.fetchval("""
            SELECT EXISTS (SELECT FROM timescaledb_information.hypertables
                           WHERE hypertable_schema = $1 AND hypertable_name = 'prices')
            """, schema)
        assert await rows(connection) == exact
    await connection.execute("DROP INDEX fixture_bad_unique")
    async with open_app() as client:
        await expect_database(client, "ok")
        assert (await request(client, "GET", "/health"))["history_storage"] == "timescaledb"
        assert await history(client) == expected


async def test_operator_explicitly_converts_pinned_plain_history(storage_case):
    dsn, schema, _, clock, open_app = storage_case
    url = urlsplit(dsn)
    # Справжній GUC лише цього підключення: не підміняємо pg_extension чи API.
    constrained = url._replace(query=urlencode([*parse_qsl(url.query), (
        "options", "-c timescaledb.enable_dml_decompression=off")])).geturl()
    async with open_app(address=constrained) as client:
        await expect_database(client, "ok")
        health = await request(client, "GET", "/health")
        assert health["history_storage_reason"] == "timescaledb_configuration_or_privileges"
        await seed(client, clock, point(clock, 45))
        expected = await history(client)
    async with open_app() as client:
        await expect_database(client, "ok")
        assert (await request(client, "GET", "/health"))["history_storage"] == "postgresql"
        assert await history(client) == expected
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "tools.timescale_convert", "--schema", schema, "--apply",
        env={**os.environ, "PRICE_RADAR_DATABASE_URL": dsn}, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    assert process.returncode == 0, (stdout + stderr).decode(errors="replace")
    async with open_app() as client:
        await expect_database(client, "ok")
        health = await request(client, "GET", "/health")
        assert health["history_storage"] == "timescaledb" and health["history_storage_reason"] is None
        assert await history(client) == expected


@pytest.mark.parametrize("storage_case", ["plain", "timescale"], indirect=True)
async def test_logical_v1_between_storage_modes(storage_case, tmp_path, sample):
    dsn, schema, _, clock, open_app = storage_case
    plain = urlsplit(dsn).path == "/radar_plain_storage"
    other = os.environ["PRICE_RADAR_TEST_TIMESCALE_DSN" if plain else "PRICE_RADAR_TEST_TIMESCALE_PLAIN_DSN"]
    share = tmp_path / "share"
    share.mkdir()
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    records, expected = four_offer_records(sample)
    legacy = {k: v for k, v in sample["archive_rows"][3].items() if k != "quantity_terms"}
    expected[legacy["product_key"], legacy["scope_id"]] = (legacy["price"], [])
    source = _archive(share, "original.jsonl.gz", [*records, legacy])
    async with open_app() as origin:
        await expect_database(origin, "ok")
        assert (await request(origin, "GET", "/health"))["history_storage"] == ("postgresql" if plain else "timescaledb")
        assert (await _import(origin, source))["prices"] == 5
        exported = await request(origin, "POST", _EXPORT)
        original = _rows(share, exported["file"])[1:]
        assert {(r["product_key"], r["scope_id"]): (r["price"], r["quantity_terms"])
                for r in original if r["type"] == "price"} == expected
        assert all(not {"delivery", "seller_contact", "stock"}.intersection(r) for r in original)

    cleanup = await asyncpg.connect(other)
    try:
        async with open_app(address=other) as target:
            await expect_database(target, "ok")
            mode = (await request(target, "GET", "/health"))["history_storage"]
            assert mode == ("timescaledb" if plain else "postgresql")
            for written, skipped in ((4, 0), (0, 4)):
                result = await _import(target, exported["file"])
                assert (result["products"], result["prices"], result["skipped"], result["errors"]) == (
                    written, 5, skipped, [],
                )
                restored = await request(target, "POST", _EXPORT)
                assert _rows(share, restored["file"])[1:] == original
    finally:
        try:
            await cleanup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        finally:
            await cleanup.close()
