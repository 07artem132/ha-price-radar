"""S1: той самий застосунок на plain PostgreSQL і справжній TimescaleDB."""

import asyncio
import json
import os
import shutil
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from urllib.parse import parse_qsl, urlencode, urlsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.analysis import evaluate
from price_radar.app.clock import KYIV, ManualClock
from price_radar.app.db import MIGRATIONS
from price_radar.app.history.contract import DailyFacts, DailyPoint
from price_radar.app.history.storage import write_page
from price_radar.app.online.service import _save_offer
from price_radar.app.online.sources import OnlineObservation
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


@asynccontextmanager
async def isolated_storage(dsn, schema, *, plain):
    parsed = urlsplit(dsn)
    assert parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    assert parsed.username == "radar_ts_test"
    assert parsed.path == ("/radar_plain_storage" if plain else "/radar_ts_storage")
    # libpq-параметри в query можуть перевизначити адресу й роль з URL.
    assert not {"host", "hostaddr", "port", "user", "dbname", "database", "service"}.intersection(
        key for key, _ in parse_qsl(parsed.query, keep_blank_values=True)
    )
    setup = await asyncpg.connect(dsn, server_settings={"search_path": f'"{schema}"'})
    try:
        major = setup.get_server_version().major
        assert (major >= 17 if plain else major == 18)
        assert not await setup.fetchval("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        if not plain:
            assert int(await setup.fetchval("SHOW timescaledb.max_background_workers")) >= 3
        installed = await setup.fetchrow("""
            SELECT extversion, nspname FROM pg_extension JOIN pg_namespace ON extnamespace = pg_namespace.oid
            WHERE extname = 'timescaledb'
            """)
        assert (tuple(installed) if installed else None) == (None if plain else ("2.31.0", "radar_ts_api"))
        assert not await setup.fetchval("SELECT EXISTS (SELECT FROM pg_extension WHERE extname = 'timescaledb_toolkit')")
        try:
            yield setup
        finally:
            await setup.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
    finally:
        await setup.close()


@pytest_asyncio.fixture
async def storage_case(request, socket_enabled, tmp_path):
    enabled = os.environ.get("PRICE_RADAR_TEST_TIMESCALE_DSN")
    plain = os.environ.get("PRICE_RADAR_TEST_TIMESCALE_PLAIN_DSN")
    if not enabled and not plain and os.environ.get("PRICE_RADAR_TEST_TIMESCALE_REQUIRED") != "1":
        pytest.skip("Потрібні дві ізольовані бази з tools/timescale-test-bootstrap.sql.")
    assert plain and enabled, "Задайте обидві тестові адреси"
    use_plain = getattr(request, "param", None) == "plain"
    dsn = plain if use_plain else enabled
    schema = f"radar_ts_test_{uuid4().hex}"
    clock = ManualClock(datetime.combine(datetime.now(KYIV).date(), time(9), KYIV))

    @asynccontextmanager
    async def open_app(*, migrations=MIGRATIONS, address=dsn):
        app = create_app(address, schema=schema, migrations=migrations, clock=clock,
                         data_dir=tmp_path / ("plain" if address == plain else "timescale"),
                         archive_dir=tmp_path / "share", transport=Catalogue().transport, reference_sources=(),
                         browser_fallback=False, scan_times=("23:59",))
        async with TestClient(TestServer(app)) as client:
            yield client

    async with isolated_storage(dsn, schema, plain=use_plain) as setup:
        yield dsn, schema, setup, clock, open_app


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


def archive_key(row):
    return row["product_key"], row["scope_id"], row["day"]


def logical_rows(rows):
    # SQL-порядок текстових ключів може залежати від collation незалежних кластерів.
    return rows[0], sorted(json.dumps(row, sort_keys=True) for row in rows[1:])


async def configure_archive_scope(connection, clock, own):
    await connection.execute("""
        INSERT INTO stores (chain, store_id, name, address, lat, lon, pickup_mode, refreshed_at)
        VALUES ('silpo', $1, 'Синтетичний магазин', 'Тестова адреса', 0, 0, 'shelf', $2)
        """, own["scope_id"], clock.now())
    await connection.execute("""
        INSERT INTO store_selection (chain, store_id, manual, selected_at) VALUES ('silpo', $1, true, $2)
        """, own["scope_id"], clock.now())
    await connection.execute("""
        INSERT INTO settings (key, value) VALUES ('policy.package_history_enabled', 'true')
        ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value
        """)


async def archive_queries(client, clock, card, own, expected, references):
    db = client.app[DATABASE]
    local = (own["product_key"], own["scope_id"])
    scoped = {}
    for (key, scope, day), row in sorted(expected.items()):
        scoped.setdefault((key, scope), []).append({
            "day": date.fromisoformat(day),
            "price": Decimal(row["price"]),
            "old_price": Decimal(row["old_price"]) if row["old_price"] is not None else None,
        })
    # Неможлива пара «локальний SKU/онлайн» або «онлайн SKU/магазин» не має історії.
    scopes = set(scoped) | {(local[0], "*")} | {(key, local[1]) for key, scope in scoped if scope == "*"}
    assert await db.history_batch(scopes, clock.today(), None) == scoped
    public = await db.history_batch(scopes, clock.today(), None, public_as_of=clock.now())
    assert public == {key: series for key, series in scoped.items() if not key[1].startswith("legacy-")}
    for key, scope in scoped:
        if scope == "*":
            async with db.iter_history(key, scope, clock.today(), None, include_facts=True) as rows:
                row, = [row async for row in rows]
            assert row["quantity_terms"] == expected[key, scope, own["day"]]["quantity_terms"]

    offer = Offer(card["chain"], own["scope_id"], "store", card["product_id"], card["title"], Decimal("80.00"),
                  "https://example.invalid/milk", "in_stock", clock.now())
    verdict = evaluate(offer, public[local], today=clock.today())
    assert (verdict.verdict, verdict.history_days, verdict.ref_price, verdict.real_pct) == (
        "great", 15, Decimal("100.00"), Decimal("20.00"),
    )
    graph = await request(client, "GET", "/api/history",
                          params={"product_key": local[0], "store_id": local[1], "days": "all"})
    assert [(r["day"], Decimal(str(r["price"]))) for r in graph["points"]] == [
        (row["day"].isoformat(), row["price"]) for row in scoped[local]
    ]
    last = graph["points"][-1]
    assert (last["seen_at"], last["conditional_offer"], last["public_quantity"], last["package"]["size_value"]) == (
        own["seen_at"], own["conditional_offer"], own["public_quantity"], 900,
    )
    assert {(r["source"], r["chain"], r["source_scope"], r["price_kind"]): r["points"]
            for r in graph.pop("reference")} == {
        (r["source"], r["chain"], r["source_scope"], r["price_kind"]): [{
            "day": r["day"], "price": float(r["price"]), "old_price": None, "promo": r["promo"],
        }] for r in references
    }
    return graph, verdict


async def record_online_variant(client, clock, observation):
    async with client.app[DATABASE].acquire() as conn, conn.transaction():
        point, rejected = await _save_offer(conn, ["synthetic"], observation)
        assert point is not None and rejected is None
        result = await write_page(conn, [point], retention_day=clock.today())
        assert not result.expired and not result.conflicts
        # Той самий ключ не має прийняти зміну стану та комплектності як нову ціну.
        changed = replace(observation, condition="new", complete=True, price_kop=1,
                          observed_at=observation.observed_at + timedelta(seconds=1))
        assert await _save_offer(conn, ["synthetic"], changed) == (None, "identity_conflict")
        assert await conn.fetchval("""
            SELECT quarantined AND identity->>'condition' = 'used' AND identity->'complete' = 'false'::jsonb
            FROM online_observations WHERE product_key = $1
            """, observation.product_key)


async def archive_concurrent_writes(client, clock, share, header, own, original):
    db = client.app[DATABASE]
    before = {archive_key(row): row for row in original if row.get("type") == "price"}
    # Два локальні шляхи пишуть через справжній D2 під час імпорту.
    scope = "concurrent"
    incoming = {**own, "scope_id": scope, "watch_seen": False, "package": {**own["package"], "store_id": scope}}
    seen = datetime.fromisoformat(incoming["seen_at"])
    scan = DailyPoint(own["product_key"], scope, DailyFacts(
        price=Decimal("92.00"), old_price=None, seen_at=seen + timedelta(hours=1), from_mcp=True,
        winner_source="watch"), True, False)
    catalog = DailyPoint(own["product_key"], scope, DailyFacts(
        price=Decimal("95.00"), old_price=None, seen_at=seen - timedelta(microseconds=1), from_mcp=False,
        winner_source="catalog"), False, True)
    filename = _archive(share, "concurrent.jsonl.gz", [header, incoming])
    catalog_started = asyncio.get_running_loop().create_future()

    async def collect_catalog():
        async with db.acquire() as conn, conn.transaction():
            catalog_started.set_result(conn.get_server_pid())
            await write_page(conn, [catalog], retention_day=clock.today())

    async with asyncio.TaskGroup() as tasks:
        async with db.acquire() as conn, conn.transaction():
            await conn.fetchval("SELECT product_key FROM products WHERE product_key=$1 FOR UPDATE", scan.product_key)
            await write_page(conn, [scan], retention_day=clock.today())
            pending = tasks.create_task(_import(client, filename))
            tasks.create_task(collect_catalog())
            async with asyncio.timeout(5):
                catalog_pid = await catalog_started
                observer_pid = conn.get_server_pid()
                async with db.acquire() as observer:
                    while not await observer.fetchval("""
                        SELECT cardinality(pg_blocking_pids($1)) > 0 AND EXISTS (
                            SELECT FROM pg_stat_activity WHERE pid <> $1
                            AND pg_blocking_pids(pid) && ARRAY[$1, $2::int]
                        )
                        """, catalog_pid, observer_pid):
                        if pending.done():
                            pytest.fail("Імпорт не дочекався місцевої транзакції")
                        await asyncio.sleep(0.01)
            snapshot = await request(client, "POST", _EXPORT)
            assert _rows(share, snapshot["file"]) == original
            await _import(client, filename, 409)
    assert pending.result() == {"kind": "archive", "products": 0, "prices": 1, "reference": 0,
                                "skipped": 0, "errors": []}
    output = await request(client, "POST", _EXPORT)
    merged = {**incoming, "watch_seen": True, "quantity_terms": []}
    assert {archive_key(row): row for row in _rows(share, output["file"]) if row.get("type") == "price"} == {
        **before, archive_key(merged): merged,
    }

    conflict = await _import(client, _archive(share, "conflict.jsonl.gz", [header, {**incoming, "old_price": "129.00"}]))
    assert (conflict["prices"], conflict["errors"]) == (0, [{"line": 2, "reason": "conflicting_daily_point"}])
    # Новіша публічна точка зі звичайного скану перемагає наступний повтор архіву.
    later = replace(scan, facts=replace(scan.facts, from_mcp=False))
    await write(client, clock, later)
    assert (await _import(client, filename))["errors"] == []
    output = await request(client, "POST", _EXPORT)
    last, = [r for r in _rows(share, output["file"]) if r.get("scope_id") == scope]
    assert last == {**merged, "seen_at": later.facts.seen_at.isoformat(), "price": "92.00", "old_price": None,
                    "conditional_offer": None, "unit_price_unit": None, "package": None, "public_quantity": None,
                    "winner_source": "watch"}


async def archive_retention_orders(client, clock, share, header, own):
    db = client.app[DATABASE]
    for short in ("watch", "catalog"):
        async with db.acquire() as conn:
            await conn.executemany("""
                INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT (key) DO UPDATE SET value=EXCLUDED.value
                """, [(f"policy.{WATCH}", 90 if short == "watch" else 365),
                      (f"policy.{CATALOG}", 91 if short == "catalog" else 365)])
        seen = clock.now() - timedelta(days=120)
        scope = f"retained-{short}"
        long = DailyPoint(own["product_key"], scope, DailyFacts(
            price=Decimal("100.00"), old_price=None, seen_at=seen, from_mcp=short == "catalog",
            winner_source="catalog" if short == "watch" else "watch"), short == "catalog", short == "watch")
        await write(client, clock, long)
        incoming = {**own, "scope_id": scope, "day": str(long.day), "seen_at": seen.isoformat(),
                    "watch_seen": short == "watch", "catalog_seen": short == "catalog", "winner_source": short,
                    "from_mcp": short == "watch",
                    "package": None if short == "watch" else {**own["package"], "store_id": scope}}
        filename = _archive(share, f"{scope}.jsonl.gz", [header, incoming, {**incoming, "scope_id": f"expired-{short}",
                            "package": None}])
        for _ in range(2):
            result = await _import(client, filename)
            assert (result["prices"], result["skipped"], result["errors"]) == (1, 1, [])
        async with db.iter_history(long.product_key, scope, clock.today(), None, include_facts=True) as rows:
            row, = [row async for row in rows]
        assert (row["watch_seen"], row["catalog_seen"], row["from_mcp"], row["winner_source"], row["price"]) == (
            True, True, False, "catalog", Decimal("100.00" if short == "watch" else "105.25"),
        )
        async with db.acquire() as conn:
            assert not await conn.fetchval("SELECT EXISTS (SELECT FROM prices WHERE scope_id = $1)", f"expired-{short}")


@pytest.mark.parametrize("storage_case", ["plain", "timescale"], indirect=True)
async def test_logical_v1_between_storage_modes(storage_case, tmp_path, sample):
    dsn, schema, source_connection, clock, open_app = storage_case
    plain = urlsplit(dsn).path == "/radar_plain_storage"
    other = os.environ["PRICE_RADAR_TEST_TIMESCALE_DSN" if plain else "PRICE_RADAR_TEST_TIMESCALE_PLAIN_DSN"]
    share = tmp_path / "share"
    share.mkdir()
    clock.advance(datetime.fromisoformat("2026-12-20T08:00:00+00:00") - clock.now())
    header, card, own, neighbor, reference = sample["archive_rows"]
    records, _ = four_offer_records(sample)
    records[1] = {**card, "url": "https://example.invalid/milk?token=private-card-url",
                  "provider_data": {"private-provider-data": True}}
    records[2] = {**own, "promo_until": "2026-12-31", "promotion_ends_at": "2026-12-31T21:00:00+00:00"}
    # Ціну нового варіанта пише локальний збір, не імпорт із синтетичними полями стану.
    seller, listing, variant = sample["online_keys"][2]["ids"]
    observation = OnlineObservation(
        source="market", seller_id=seller, listing_id=listing, variant_id=variant, title=card["title"],
        url="https://example.invalid/variant?session=private-variant-url", price_kop=10990,
        availability="in_stock", observed_at=datetime.fromisoformat(own["seen_at"]),
        condition="used", complete=False, stock_qty=7, valid_until=datetime.fromisoformat(own["seen_at"]) + timedelta(hours=1),
    )
    variant_row = {**own, "product_key": f"market:{sample['online_keys'][2]['product_id']}", "scope_id": "*",
                   "watch_seen": False, "price": "109.90", "old_price": None, "conditional_offer": None,
                   "unit_price_unit": None, "public_quantity": None, "package": None, "quantity_terms": []}
    baseline = []
    for age in range(10, 24):
        seen = clock.now() - timedelta(days=age)
        baseline.append({**own, "day": str(seen.astimezone(KYIV).date()), "seen_at": seen.isoformat(),
                         "price": "100.00", "old_price": None, "package": None, "conditional_offer": None,
                         "public_quantity": None, "watch_seen": False})
    legacy = {k: v for k, v in neighbor.items() if k not in {"watch_seen", "catalog_seen", "from_mcp",
                                                             "winner_source", "package"}}
    legacy_rows = [{**legacy, "scope_id": "legacy-default"},
                   {**legacy, "scope_id": "legacy-catalog", "watch_seen": False},
                   {**legacy, "scope_id": "legacy-watch", "watch_seen": True},
                   {**legacy, "scope_id": "legacy-explicit-catalog", "catalog_seen": True}]
    records.extend([*baseline, neighbor, *legacy_rows])
    expected = {}
    for row in (*records, variant_row):
        if row.get("type") != "price":
            continue
        point_row = {k: v for k, v in row.items()
                     if k not in {"delivery", "seller_contact", "stock", "promo_until", "promotion_ends_at"}}
        point_row.setdefault("quantity_terms", [])
        if row in legacy_rows:
            watched = row.get("watch_seen", True)
            point_row.update(watch_seen=watched, catalog_seen=row.get("catalog_seen", not watched),
                            from_mcp=True, winner_source="unknown", package=None)
        expected[archive_key(row)] = point_row
    assert {(key, scope) for key, scope, _ in expected if scope == "*"} == {
        (f"market:{record['product_id']}", "*") for record in sample["online_keys"][:4]
    }
    references = [reference, {**reference, "source_scope": "city:lviv", "price": "1.10", "region": "Львів"}]
    source = _archive(share, "original.jsonl.gz", records)
    ref_source = _archive(share, "reference.jsonl.gz", [header, *references])
    async with open_app() as origin:
        health = await expect_database(origin, "ok")
        assert health["history_storage"] == ("postgresql" if plain else "timescaledb")
        await configure_archive_scope(source_connection, clock, own)
        assert await _import(origin, source) == {"kind": "archive", "products": 4, "prices": len(expected) - 1,
                                                 "reference": 0, "skipped": 0, "errors": []}
        await record_online_variant(origin, clock, observation)
        before = await archive_queries(origin, clock, card, own, expected, [])
        assert await _import(origin, ref_source) == {"kind": "archive", "products": 0, "prices": 0,
                                                     "reference": 2, "skipped": 0, "errors": []}
        await source_connection.execute("""
            INSERT INTO chain_accounts (chain, state, label, secret)
            VALUES ('silpo', 'connected', 'private-account-label', $1)
            """, b"private-account-secret")
        await source_connection.execute("""
            INSERT INTO personal_offers (chain, product_key, kind, price, auto_applied, conditions, fetched_at)
            VALUES ('silpo', $1, 'personal', 1.00, false, 'private-personal-offer', $2)
            """, own["product_key"], clock.now())
        assert await archive_queries(origin, clock, card, own, expected, references) == before
        exported = await request(origin, "POST", _EXPORT)
        original = _rows(share, exported["file"])
        assert original[0] == {**header, "schema_version": health["schema_version"]}
        assert (exported["products"], exported["prices"], exported["reference"]) == (5, len(expected), 2)
        assert {archive_key(row): row for row in original if row.get("type") == "price"} == expected
        wire = json.dumps(original)
        assert "private-" not in wire and "not-for-archive" not in wire
        assert all(not {"delivery", "seller_contact", "stock", "stock_qty", "provider_data", "secret",
                        "condition", "complete", "valid_until"}.intersection(r) for r in original)
        cards = {row["product_key"]: row for row in original if row.get("type") == "product"}
        assert cards[card["product_key"]]["url"] == "https://example.invalid/milk"
        assert cards[variant_row["product_key"]]["url"] == "https://example.invalid/variant"
        assert cards[card["product_key"]]["size_value"] == "850.000"
        ref_rows = {row["source_scope"]: row for row in original if row.get("type") == "reference"}
        for row in references:
            restored = ref_rows[row["source_scope"]]
            assert {key: restored[key] for key in row} == row
            assert not {"revision", "release_id"}.intersection(restored)

    canonical = logical_rows(original)
    async with isolated_storage(other, schema, plain=not plain) as connection:
        async with open_app(address=other) as target:
            target_health = await expect_database(target, "ok", version=health["schema_version"])
            assert target_health["history_storage"] == ("timescaledb" if plain else "postgresql")
            await configure_archive_scope(connection, clock, own)
            for products, written_refs, skipped in ((5, 2, 0), (0, 0, 7)):
                assert await _import(target, exported["file"]) == {
                    "kind": "archive", "products": products, "prices": len(expected), "reference": written_refs,
                    "skipped": skipped, "errors": [],
                }
                assert await archive_queries(target, clock, card, own, expected, references) == before
                restored = await request(target, "POST", _EXPORT)
                assert logical_rows(_rows(share, restored["file"])) == canonical
            for table in ("offers", "online_observations", "chain_accounts", "personal_offers"):
                assert not await connection.fetchval(f"SELECT EXISTS (SELECT FROM {table})")
        async with open_app(address=other) as target:
            await expect_database(target, "ok", version=health["schema_version"])
            assert await archive_queries(target, clock, card, own, expected, references) == before
            restored = await request(target, "POST", _EXPORT)
            assert logical_rows(_rows(share, restored["file"])) == canonical
            await archive_concurrent_writes(target, clock, share, header, own, _rows(share, restored["file"]))
            await archive_retention_orders(target, clock, share, header, own)
