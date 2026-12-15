"""Пул PostgreSQL, стан готовності й міграції Цінового радара."""

import asyncio
import json
import logging
from collections.abc import Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import asyncpg

from .clock import Clock
from .http import HostPause
from .providers.base import Store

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


class DatabaseUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class StoreSelection:
    store_id: str
    manual: bool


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

    @asynccontextmanager
    async def _connection(self):
        pool = self._pool
        if self.state != "ok":
            raise DatabaseUnavailable
        try:
            async with pool.acquire(timeout=ACQUIRE_TIMEOUT) as connection:
                yield connection
        except (*CONNECTION_ERRORS, asyncpg.InterfaceError) as exc:
            if pool is self._pool and self.state == "ok":
                self._mark_unavailable()
            raise DatabaseUnavailable from exc

    async def discovery_settings(self) -> dict:
        async with self._connection() as connection:
            return await connection.fetchval("SELECT value FROM settings WHERE key = 'discovery'") or {}

    async def catalog_refreshed_at(self, catalog: str) -> datetime | None:
        async with self._connection() as connection:
            return await connection.fetchval(
                "SELECT refreshed_at FROM store_catalogs WHERE catalog = $1", catalog,
            )

    async def refresh_catalog(self, catalog: str, chains: list[str], stores: Sequence[Store], now: datetime) -> None:
        async with self._connection() as connection, connection.transaction():
            # Магазини, що зникли, лишаються в БД разом з їхніми ціновими областями.
            await connection.execute("""
                UPDATE stores SET gone_at = $1
                WHERE chain = ANY($2::text[]) AND gone_at IS NULL AND NOT EXISTS (
                    SELECT 1 FROM unnest($3::text[], $4::text[]) AS incoming(chain, store_id)
                    WHERE incoming.chain = stores.chain AND incoming.store_id = stores.store_id
                )
                """, now, chains, [store.chain for store in stores], [store.store_id for store in stores],
            )
            if stores:
                await connection.executemany("""
                    INSERT INTO stores (chain, store_id, name, address, lat, lon, city, pickup_mode, refreshed_at)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    ON CONFLICT (chain, store_id) DO UPDATE SET
                        name = EXCLUDED.name, address = EXCLUDED.address, lat = EXCLUDED.lat, lon = EXCLUDED.lon,
                        city = EXCLUDED.city, pickup_mode = EXCLUDED.pickup_mode,
                        refreshed_at = EXCLUDED.refreshed_at, gone_at = NULL
                    """, ((s.chain, s.store_id, s.name, s.address, s.lat, s.lon, s.city, s.pickup_mode, now)
                          for s in stores),
                )
            await connection.execute("""
                INSERT INTO store_catalogs (catalog, refreshed_at) VALUES ($1, $2)
                ON CONFLICT (catalog) DO UPDATE SET refreshed_at = EXCLUDED.refreshed_at
                """, catalog, now,
            )

    async def active_stores(self, chains: Collection[str]) -> list[Store]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT chain, store_id, name, address, lat, lon, city, pickup_mode
                FROM stores WHERE chain = ANY($1::text[]) AND gone_at IS NULL
                """, chains,
            )
        return [Store(*row.values()) for row in rows]

    async def store_selections(self) -> dict[str, StoreSelection]:
        async with self._connection() as connection:
            rows = await connection.fetch("SELECT chain, store_id, manual FROM store_selection")
        return {chain: StoreSelection(store_id, manual) for chain, store_id, manual in rows}

    async def save_discovery(
        self, settings: dict | None, selections: Mapping[str, StoreSelection | None], now: datetime,
    ) -> None:
        async with self._connection() as connection, connection.transaction():
            if settings is not None:
                await connection.execute("""
                    INSERT INTO settings (key, value) VALUES ('discovery', $1)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                    """, settings,
                )
            deleted = [chain for chain, selection in selections.items() if selection is None]
            if deleted:
                await connection.execute("DELETE FROM store_selection WHERE chain = ANY($1::text[])", deleted)
            if any(selection is not None for selection in selections.values()):
                await connection.executemany("""
                    INSERT INTO store_selection (chain, store_id, manual, selected_at) VALUES ($1, $2, $3, $4)
                    ON CONFLICT (chain) DO UPDATE SET store_id = EXCLUDED.store_id, manual = EXCLUDED.manual,
                        selected_at = EXCLUDED.selected_at, fail_streak = 0
                    """, ((chain, choice.store_id, choice.manual, now)
                          for chain, choice in selections.items() if choice is not None),
                )

    async def active_host_pauses(self) -> dict[str, HostPause]:
        async with self._connection() as connection:
            rows = await connection.fetch(
                "SELECT host, until, step FROM host_pauses WHERE until > $1", self._clock.now(),
            )
        return {host: HostPause(until, step) for host, until, step in rows}

    async def browser_hosts(self) -> dict[str, datetime]:
        async with self._connection() as connection:
            rows = await connection.fetch(
                "SELECT host, browser_until FROM host_pauses WHERE browser_until > $1", self._clock.now(),
            )
        return dict(rows)


class PostgresPauseStore:
    def __init__(self, database: Database) -> None:
        self._database = database

    async def get(self, host: str) -> HostPause | None:
        async with self._database._connection() as connection:
            row = await connection.fetchrow(
                "SELECT until, step FROM host_pauses WHERE host = $1 AND until IS NOT NULL", host,
            )
        return HostPause(*row.values()) if row is not None else None

    async def set(self, host: str, pause: HostPause) -> None:
        async with self._database._connection() as connection:
            await connection.execute("""
                INSERT INTO host_pauses (host, until, step) VALUES ($1, $2, $3)
                ON CONFLICT (host) DO UPDATE SET until = EXCLUDED.until, step = EXCLUDED.step
                """, host, pause.until, pause.step,
            )

    async def clear(self, host: str) -> None:
        async with self._database._connection() as connection:
            await connection.execute("UPDATE host_pauses SET until = NULL, step = 0 WHERE host = $1", host)

    async def browser_until(self, host: str) -> datetime | None:
        async with self._database._connection() as connection:
            return await connection.fetchval("SELECT browser_until FROM host_pauses WHERE host = $1", host)

    async def set_browser(self, host: str, until: datetime) -> None:
        async with self._database._connection() as connection:
            await connection.execute("""
                INSERT INTO host_pauses (host, step, browser_until) VALUES ($1, 0, $2)
                ON CONFLICT (host) DO UPDATE SET browser_until = EXCLUDED.browser_until
                """, host, until,
            )
