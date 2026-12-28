import asyncio
import shutil
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

import asyncpg
import pytest

from tools.timescale_convert import ConversionUnavailable, convert_plain

MIGRATIONS = Path(__file__).resolve().parents[2] / "price_radar/app/migrations"


async def health(client):
    async with client.get("/health") as response:
        assert response.status == 200
        return await response.json()


async def expect_database(client, state, *, version=None):
    # На чистій БД кожна міграція фіксується окремо. Обмежуємо час без прогресу.
    applied = 0
    async with asyncio.timeout(3) as deadline:
        while (result := await health(client))["database"] != state:
            if result["schema_version"] > applied:
                applied = result["schema_version"]
                deadline.reschedule(asyncio.get_running_loop().time() + 3)
            await asyncio.sleep(0.01)
    assert isinstance(result["api_version"], int)
    if version is not None:
        assert result["schema_version"] == version
    return result


async def expect_unavailable(client, path, *, method="GET"):
    async with client.request(method, path) as response:
        assert response.status == 503
        assert await response.json() == {"error": "database_unavailable"}


class DatabaseProxy:
    """Розриває наявні й відхиляє нові TCP-з'єднання за вимогою."""

    def __init__(self, dsn):
        self.target = urlsplit(dsn)
        self.connections = set()
        self.available = False

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.forward, "127.0.0.1", 0)
        host = self.server.sockets[0].getsockname()
        credentials = self.target.netloc.rpartition("@")[0]
        authority = f"{credentials + '@' if credentials else ''}{host[0]}:{host[1]}"
        self.dsn = urlunsplit(self.target._replace(netloc=authority))
        return self

    async def __aexit__(self, *exc):
        self.server.close()
        await self.disconnect()
        await self.server.wait_closed()

    async def disconnect(self):
        self.available = False
        connections = tuple(self.connections)
        for writer in connections:
            writer.transport.abort()
        await asyncio.gather(*(writer.wait_closed() for writer in connections), return_exceptions=True)

    async def forward(self, reader, writer):
        self.connections.add(writer)
        upstream = None
        try:
            if not self.available:
                return
            reader_upstream, upstream = await asyncio.open_connection(
                self.target.hostname, self.target.port or 5432,
            )
            self.connections.add(upstream)
            if not self.available:
                return

            async def copy(source, destination):
                while data := await source.read(65536):
                    destination.write(data)
                    await destination.drain()

            tasks = (asyncio.create_task(copy(reader, upstream)),
                     asyncio.create_task(copy(reader_upstream, writer)))
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            for connection in (writer, upstream):
                if connection is not None:
                    connection.close()
                    self.connections.discard(connection)


async def test_first_start_migrates_empty_storage(open_client, postgres_dsn):
    client = await open_client(postgres_dsn)
    latest = max(int(path.name[:4]) for path in MIGRATIONS.glob("*.sql"))
    await expect_database(client, "ok", version=latest)
    async with client.get("/api/watchlist") as response:
        assert response.status == 200
        assert await response.json() == []


async def test_two_instances_migrate_concurrently(open_client, postgres_dsn):
    clients = await asyncio.gather(open_client(postgres_dsn), open_client(postgres_dsn))
    first, second = await asyncio.gather(*(expect_database(client, "ok") for client in clients))
    assert first["schema_version"] == second["schema_version"] > 0


async def test_starts_before_database_and_reconnects(open_client, postgres_dsn, clock, caplog):
    async with DatabaseProxy(postgres_dsn) as proxy:
        client = await open_client(proxy.dsn)
        async with asyncio.timeout(3):
            while "PostgreSQL недоступний" not in caplog.text:
                await asyncio.sleep(0.01)
        await expect_database(client, "unavailable", version=0)
        await expect_unavailable(client, "/api/watchlist")
        async with client.get("/api/chains") as response:
            assert response.status == 200
        proxy.available = True
        clock.advance(timedelta(seconds=5))
        await expect_database(client, "ok")


async def test_scan_rejected_when_connection_is_lost(open_client, postgres_dsn, clock):
    async with DatabaseProxy(postgres_dsn) as proxy:
        proxy.available = True
        client = await open_client(proxy.dsn)
        await expect_database(client, "ok")
        await proxy.disconnect()
        await expect_unavailable(client, "/api/scan", method="POST")
        await expect_database(client, "unavailable")
        proxy.available = True
        clock.advance(timedelta(seconds=5))
        await expect_database(client, "ok")


@pytest.mark.parametrize("dsn", ["", "postgresql://radar:synthetic-secret@[invalid/"])
async def test_empty_or_malformed_dsn_never_leaks_password(open_client, caplog, dsn):
    client = await open_client(dsn)
    async with asyncio.timeout(3):
        while "database_url" not in caplog.text:
            await asyncio.sleep(0.01)
    result = await expect_database(client, "unavailable", version=0)
    await expect_unavailable(client, "/api/watchlist")
    assert "synthetic-secret" not in caplog.text
    assert "synthetic-secret" not in repr(result)


