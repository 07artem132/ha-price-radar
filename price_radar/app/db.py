"""Пул PostgreSQL, стан готовності й міграції Цінового радара."""

import asyncio
import json
import logging
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from .clock import Clock

LOGGER = logging.getLogger(__name__)
MIGRATIONS = Path(__file__).with_name("migrations")
CONNECT_TIMEOUT = 5
COMMAND_TIMEOUT = 15
ACQUIRE_TIMEOUT = 3
CONNECTION_ERRORS = (OSError, TimeoutError, asyncpg.PostgresConnectionError,
                     asyncpg.CannotConnectNowError, asyncpg.InvalidAuthorizationSpecificationError)


async def _configure_connection(connection: asyncpg.Connection) -> None:
    await connection.set_type_codec(
        "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads,
    )


class Database:
    def __init__(
        self, dsn: str, clock: Clock, *, schema: str = "price_radar", migrations: Path = MIGRATIONS,
    ) -> None:
        self._dsn = dsn
        self._clock = clock
        self._schema = schema
        self._quoted_schema = '"' + schema.replace('"', '""') + '"'
        self._migrations = sorted(migrations.glob("[0-9][0-9][0-9][0-9]_*.sql"))
        if not self._migrations or any(
            int(path.name[:4]) != version for version, path in enumerate(self._migrations, 1)
        ):
            raise ValueError("Міграції PostgreSQL мають утворювати послідовність від 0001")
        self._reconnect = asyncio.Event()
        self._pool: asyncpg.Pool | None = None
        self.state = "unavailable"
        self.schema_version = 0

    async def _migrate(self, pool: asyncpg.Pool) -> bool:
        async with pool.acquire(timeout=ACQUIRE_TIMEOUT) as connection:
            if connection.get_server_version().major < 14:
                self.state = "version_unsupported"
                LOGGER.warning("Ціновий радар потребує PostgreSQL 14 або новішого.")
                return False

            for version, path in enumerate(self._migrations, 1):
                async with connection.transaction():
                    await connection.execute("SELECT pg_advisory_xact_lock(hashtext($1))", self._schema)
                    if await connection.fetchval("SELECT to_regclass('schema_migrations')"):
                        applied = await connection.fetchval("SELECT COALESCE(max(version), 0) FROM schema_migrations")
                    else:
                        applied = 0
                    self.schema_version = applied
                    if applied > len(self._migrations):
                        self.state = "schema_newer"
                        LOGGER.warning("Схема PostgreSQL новіша за версію Цінового радара.")
                        return False
                    if applied == len(self._migrations):
                        break
                    if applied >= version:
                        continue
                    if version == 1:
                        await connection.execute(f"CREATE SCHEMA IF NOT EXISTS {self._quoted_schema}")
                    await connection.execute(path.read_text(encoding="utf-8"))
                    await connection.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES ($1, $2)",
                        version, self._clock.now(),
                    )
                self.schema_version = version
        return True

    async def _connect(self) -> None:
        try:
            if urlsplit(self._dsn).scheme not in ("postgresql", "postgres"):
                raise ValueError
            self._pool = await asyncpg.create_pool(
                self._dsn, min_size=1, max_size=4, timeout=CONNECT_TIMEOUT,
                command_timeout=COMMAND_TIMEOUT, init=_configure_connection,
                server_settings={"search_path": self._quoted_schema},
            )
        except (ValueError, asyncpg.InterfaceError, asyncpg.PostgresError, OSError, TimeoutError):
            # Повідомлення драйвера може містити адресу або пароль.
            LOGGER.warning("PostgreSQL недоступний. Перевірте database_url в опціях add-on'а.")
            self.state = "unavailable"
            return

        try:
            if await self._migrate(self._pool):
                self.state = "ok"
        except CONNECTION_ERRORS:
            self._mark_unavailable()
        except (asyncpg.PostgresError, UnicodeError):
            self.state = "migration_failed"
            LOGGER.warning("Не вдалося застосувати міграцію PostgreSQL. Перевірте права ролі та схему.")

    def _mark_unavailable(self) -> None:
        self.state = "unavailable"
        self._reconnect.set()
        LOGGER.warning("PostgreSQL недоступний. Перевірте з'єднання з базою даних.")

    def _close_pool(self) -> None:
        if self._pool is not None:
            self._pool.terminate()
            self._pool = None

    async def run(self) -> None:
        """Утримує пул і відновлює підключення незалежно від HTTP-запитів."""
        delay = 5
        try:
            while True:
                self._reconnect.clear()
                await self._connect()
                if self.state == "ok":
                    delay = 5
                    await self._reconnect.wait()
                self._close_pool()
                await self._clock.sleep(delay)
                delay = min(2 * delay, 60)
        finally:
            self._close_pool()

    async def check_ready(self) -> bool:
        """Перевіряє живе з'єднання, зокрема перед запуском скану."""
        if self.state != "ok":
            return False
        pool = self._pool
        try:
            async with pool.acquire(timeout=ACQUIRE_TIMEOUT) as connection:
                await connection.execute("SELECT 1", timeout=ACQUIRE_TIMEOUT)
        except (*CONNECTION_ERRORS, asyncpg.InterfaceError):
            if pool is self._pool and self.state == "ok":
                self._mark_unavailable()
            return False
        return pool is self._pool and self.state == "ok"