async def test_connection_failure_does_not_disclose_password(open_client, postgres_dsn, caplog):
    async with DatabaseProxy(postgres_dsn) as proxy:
        target = urlsplit(proxy.dsn)
        dsn = urlunsplit(target._replace(netloc=f"radar:synthetic-secret@{target.netloc.rsplit('@', 1)[-1]}"))
        client = await open_client(dsn)
        async with asyncio.timeout(3):
            while "PostgreSQL недоступний" not in caplog.text:
                await asyncio.sleep(0.01)
        assert "synthetic-secret" not in repr(await health(client))
        assert "synthetic-secret" not in caplog.text


async def test_old_postgresql_stops_before_migrations(open_client, old_postgres_dsn, schema, caplog):
    client = await open_client(old_postgres_dsn)
    await expect_database(client, "version_unsupported", version=0)
    await expect_unavailable(client, "/api/watchlist")
    await expect_unavailable(client, "/api/scan", method="POST")
    assert "PostgreSQL 17" in caplog.text
    connection = await asyncpg.connect(old_postgres_dsn)
    try:
        assert await connection.fetchval("SELECT to_regnamespace($1)", schema) is None
    finally:
        await connection.close()


async def test_conversion_refuses_old_postgresql_before_accessing_history(old_postgres_dsn, schema):
    with pytest.raises(ConversionUnavailable, match="PostgreSQL 17"):
        await convert_plain(old_postgres_dsn, schema)


async def test_missing_create_privilege(open_client, postgres_dsn, caplog):
    # Робочий користувач і база CI мають права адміністратора тільки для підготовки сценарію.
    name = f"radar_role_{uuid4().hex}"
    admin = await asyncpg.connect(postgres_dsn)
    database = await admin.fetchval("SELECT current_database()")
    identifier = '"' + database.replace('"', '""') + '"'
    await admin.execute(f'''CREATE ROLE "{name}";
        GRANT CONNECT ON DATABASE {identifier} TO "{name}"''')
    try:
        # SET ROLE перед першим SQL, щоб не залежати від pg_hba.conf і пароля тестової БД.
        target = urlsplit(postgres_dsn)
        query = urlencode([*parse_qsl(target.query), ("role", name)])
        client = await open_client(urlunsplit(target._replace(query=query)))
        await expect_database(client, "migration_failed", version=0)
        await expect_unavailable(client, "/api/watchlist")
        assert "міграці" in caplog.text.lower()
        await client.close()
    finally:
        await admin.execute(f'DROP OWNED BY "{name}"; DROP ROLE "{name}"')
        await admin.close()


@pytest.fixture
def migration_dir(tmp_path):
    versions = []
    for path in MIGRATIONS.glob("*.sql"):
        shutil.copy(path, tmp_path)
        versions.append(int(path.name[:4]))
    return tmp_path, max(versions)


async def test_failed_migration_rolls_back_entire_file(open_client, postgres_dsn, migration_dir):
    directory, latest = migration_dir
    (directory / f"{latest + 1:04}_probe.sql").write_text("CREATE TABLE previous_step (id int);")
    migration = directory / f"{latest + 2:04}_probe.sql"
    migration.write_text("CREATE TABLE rollback_probe (id int); SELECT 1 / 0;")
    client = await open_client(postgres_dsn, migrations=directory)
    await expect_database(client, "migration_failed", version=latest + 1)
    await expect_unavailable(client, "/api/scan", method="POST")
    await client.close()

    # Створення тієї самої таблиці пройде лише якщо невдала міграція відкочена.
    migration.write_text("CREATE TABLE rollback_probe (id int);")
    recovered = await open_client(postgres_dsn, migrations=directory)
    await expect_database(recovered, "ok", version=latest + 2)


async def test_newer_schema_prevents_writes_and_scan(open_client, postgres_dsn, migration_dir):
    directory, latest = migration_dir
    migration = directory / f"{latest + 1:04}_new.sql"
    migration.write_text("INSERT INTO settings VALUES ('retained', 'true');")
    newer = await open_client(postgres_dsn, migrations=directory)
    await expect_database(newer, "ok", version=latest + 1)
    await newer.close()

    migration.unlink()
    older = await open_client(postgres_dsn, migrations=directory)
    await expect_database(older, "schema_newer", version=latest + 1)
    await expect_unavailable(older, "/api/scan", method="POST")
    await expect_unavailable(older, "/api/watchlist")
    await older.close()

    migration.write_text("SELECT 1;")
    (directory / f"{latest + 2:04}_verify.sql").write_text("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT FROM settings WHERE key = 'retained' AND value = 'true') THEN
            RAISE EXCEPTION 'Налаштування не збережене';
          END IF;
        END $$;
    """)
    recovered = await open_client(postgres_dsn, migrations=directory)
    await expect_database(recovered, "ok", version=latest + 2)
