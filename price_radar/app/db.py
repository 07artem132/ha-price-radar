"""Пул PostgreSQL, стан готовності й міграції Цінового радара."""

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg

from . import history_timescale
from .analysis import PricePoint
from .catalog.food_store import pin_food_registry, remember_offer_features
from .catalog.offer_projection import (
    clear_public_absences, record_public_absence, record_public_availability, remember_public_display_keys,
)
from .catalog.scope import CollectionScope
from .catalog.taxonomy import TAXONOMY_V2_ADDITIONS, TAXONOMY_V3_ADDITIONS, category_for
from .catalog_registry import seed_catalog_registry, upgrade_catalog_taxonomy, validate_collection_keys
from .clock import KYIV, Clock
from .history import reader as history_reader, retention as history_retention, storage as history_storage
from .history.reader import PriceClass, ScopeKey
from .history.storage import PACKAGE_HISTORY_SQL as _PACKAGE_HISTORY_SQL
from .http import HostPause
from .local_cart import (
    CartEdit, CartMutation, CartNeed, CartSearchEvidence, CartSku, CartSkuRequest, CartSnapshot, require_cart_quantity,
)
from .media import is_provider_cdn
from .needs import NeedQuery
from .package_history import package_view
from .personal_offers import PERSONAL_AGE, PersonalOffer, PersonalOffers
from .price_targets import (
    MAX_TARGETS, PRICE_TARGETS_KEY, InvalidPriceTarget, comparable, target_issues, target_items, target_payload,
)
from .product_identity import ProductIdentity
from .providers.base import Offer, PriceScope, Stock, Store
from .quantity_offers import PublicQuantityOffer
from .purchases import LEARNING_DAYS, Purchase, purchase_name, title_key
from .receipts import AccountItem, AccountReceipt, Receipt, ReceiptItem, checkbox_receipt_id
from .settings import (
    CATALOG_COMPRESSION_AFTER, CATALOG_COMPRESSION_ENABLED, CATALOG_RETENTION,
    DEAL_RETENTION, HISTORY_RETENTION, PLAN_RETENTION, PRODUCTS_ENABLED,
    InvalidSettings, PolicyField, PolicyRegistry,
)
from .target_evaluation import References, TargetResult, advance, candidate_payload, cell_specs, current_evaluation

_collection_connection = ContextVar("collection_connection", default=None)

LOGGER = logging.getLogger(__name__)
MIN_POSTGRES_MAJOR = 17
MIGRATIONS = Path(__file__).with_name("migrations")
CONNECT_TIMEOUT = 5
COMMAND_TIMEOUT = 15
ACQUIRE_TIMEOUT = 3
CLOSE_TIMEOUT = 5
CONNECTION_ERRORS = (OSError, TimeoutError, asyncpg.PostgresConnectionError,
                     asyncpg.CannotConnectNowError, asyncpg.InvalidAuthorizationSpecificationError)


def _retention_days_sql(field: PolicyField) -> str:
    # Лише константи реєстру, не дані запиту; підзапит читається зі знімка основного SELECT.
    return f"COALESCE((SELECT value::int FROM settings WHERE key = 'policy.{field.key}'), {field.default})"


_ANALYSIS_HISTORY_DAYS = 180
_STALE_PRODUCT_DAYS = 180
_DEAL_DAYS_SQL = _retention_days_sql(DEAL_RETENTION)
_PLAN_DAYS_SQL = _retention_days_sql(PLAN_RETENTION)

_PANEL_STORES = "unnest($1::text[], $2::text[], $3::text[]) AS s(chain, store_id, price_scope)"
_OFFER_CARD_JOIN = "catalog_cards card ON (card.product_key, card.content_hash) = (o.product_key, o.card_hash)"
_PANEL_CATEGORY = "NULLIF(btrim(card.category), '')"
_PANEL_IMAGE = """COALESCE(card.image, CASE WHEN card.title = p.title
    AND (card.ean IS NULL OR p.ean IS NULL OR card.ean = p.ean)
    AND (card.size_value IS NULL OR p.size_value IS NULL OR (card.size_value, card.size_unit) = (p.size_value, p.size_unit))
    THEN p.image END)"""
_PANEL_OFFER_COLUMNS = f"""
    p.chain, o.store_id, p.product_key, p.product_id, card.ean, card.title, card.brand, o.price, o.old_price,
    o.promo_from, o.promo_until, card.size_value, card.size_unit, {_PANEL_IMAGE} AS image, {_PANEL_CATEGORY} AS category,
    o.unit_price, o.unit_price_unit, s.price_scope, o.stock, o.seen_at, o.promotion_ends_at, o.sale_kind,
    o.weighted, o.pack_count, card.content_hash AS card_version, card.package_hash AS package_version
"""
_PANEL_AVAILABLE = """
    o.price_origin = 'public' AND o.stock IN ('in_stock', 'running_out') AND o.not_found_since IS NULL
    AND o.seen_at <= $4::timestamptz AND o.seen_at > $4 - INTERVAL '24 hours'
    AND (o.promotion_ends_at IS NULL OR o.promotion_ends_at > $4)
"""

_CART_SALE_UNIT = """
    CASE o.sale_kind WHEN 'packaged' THEN 'pack' WHEN 'piece' THEN 'piece' WHEN 'weighted' THEN 'kg' END
"""
_CART_OFFER_JOINS = f"""
    JOIN {_PANEL_STORES} ON (s.chain, s.store_id) = (c.chain, c.store_id)
    JOIN store_selection sel ON (sel.chain, sel.store_id) = (s.chain, s.store_id)
    JOIN stores ref ON (ref.chain, ref.store_id) = (s.chain, s.store_id)
    JOIN products p ON p.product_key = c.product_key AND p.chain = c.chain
    LEFT JOIN offers o ON o.product_key = p.product_key AND o.store_id = c.store_id
"""
_CART_SNAPSHOT = """
    SELECT cart.revision, line.*
    FROM local_cart cart LEFT JOIN local_cart_lines line ON true
"""

_PERSONAL_UPSERT = """
    INSERT INTO personal_offers (chain, product_key, kind, price, auto_applied, conditions, valid_until, fetched_at, store_id)
    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
    ON CONFLICT (chain, product_key, kind) DO UPDATE SET
        price = EXCLUDED.price, auto_applied = EXCLUDED.auto_applied, conditions = EXCLUDED.conditions,
        valid_until = EXCLUDED.valid_until, fetched_at = EXCLUDED.fetched_at, store_id = EXCLUDED.store_id
    WHERE EXCLUDED.store_id IS NULL OR personal_offers.store_id IS NOT NULL
        OR personal_offers.fetched_at < $8 - $10::interval OR personal_offers.valid_until <= $8
"""


def _personal_values(chain: str, key: str, offer: PersonalOffer, now: datetime) -> tuple:
    return (chain, key, offer.kind, offer.price, offer.auto_applied, offer.conditions, offer.valid_until,
            now, offer.store_id, PERSONAL_AGE)


async def _same_account(connection: asyncpg.Connection, chain: str, connected_at: str) -> bool:
    return bool(await connection.fetchval("""
        SELECT true FROM chain_accounts
        WHERE chain = $1 AND connected_at = $2 AND secret IS NOT NULL AND state IN ('connected', 'error')
        FOR UPDATE
        """, chain, datetime.fromisoformat(connected_at)))


def postgres_version_error(connection: asyncpg.Connection) -> str | None:
    major = connection.get_server_version().major
    if major < MIN_POSTGRES_MAJOR:
        return f"Потрібен PostgreSQL {MIN_POSTGRES_MAJOR} або новіший. Версія сервера: {major}."
    return None


async def _configure_connection(connection: asyncpg.Connection) -> None:
    await connection.set_type_codec(
        "jsonb", schema="pg_catalog", encoder=json.dumps, decoder=json.loads,
    )


async def read_active_host_pauses(conn: asyncpg.Connection, now: datetime) -> dict[str, HostPause]:
    rows = await conn.fetch("SELECT host, until, step FROM host_pauses WHERE until > $1", now)
    return {host: HostPause(until, step) for host, until, step in rows}


class DatabaseUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class StoreSelection:
    store_id: str
    manual: bool


@dataclass(frozen=True, slots=True)
class DueNeed:
    watch_id: int
    title: str
    unit: str | None
    rejected: list[str]
    revision: int
    chains: list[str]
    candidate_chains: list[str]


_NEED_WAS_INACTIVE = """
    watches.dismissed OR NOT EXISTS (SELECT FROM watch_sources WHERE watch_id = watches.id)
"""
_REACTIVATE_NEED = f"""
    dismissed = false, dismissed_in_todo = NULL,
    candidates_checked_at = CASE WHEN {_NEED_WAS_INACTIVE} THEN NULL ELSE watches.candidates_checked_at END,
    candidate_revision = watches.candidate_revision + ({_NEED_WAS_INACTIVE})::int
"""


_NEWER_REVIEW = """
    (products.review_observed_at IS NULL OR EXCLUDED.review_observed_at > products.review_observed_at
     OR (EXCLUDED.review_observed_at = products.review_observed_at AND EXCLUDED.review_mean IS NULL))
"""
_PRODUCT_UPSERT = f"""
    INSERT INTO products (
        chain, product_id, title, title_norm, norm_version, brand, ean, size_value, size_unit,
        url, image, category, last_seen, review_mean, review_count, review_variant, review_observed_at
    ) VALUES ($1, $2, $3, $4, 1, $5, $6, $7, $8, $9, $10, $11, $12, $14, $15, $16, $17)
    ON CONFLICT (product_key) DO UPDATE SET
        title = EXCLUDED.title, title_norm = EXCLUDED.title_norm, norm_version = EXCLUDED.norm_version,
        brand = EXCLUDED.brand, ean = CASE WHEN $13 THEN EXCLUDED.ean ELSE COALESCE(EXCLUDED.ean, products.ean) END,
        size_value = EXCLUDED.size_value,
        size_unit = EXCLUDED.size_unit, url = EXCLUDED.url,
        image = COALESCE(EXCLUDED.image, CASE WHEN products.title_norm = EXCLUDED.title_norm
            AND (EXCLUDED.ean IS NULL OR products.ean IS NULL OR products.ean = EXCLUDED.ean)
            AND (EXCLUDED.size_value IS NULL OR products.size_value IS NULL OR
                 (products.size_value, products.size_unit) = (EXCLUDED.size_value, EXCLUDED.size_unit))
            THEN products.image END),
        category = EXCLUDED.category, last_seen = EXCLUDED.last_seen,
        review_mean = CASE WHEN {_NEWER_REVIEW} THEN EXCLUDED.review_mean ELSE products.review_mean END,
        review_count = CASE WHEN {_NEWER_REVIEW} THEN EXCLUDED.review_count ELSE products.review_count END,
        review_variant = CASE WHEN {_NEWER_REVIEW} THEN EXCLUDED.review_variant ELSE products.review_variant END,
        review_observed_at = GREATEST(EXCLUDED.review_observed_at, products.review_observed_at)
    WHERE products.last_seen <= EXCLUDED.last_seen
"""


def _review_variant(offer: Offer, title_norm: str) -> list[str | None]:
    return [title_norm, offer.ean, str(offer.size_value.normalize()) if offer.size_value is not None else None,
            offer.size_unit, str(offer.pack_count) if offer.pack_count is not None else None]


def _product_values(offer: Offer, now: datetime, *, complete: bool) -> tuple:
    title_norm = " ".join(offer.title.casefold().split())
    review = offer.review
    return (offer.chain, offer.product_id, offer.title, title_norm,
            offer.brand, offer.ean, offer.size_value, offer.size_unit, offer.url,
            offer.image if is_provider_cdn(offer.image) else None, offer.category, now, complete,
            review.mean if review is not None else None, review.count if review is not None else None,
            _review_variant(offer, title_norm) if review is not None else None, offer.seen_at)


_OFFER_UPSERT = """
    INSERT INTO offers (
        product_key, store_id, price, old_price, unit_price, unit_price_unit,
        stock, stock_qty, conditional_offer, seen_at, weighted, promotion_ends_at, card_price,
        sale_kind, pack_count, public_quantity,
        price_origin, card_hash, promo_from, promo_until
    ) VALUES (
        $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16,
        $17, remember_catalog_card($1, $18, $19, $20, $21, $22, $23, $24, $25, $14, $15, $11, $26, $27), $28, $29
    )
    ON CONFLICT (product_key, store_id) DO UPDATE SET price = EXCLUDED.price,
        old_price = EXCLUDED.old_price, unit_price = EXCLUDED.unit_price,
        unit_price_unit = EXCLUDED.unit_price_unit, stock = EXCLUDED.stock,
        stock_qty = EXCLUDED.stock_qty, conditional_offer = EXCLUDED.conditional_offer,
        seen_at = EXCLUDED.seen_at, weighted = EXCLUDED.weighted,
        promotion_ends_at = EXCLUDED.promotion_ends_at, card_price = EXCLUDED.card_price,
        sale_kind = EXCLUDED.sale_kind, pack_count = EXCLUDED.pack_count,
        public_quantity = EXCLUDED.public_quantity, promo_from = EXCLUDED.promo_from,
        promo_until = EXCLUDED.promo_until, not_found_since = NULL,
        price_origin = EXCLUDED.price_origin, card_hash = EXCLUDED.card_hash
    WHERE offers.seen_at <= EXCLUDED.seen_at
      AND (offers.not_found_since IS NULL OR offers.not_found_since <= EXCLUDED.seen_at)
"""


def _offer_values(offer: Offer, now: datetime, *, origin: str) -> tuple:
    quantity = offer.public_quantity
    return (offer.product_key, offer.store_id, offer.price, offer.old_price, offer.unit_price,
            offer.unit_price_unit, offer.stock, offer.stock_qty, offer.conditional_offer, now, offer.weighted,
            offer.promotion_ends_at, offer.card_price, offer.sale_kind, offer.pack_count,
            quantity.to_record() if quantity is not None else None,
            origin, offer.title, offer.brand, offer.ean, offer.size_value, offer.size_unit, offer.url,
            offer.image if is_provider_cdn(offer.image) else None, offer.category,
            offer.explicit_package, offer.explicit_pack_count, offer.promo_from, offer.promo_until)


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
        self._ready = asyncio.Event()
        self._pool: asyncpg.Pool | None = None
        self.state = "unavailable"
        self.schema_version = 0
        self.history_storage = "postgresql"
        self.history_storage_reason: str | None = None

    async def _migrate(self, pool: asyncpg.Pool) -> bool:
        async with pool.acquire(timeout=ACQUIRE_TIMEOUT) as connection:
            if error := postgres_version_error(connection):
                self.state = "version_unsupported"
                LOGGER.warning("%s", error)
                return False

            for version, path in enumerate(self._migrations, 1):
                async with connection.transaction():
                    await history_timescale.lock(connection, self._schema)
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
                    applied_at = self._clock.now()
                    sql = path.read_text(encoding="utf-8")
                    # Міграція даних може містити лише пояснення до кроку Python.
                    # asyncpg не обробляє порожню відповідь на такий запит.
                    if any(line and not line.startswith("--") for line in map(str.strip, sql.splitlines())):
                        await connection.execute(sql)
                    if path.name == "0038_catalog_registry.sql":
                        await seed_catalog_registry(connection, applied_at)
                    elif path.name == "0054_catalog_taxonomy.sql":
                        await upgrade_catalog_taxonomy(connection, applied_at, TAXONOMY_V2_ADDITIONS)
                    elif path.name == "0056_catalog_canned_fish.sql":
                        await upgrade_catalog_taxonomy(connection, applied_at, TAXONOMY_V3_ADDITIONS)
                    if version == history_timescale.MIGRATION:
                        try:
                            api, reason = await history_timescale.eligibility(connection)
                            if api is not None:
                                await history_timescale.convert(connection, api)
                            await connection.execute(
                                "INSERT INTO history_storage (mode, reason) VALUES ($1, $2)",
                                "timescaledb" if api is not None else "postgresql", reason,
                            )
                        except asyncpg.PostgresError as exc:
                            self.history_storage_reason = f"timescale_migration_failed:{exc.sqlstate}"
                            raise
                    await connection.execute(
                        "INSERT INTO schema_migrations (version, applied_at) VALUES ($1, $2)", version, applied_at,
                    )
                self.schema_version = version
            if self.schema_version >= history_timescale.MIGRATION:
                self.history_storage, self.history_storage_reason = await connection.fetchrow(
                    "SELECT mode, reason FROM history_storage WHERE singleton")
                if self.history_storage == "timescaledb":
                    try:
                        await history_timescale.extension_api(connection)
                    except asyncpg.PostgresError:
                        self.history_storage_reason = "timescaledb_missing_for_migrated_schema"
                        raise
        return True

    async def prepare_price_write(self, connection: asyncpg.Connection, days: Collection[date] | None = None) -> None:
        """Викликати у транзакції перед записом чи блокуванням products; None — відновлення архіву."""
        if self.history_storage == "timescaledb":
            await history_timescale.reserve_chunks(connection, days)

    async def maintain_history_storage(self) -> None:
        """Обслуговування Timescale незалежно від скану і без обходу товарів."""
        if self.history_storage != "timescaledb":
            return
        async with self._connection() as connection, connection.transaction():
            await history_timescale.lock(connection, self._schema)
            api = await history_timescale.extension_api(connection)
            await history_timescale.reconcile(connection, api, run_retention_on=self._clock.now().astimezone(KYIV).date())

    async def _connect(self, before_ready: Callable[[], Awaitable[None]] | None) -> None:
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
                await self._migrate_policy()
                if before_ready is not None:
                    await before_ready()
                self.state = "ok"
                self._ready.set()
        except (*CONNECTION_ERRORS, DatabaseUnavailable):
            self._mark_unavailable()
        except (asyncpg.PostgresError, UnicodeError):
            self.state = "migration_failed"
            LOGGER.warning("Не вдалося застосувати міграцію PostgreSQL. Перевірте права ролі та схему.")

    async def _migrate_policy(self) -> None:
        # Нові ключі не змінюють версію схеми: попередній add-on може працювати з тією ж БД.
        async with self.acquire() as connection:
            await connection.execute("""
                WITH migrated AS (
                    INSERT INTO settings (key, value)
                    SELECT 'policy_revision', '0'::jsonb
                    WHERE EXISTS (
                        SELECT FROM settings WHERE key = 'discovery' AND value ? 'min_real_discount'
                    )
                    ON CONFLICT (key) DO NOTHING RETURNING key
                )
                INSERT INTO settings (key, value)
                SELECT 'policy.min_real_discount', value->'min_real_discount'
                FROM settings, migrated WHERE settings.key = 'discovery'
                ON CONFLICT (key) DO NOTHING
                """)

    def _mark_unavailable(self) -> None:
        self.state = "unavailable"
        self._ready.clear()
        self._reconnect.set()
        LOGGER.warning("PostgreSQL недоступний. Перевірте з'єднання з базою даних.")

    def _close_pool(self) -> None:
        if self._pool is not None:
            self._pool.terminate()
            self._pool = None

    async def run(self, *, before_ready: Callable[[], Awaitable[None]] | None = None) -> None:
        """Утримує пул і відновлює підключення незалежно від HTTP-запитів."""
        delay = 5
        try:
            while True:
                self._reconnect.clear()
                await self._connect(before_ready)
                if self.state == "ok":
                    delay = 5
                    await self._reconnect.wait()
                self._close_pool()
                await self._clock.sleep(delay)
                delay = min(2 * delay, 60)
        finally:
            pool, self._pool = self._pool, None
            if pool is not None:
                # Дочекатися навіть повернення з'єднань, що триває після скасування скану.
                try:
                    await asyncio.wait_for(pool.close(), CLOSE_TIMEOUT)
                except TimeoutError:
                    LOGGER.warning("Пул PostgreSQL примусово закрито після вичерпання часу очікування.")

    async def wait_ready(self) -> None:
        await self._ready.wait()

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
        if self.state != "ok":
            raise DatabaseUnavailable
        current = _collection_connection.get()
        if current is not None and current[0] is self:
            yield current[1]
        else:
            async with self.acquire() as connection:
                yield connection

    @asynccontextmanager
    async def collection_transaction(self, guard: Callable[[asyncpg.Connection], Awaitable[None]]):
        """Кілька послідовних записів застосовують один знімок обсягу; жодних HTTP усередині."""
        async with self.acquire() as connection, connection.transaction():
            await guard(connection)
            token = _collection_connection.set((self, connection))
            try:
                yield
            finally:
                _collection_connection.reset(token)

    @asynccontextmanager
    async def acquire(self):
        """Підключення для сховищ і ініціалізації після міграцій."""
        pool = self._pool
        if pool is None:
            raise DatabaseUnavailable
        try:
            async with pool.acquire(timeout=ACQUIRE_TIMEOUT) as connection:
                yield connection
        except (*CONNECTION_ERRORS, asyncpg.InterfaceError) as exc:
            if pool is self._pool and self.state == "ok":
                self._mark_unavailable()
            raise DatabaseUnavailable from exc

    @asynccontextmanager
    async def archive_connection(self):
        """Окремий сеанс тримає замок операції, не займаючи з'єднання сканів."""
        if self.state != "ok":
            raise DatabaseUnavailable
        try:
            connection = await asyncpg.connect(
                self._dsn, timeout=CONNECT_TIMEOUT, command_timeout=COMMAND_TIMEOUT,
                server_settings={"search_path": self._quoted_schema},
            )
        except (OSError, TimeoutError, asyncpg.InterfaceError, asyncpg.PostgresError) as exc:
            raise DatabaseUnavailable from exc
        try:
            try:
                await _configure_connection(connection)
                yield connection
            finally:
                await connection.close(timeout=CLOSE_TIMEOUT)
        except (*CONNECTION_ERRORS, asyncpg.InterfaceError) as exc:
            # Втрата окремого сеансу сама собою не означає збій пулу сканування.
            raise DatabaseUnavailable from exc

    async def _lock_price_targets(self, connection: asyncpg.Connection) -> None:
        await connection.execute("SELECT pg_advisory_xact_lock(hashtext($1), hashtext('price_targets'))", self._schema)

    async def collection_scope_changed(self, connection: asyncpg.Connection, since: int) -> bool:
        await self._lock_price_targets(connection)
        changed_at = await connection.fetchval("SELECT value FROM settings WHERE key = 'catalog_scope_revision'")
        return changed_at is not None and changed_at > since

    @staticmethod
    async def _price_target_references(
        connection: asyncpg.Connection, definitions: Sequence[dict],
    ) -> tuple[dict[int, str | None], set[tuple[str, str]]]:
        watch_ids = {item["watch_id"] for definition in definitions for item in target_items(definition)}
        watches = dict(await connection.fetch("""
            SELECT id, candidate_unit FROM watches w
            WHERE id = ANY($1::bigint[]) AND NOT dismissed
                AND EXISTS (SELECT FROM watch_sources WHERE watch_id = w.id)
            """, list(watch_ids)))
        stores = await connection.fetch("""
            SELECT ss.chain, ss.store_id FROM store_selection ss JOIN stores s USING (chain, store_id)
            LEFT JOIN settings d ON d.key = 'discovery'
            WHERE s.gone_at IS NULL AND (
                COALESCE(jsonb_array_length(d.value->'chains'), 0) = 0 OR d.value->'chains' ? ss.chain
            )
            """)
        return watches, {(row["chain"], row["store_id"]) for row in stores}

    @staticmethod
    async def _price_target_matching(connection: asyncpg.Connection, definitions: Sequence[dict]) -> References:
        cells = {(item["watch_id"], store["chain"], store["store_id"]): key
                 for definition in definitions for item, store, key in cell_specs(definition)}
        if not cells:
            return {}
        ids, chains, stores = zip(*cells, strict=True)
        rows = await connection.fetch("""
            SELECT w.id, scope.chain, scope.store_id, w.candidate_revision, w.candidate_unit,
                ARRAY(
                    SELECT wp.product_key FROM watch_products wp JOIN products p USING (product_key)
                    WHERE wp.watch_id = w.id AND wp.role <> 'excluded' AND p.chain = scope.chain
                    ORDER BY wp.product_key
                ) AS keys,
                CASE WHEN w.kind = 'need' THEN nc.value->'checks'->>scope.chain
                     ELSE mc.checked_at::text END AS checked
            FROM unnest($1::bigint[], $2::text[], $3::text[]) scope(id, chain, store_id)
            JOIN watches w ON w.id = scope.id AND NOT w.dismissed
            LEFT JOIN products source ON source.product_key = w.product_key
            LEFT JOIN product_match_checks mc ON mc.product_key = source.product_key AND mc.chain = scope.chain
                AND mc.store_id = scope.store_id AND mc.ean IS NOT DISTINCT FROM source.ean
            LEFT JOIN settings nc ON nc.key = 'need_checks.' || w.id
                AND nc.value->'revision' = to_jsonb(w.candidate_revision)
            WHERE EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
            """, ids, chains, stores)
        return {cells[id_, chain, store]: [revision, unit, keys, checked if not keys else None]
                for id_, chain, store, revision, unit, keys, checked in rows}

    async def price_target_choices(self) -> dict:
        async with self._connection() as connection, connection.transaction(isolation="repeatable_read", readonly=True):
            watches = await connection.fetch("""
                SELECT id, title, candidate_unit AS unit FROM watches w
                WHERE NOT dismissed AND EXISTS (SELECT FROM watch_sources WHERE watch_id = w.id)
                ORDER BY lower(title), id
                """)
            stores = await connection.fetch("""
                SELECT ss.chain, ss.store_id, s.name, s.address FROM store_selection ss JOIN stores s USING (chain, store_id)
                LEFT JOIN settings d ON d.key = 'discovery'
                WHERE s.gone_at IS NULL AND (
                    COALESCE(jsonb_array_length(d.value->'chains'), 0) = 0 OR d.value->'chains' ? ss.chain
                )
                ORDER BY ss.chain, ss.store_id
                """)
        return {"watches": [dict(row) for row in watches], "stores": [dict(row) for row in stores]}

    async def price_target_scan_rows(self) -> list[asyncpg.Record]:
        async with self._connection() as connection:
            return await connection.fetch("SELECT * FROM price_targets WHERE enabled")

    async def price_target_matching(self, definitions: Sequence[dict]) -> References:
        async with self._connection() as connection:
            return await self._price_target_matching(connection, definitions)

    async def price_targets(self, *, candidates: bool = False) -> dict:
        field = "candidates" if candidates else "targets"
        async with self._connection() as connection, connection.transaction(isolation="repeatable_read", readonly=True):
            enabled = await connection.fetchval("SELECT value FROM settings WHERE key = $1",
                                                f"policy.{PRICE_TARGETS_KEY}") is True
            if candidates and not enabled:
                return {"enabled": False, field: []}
            rows = await connection.fetch("SELECT * FROM price_targets ORDER BY lower(name), id")
            if not rows:
                return {"enabled": enabled, field: []}
            watches, stores = await self._price_target_references(connection, [row["definition"] for row in rows])
            refs = await self._price_target_matching(connection, [
                row["definition"] for row in rows if enabled and row["enabled"] and row["evaluation"] is not None
            ])
            now = self._clock.now()
            payload = []
            for row in rows:
                current = current_evaluation(row, enabled, watches, stores, refs, now)
                if candidates:
                    if (candidate := candidate_payload(row, current, now)) is not None:
                        payload.append(candidate)
                else:
                    item = {**target_payload(row, watches, stores), "evaluation": current,
                            "last_complete": row["last_complete"]}
                    if current["status"] == "at_or_below" and row["crossing_seq"] == 0:
                        item["initial_below"] = True
                    payload.append(item)
            return {"enabled": enabled, field: payload}

    async def mutate_price_target(self, target_id: UUID | None, revision: int | None, value: dict | None) -> dict | None:
        async with self._connection() as connection, connection.transaction():
            await self._lock_price_targets(connection)
            previous = None
            if target_id is not None:
                previous = await connection.fetchrow("SELECT * FROM price_targets WHERE id = $1", target_id)
                if previous is None:
                    raise InvalidPriceTarget("not_found", 404)
                if previous["revision"] != revision:
                    raise InvalidPriceTarget("stale_revision", 409)
            if value is None:
                await connection.execute("DELETE FROM price_targets WHERE id = $1", target_id)
                return None
            if previous is None and await connection.fetchval("SELECT count(*) FROM price_targets") >= MAX_TARGETS:
                raise InvalidPriceTarget("target_limit", limit=MAX_TARGETS)

            await self._lock_watch_lifecycle(connection)
            definition = value["definition"]
            watches, stores = await self._price_target_references(connection, (definition,))
            issues = list(target_issues(definition, watches, stores))
            if issues:
                # Збережені посилання не зникають: можна виправляти їх по одному або вимкнути ціль.
                if previous is None:
                    retained = []
                else:
                    old = previous["definition"]
                    retained = list(target_issues(old, watches, stores))
                    unchanged = {item["watch_id"]: item for item in target_items(old)}
                    if old["kind"] == definition["kind"]:
                        retained_ids = {item["watch_id"] for item in target_items(definition)
                                        if item["unit"] == unchanged.get(item["watch_id"], {}).get("unit")}
                    else:
                        retained_ids = set()
                    retained = [issue for issue in retained if "watch_id" not in issue or issue["watch_id"] in retained_ids]
                for issue in issues:
                    if issue not in retained:
                        raise InvalidPriceTarget(issue["code"], **{key: value for key, value in issue.items() if key != "code"})

            args = (value["name"], value["enabled"], value["threshold_cents"], definition)
            if previous is None:
                row = await connection.fetchrow("""
                    INSERT INTO price_targets (id, name, enabled, threshold_cents, definition)
                    VALUES ($1, $2, $3, $4, $5) RETURNING *
                    """, uuid4(), *args)
            else:
                if not comparable(previous, value):
                    await connection.execute("""
                        UPDATE price_targets SET epoch = epoch + 1, last_complete_above = NULL,
                            crossing_seq = 0, crossed_at = NULL, evaluation = NULL,
                            last_complete = NULL, valid_until = NULL, observed_at = NULL WHERE id = $1
                        """, target_id)
                row = await connection.fetchrow("""
                    UPDATE price_targets SET revision = revision + 1, name = $2, enabled = $3,
                        threshold_cents = $4, definition = $5 WHERE id = $1 RETURNING *
                    """, target_id, *args)
            return target_payload(row, watches, stores)

    async def list_recipes(self) -> list[dict]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT id::text, revision, title, site_name, source_url
                FROM recipes
                ORDER BY lower(title), id
            """)
        return [dict(row) for row in rows]

    async def discovery_settings(self) -> dict:
        async with self._connection() as connection:
            return await connection.fetchval("SELECT value FROM settings WHERE key = 'discovery'") or {}

    async def settings_state(self, *, initializing: bool = False) -> tuple[dict, dict]:
        async with (self.acquire() if initializing else self._connection()) as connection:
            return await self._settings_state(connection)

    @staticmethod
    async def _settings_state(connection: asyncpg.Connection) -> tuple[dict, dict]:
        rows = dict(await connection.fetch("""
            SELECT key, value FROM settings
            WHERE key IN ('discovery', 'policy_revision', 'pending_retention') OR key LIKE 'policy.%'
            """))
        return rows.get("discovery", {}), {
            "revision": rows.get("policy_revision", 0),
            "values": {key.removeprefix("policy."): value for key, value in rows.items() if key.startswith("policy.")},
            "pending_retention": rows.get("pending_retention"),
        }

    async def _save_policy(self, connection: asyncpg.Connection, policy: dict, previous_policy: dict) -> None:
        values = policy["values"]
        previous = previous_policy["values"]
        storage_changed = self.history_storage == "timescaledb" and any(
            values.get(field.key) != previous.get(field.key)
            for field in (HISTORY_RETENTION, CATALOG_RETENTION, CATALOG_COMPRESSION_ENABLED, CATALOG_COMPRESSION_AFTER)
        )
        if storage_changed:
            await history_timescale.lock(connection, self._schema)
        removed = [f"policy.{key}" for key in previous.keys() - values.keys()]
        pending = policy.get("pending_retention")
        updated = [("policy_revision", policy["revision"]), *(
            (f"policy.{key}", value) for key, value in values.items()
            if key not in previous or previous[key] != value
        )]
        if pending != previous_policy.get("pending_retention"):
            if pending is None:
                removed.append("pending_retention")
            else:
                updated.append(("pending_retention", pending))
        if removed:
            await connection.execute("DELETE FROM settings WHERE key = ANY($1::text[])", removed)
        await connection.executemany("""
            INSERT INTO settings (key, value) VALUES ($1, $2)
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
            """, updated)
        if storage_changed:
            api = await history_timescale.extension_api(connection)
            await history_timescale.reconcile(connection, api)

    async def catalog_refreshed_at(self, catalog: str, location: str | None) -> datetime | None:
        async with self._connection() as connection:
            return await connection.fetchval(
                "SELECT refreshed_at FROM store_catalogs WHERE catalog = $1 AND location IS NOT DISTINCT FROM $2",
                catalog, location,
            )

    async def refresh_catalog(
        self, catalog: str, chains: list[str], stores: Sequence[Store], now: datetime, location: str | None,
    ) -> None:
        async with self._connection() as connection, connection.transaction():
            await self._lock_price_targets(connection)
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
                INSERT INTO store_catalogs (catalog, refreshed_at, location) VALUES ($1, $2, $3)
                ON CONFLICT (catalog) DO UPDATE SET refreshed_at = EXCLUDED.refreshed_at, location = EXCLUDED.location
                """, catalog, now, location,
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
        *, stores_changed: bool, policy: dict | None = None, previous_policy: dict | None = None,
    ) -> None:
        async with self._connection() as connection, connection.transaction():
            if policy is not None:
                await validate_collection_keys(connection, policy["values"], previous_policy["values"])
            await self._lock_price_targets(connection)
            if policy is not None:
                await self._save_policy(connection, policy, previous_policy)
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
            scope_changed = policy is not None and any(
                policy["values"].get(key) != previous_policy["values"].get(key)
                for key in ('catalog_collection_mode', 'catalog_included_categories', 'catalog_excluded_categories')
            )
            if scope_changed:
                # Не скидаємо мітку після повернення попереднього вибору (A → B → A).
                await connection.execute("""
                    INSERT INTO settings (key, value) VALUES ('catalog_scope_revision', $1)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                    """, policy["revision"])
                await connection.execute("DELETE FROM product_match_checks")
            if stores_changed or scope_changed:
                await self._lock_watch_lifecycle(connection)
                await connection.execute("""
                    UPDATE watches w
                    SET candidates_checked_at = NULL, candidate_revision = candidate_revision + 1
                    WHERE w.kind = 'need' AND NOT w.dismissed
                      AND EXISTS (SELECT FROM watch_sources WHERE watch_id = w.id)
                    """)

    async def selected_stores(self, chains: Collection[str]) -> list[Store]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT s.chain, s.store_id, s.name, s.address, s.lat, s.lon, s.city, s.pickup_mode
                FROM store_selection ss JOIN stores s USING (chain, store_id)
                WHERE s.chain = ANY($1::text[]) AND s.gone_at IS NULL
                ORDER BY s.chain
                """, chains,
            )
        return [Store(*row.values()) for row in rows]

    @staticmethod
    def _cart_snapshot(rows: Sequence[asyncpg.Record]) -> CartSnapshot:
        return CartSnapshot(rows[0]["revision"], tuple(
            CartNeed(str(row["id"]), NeedQuery(row["title"]), row["quantity"], row["unit"])
            if row["kind"] == "need" else
            CartSku(str(row["id"]), row["chain"], row["store_id"], row["product_key"],
                    row["title"], row["quantity"], row["unit"])
            for row in rows if row["id"] is not None
        ))

    async def local_cart_snapshot(self) -> CartSnapshot:
        """Один атомарний знімок чернетки для сумісного розрахунку."""
        async with self._connection() as connection:
            rows = await connection.fetch(f"{_CART_SNAPSHOT} ORDER BY line.added_revision")
        return self._cart_snapshot(rows)

    async def local_cart_revision(self) -> int:
        async with self._connection() as connection:
            return await connection.fetchval("SELECT revision FROM local_cart")

    async def local_cart_view(
        self, policy: PolicyRegistry, scopes: Mapping[str, PriceScope], mutation: CartMutation | None,
        search: Callable[[CartSkuRequest, Sequence[tuple[str, str, PriceScope]], datetime],
                         CartSearchEvidence | None] | None,
    ) -> tuple[CartSnapshot, set[str], int]:
        async with self._connection() as connection, connection.transaction():
            revision = None
            if mutation is not None:
                # Блокування одного рядка серіалізує і записи, і перевірку квитанцій.
                revision = await connection.fetchval("SELECT revision FROM local_cart FOR UPDATE")
            settings, state = await self._settings_state(connection)
            if not policy.resolve(PRODUCTS_ENABLED.key, state["values"], settings)["value"]:
                raise InvalidSettings("products_disabled", status=403)
            locations = []
            if settings:
                selected = await connection.fetch("""
                    SELECT sel.chain, sel.store_id
                    FROM store_selection sel JOIN stores ref USING (chain, store_id)
                    WHERE ref.gone_at IS NULL AND sel.chain = ANY($1::text[]) ORDER BY sel.chain
                    """, [chain for chain in (settings["chains"] or scopes) if chain in scopes])
                locations = [(row["chain"], row["store_id"], scopes[row["chain"]]) for row in selected]
            now = self._clock.now()
            status = 200
            if mutation is not None:
                saved = await connection.fetchval(
                    "SELECT fingerprint FROM local_cart_receipts WHERE mutation_id = $1", mutation.id)
                if saved is not None:
                    if saved != mutation.fingerprint:
                        raise InvalidSettings("invalid_cart_mutation")
                elif revision != mutation.revision:
                    status = 409
                else:
                    await self._change_local_cart(connection, mutation, locations, now, search)

            chains, store_ids, price_scopes = zip(*locations) if locations else ((), (), ())
            rows = await connection.fetch(f"""
                WITH available AS (
                    SELECT c.id
                    FROM local_cart_lines c {_CART_OFFER_JOINS}
                    WHERE ref.gone_at IS NULL AND (
                        ({_PANEL_AVAILABLE} AND ({_CART_SALE_UNIT}) = c.unit)
                        OR (c.search_expires_at > $4 AND c.search_seen_at <= $4
                            AND (o.seen_at IS NULL OR o.seen_at < c.search_seen_at)
                            AND (o.not_found_since IS NULL OR o.not_found_since < c.search_seen_at))
                    )
                )
                SELECT snapshot.*, available.id IS NOT NULL AS available
                FROM ({_CART_SNAPSHOT}) snapshot LEFT JOIN available USING (id)
                ORDER BY snapshot.added_revision
                """, chains, store_ids, price_scopes, self._clock.now())
        return self._cart_snapshot(rows), {str(row["id"]) for row in rows if row["available"]}, status

    @staticmethod
    async def _change_local_cart(
        connection: asyncpg.Connection, mutation: CartMutation, locations: Sequence[tuple[str, str, PriceScope]],
        now: datetime, search: Callable[[CartSkuRequest, Sequence[tuple[str, str, PriceScope]], datetime],
                                        CartSearchEvidence | None] | None,
    ) -> None:
        change = mutation.change
        revision = mutation.revision + 1
        if isinstance(change, CartNeed):
            await connection.execute("""
                INSERT INTO local_cart_lines (id, added_revision, kind, title, quantity, unit)
                VALUES ($1, $2, 'need', $3, $4, $5)
                """, UUID(change.id), revision, change.query.title, change.quantity, change.unit)
        elif isinstance(change, CartSkuRequest):
            location = next((location for location in locations if location[:2] == (change.chain, change.store_id)), None)
            if location is None:
                raise InvalidSettings("invalid_cart_product")
            local = await connection.fetchrow(f"""
                SELECT COALESCE(card.title, p.title) AS title,
                       ({_CART_SALE_UNIT}) AS unit, ({_PANEL_AVAILABLE}) AS available, o.seen_at, o.not_found_since
                FROM (VALUES ($5::text, $6::text, $7::text)) AS c(chain, store_id, product_key)
                {_CART_OFFER_JOINS}
                LEFT JOIN {_OFFER_CARD_JOIN}
                WHERE ref.gone_at IS NULL
                FOR KEY SHARE OF p
                """, *((value,) for value in location), now, change.chain, change.store_id, change.product_key)
            if local is None:
                raise InvalidSettings("invalid_cart_product")
            proof = None
            if change.search_token is not None:
                proof = search(change, locations, now) if search is not None else None
                if proof is None or (local["not_found_since"] is not None
                                     and local["not_found_since"] >= proof.seen_at):
                    raise InvalidSettings("invalid_cart_product")
                if local["seen_at"] is not None and local["seen_at"] >= proof.seen_at:
                    if local["unit"] != proof.unit:
                        raise InvalidSettings("invalid_cart_product")
                    proof = None
            if proof is None and (not local["available"] or local["unit"] is None):
                raise InvalidSettings("invalid_cart_product")
            title, unit = (proof.title, proof.unit) if proof is not None else (local["title"], local["unit"])
            if unit != change.unit:
                raise InvalidSettings("invalid_cart_product")
            require_cart_quantity(change.quantity, unit)
            await connection.execute("""
                INSERT INTO local_cart_lines (id, added_revision, kind, title, quantity, unit, chain, store_id,
                                              product_key, search_seen_at, search_expires_at)
                VALUES ($1, $2, 'sku', $3, $4, $5, $6, $7, $8, $9, $10)
                """, uuid4(), revision, title, change.quantity, unit, change.chain, change.store_id, change.product_key,
                proof.seen_at if proof is not None else None, proof.expires_at if proof is not None else None)
        elif isinstance(change, CartEdit):
            line = await connection.fetchrow("SELECT kind, unit FROM local_cart_lines WHERE id = $1", change.line_id)
            if line is None:
                raise InvalidSettings("invalid_cart_line", status=404)
            if line["kind"] == "sku":
                require_cart_quantity(change.quantity, line["unit"])
            await connection.execute("UPDATE local_cart_lines SET quantity = $2 WHERE id = $1",
                                     change.line_id, change.quantity)
        elif not await connection.fetchval("DELETE FROM local_cart_lines WHERE id = $1 RETURNING true", change):
            raise InvalidSettings("invalid_cart_line", status=404)
        await connection.execute("UPDATE local_cart SET revision = $1", revision)
        await connection.execute("INSERT INTO local_cart_receipts (mutation_id, fingerprint) VALUES ($1, $2)",
                                 mutation.id, mutation.fingerprint)

    async def known_product_categories(
        self, locations: Sequence[tuple[str, str, PriceScope]], now: datetime,
    ) -> list[str | None]:
        async with self._connection() as connection:
            rows = await connection.fetch(f"""
                SELECT DISTINCT {_PANEL_CATEGORY} AS category
                FROM {_PANEL_STORES}
                JOIN products p ON p.chain = s.chain
                JOIN offers o ON o.product_key = p.product_key AND o.store_id = s.store_id
                JOIN {_OFFER_CARD_JOIN}
                WHERE {_PANEL_AVAILABLE}
                """, *zip(*locations), now)
        return [row["category"] for row in rows]

    async def known_product_offers(
        self, locations: Sequence[tuple[str, str, PriceScope]], now: datetime,
        after: tuple[datetime, str, str, str] | None, limit: int, *, category: str | None = None,
    ) -> list[asyncpg.Record]:
        async with self._connection() as connection:
            return await connection.fetch(f"""
                SELECT {_PANEL_OFFER_COLUMNS}
                FROM {_PANEL_STORES}
                JOIN products p ON p.chain = s.chain
                JOIN offers o ON o.product_key = p.product_key AND o.store_id = s.store_id
                JOIN {_OFFER_CARD_JOIN}
                WHERE {_PANEL_AVAILABLE}
                  AND ($10::text IS NULL OR {_PANEL_CATEGORY} = $10)
                  AND ($5::timestamptz IS NULL OR o.seen_at < $5
                       OR (o.seen_at = $5 AND (p.chain, o.store_id, p.product_key) > ($6::text, $7::text, $8::text)))
                ORDER BY o.seen_at DESC, p.chain, o.store_id, p.product_key
                LIMIT $9
                """, *zip(*locations), now, *(after or (None, None, None, None)), limit, category)

    async def panel_reviews(self, offers: Sequence[Offer], now: datetime) -> dict[int, asyncpg.Record]:
        if not offers:
            return {}
        keys = {offer.product_key for offer in offers}
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT product_key, review_mean, review_count, review_variant, review_observed_at
                FROM products
                WHERE product_key = ANY($1::text[]) AND review_mean IS NOT NULL
                  AND review_observed_at <= $2 AND review_observed_at > $3
                """, keys, now, now - timedelta(days=30))
        by_key = {row["product_key"]: row for row in rows}
        return {index: row for index, offer in enumerate(offers)
                if (row := by_key.get(offer.product_key)) is not None
                and row["review_variant"] == _review_variant(offer, " ".join(offer.title.casefold().split()))}

    async def product_bookmark_saved(self, key: str) -> bool:
        async with self._connection() as connection:
            return await connection.fetchval("SELECT EXISTS (SELECT FROM product_bookmarks WHERE product_key = $1)", key)

    async def save_product_bookmark(self, key: str, now: datetime) -> bool:
        async with self._connection() as connection:
            return await connection.fetchval("""
                WITH product AS (
                    SELECT product_key, title FROM products WHERE product_key = $1 FOR KEY SHARE
                ), saved AS (
                    INSERT INTO product_bookmarks (product_key, saved_at, title_snapshot)
                    SELECT product_key, $2, title FROM product
                    ON CONFLICT (product_key) DO NOTHING
                )
                -- Конкурентна вставка може бути ще невидимою для знімка цього запиту.
                SELECT EXISTS (SELECT FROM product)
                    OR EXISTS (SELECT FROM product_bookmarks WHERE product_key = $1)
                """, key, now)

    async def delete_product_bookmark(self, key: str) -> None:
        async with self._connection() as connection:
            await connection.execute("DELETE FROM product_bookmarks WHERE product_key = $1", key)

    async def product_bookmarks(
        self, locations: Sequence[tuple[str, str, PriceScope]], now: datetime,
    ) -> list[asyncpg.Record]:
        chains, store_ids, scopes = zip(*locations) if locations else ((), (), ())
        async with self._connection() as connection:
            return await connection.fetch(f"""
                SELECT b.product_key AS bookmark_key, b.saved_at, COALESCE(p.title, b.title_snapshot) AS bookmark_title,
                       {_PANEL_OFFER_COLUMNS}
                FROM product_bookmarks b
                LEFT JOIN products p ON p.product_key = b.product_key
                LEFT JOIN {_PANEL_STORES} ON s.chain = p.chain
                LEFT JOIN offers o ON o.product_key = b.product_key AND o.store_id = s.store_id AND {_PANEL_AVAILABLE}
                LEFT JOIN {_OFFER_CARD_JOIN}
                ORDER BY b.saved_at DESC, b.product_key
                """, chains, store_ids, scopes, now)

    async def panel_watch_offers(
        self, locations: Sequence[tuple[str, str, PriceScope]], now: datetime, keys: Collection[str],
    ) -> list[asyncpg.Record]:
        async with self._connection() as connection:
            return await connection.fetch(f"""
                SELECT {_PANEL_OFFER_COLUMNS}, ref.name AS store_name
                FROM {_PANEL_STORES}
                JOIN store_selection sel USING (chain, store_id)
                JOIN stores ref USING (chain, store_id)
                JOIN products p ON p.chain = s.chain
                JOIN offers o ON o.product_key = p.product_key AND o.store_id = s.store_id
                JOIN {_OFFER_CARD_JOIN}
                WHERE p.product_key = ANY($5::text[]) AND ref.gone_at IS NULL AND {_PANEL_AVAILABLE}
                """, *zip(*locations), now, keys)

    async def history_batch(
        self, scopes: Collection[ScopeKey], today: date, days: int | None = _ANALYSIS_HISTORY_DAYS, *,
        public_as_of: datetime | None = None, completed_only: bool = False, price_class: PriceClass | None = None,
    ) -> dict[ScopeKey, list[PricePoint]]:
        if not scopes:
            return {}
        retention_day = public_as_of.astimezone(KYIV).date() if public_as_of is not None else self._clock.today()
        async with self._connection() as connection:
            return await history_reader.read_batch(connection, scopes, today, days, retention_day=retention_day,
                                                   public_as_of=public_as_of, completed_only=completed_only,
                                                   price_class=price_class)

    async def panel_offer_peers(
        self, locations: Sequence[tuple[str, str, PriceScope]], now: datetime,
        identities: Sequence[tuple[str, str, str | None, str | None]], search_keys: Collection[str],
    ) -> list[asyncpg.Record]:
        async with self._connection() as connection:
            return await connection.fetch(f"""
                WITH stores AS (SELECT * FROM {_PANEL_STORES}),
                targets AS (
                    SELECT * FROM unnest($5::text[], $6::text[], $7::text[], $8::text[])
                        AS t(product_key, chain, ean, gtin)
                ), peers AS (
                    SELECT t.product_key AS target, p.product_key, p.chain
                    FROM targets t JOIN products p ON p.ean = t.gtin
                    WHERE p.chain <> t.chain AND p.product_key <> ALL($9::text[])
                    UNION
                    SELECT t.product_key, p.product_key, p.chain
                    FROM targets t
                    JOIN products source ON source.product_key = t.product_key AND source.ean IS NOT DISTINCT FROM t.ean
                    CROSS JOIN LATERAL (
                        SELECT b AS peer, checked_at FROM product_links WHERE a = t.product_key AND method = 'fuzzy'
                        UNION ALL
                        SELECT a, checked_at FROM product_links WHERE b = t.product_key AND method = 'fuzzy'
                    ) AS link
                    JOIN products p ON p.product_key = link.peer
                    JOIN stores s ON s.chain = p.chain
                    JOIN stores origin ON origin.chain = t.chain
                    WHERE (t.ean IS NULL OR p.ean IS NULL OR p.ean = t.ean)
                      AND EXISTS (
                          SELECT FROM product_match_checks c WHERE c.checked_at = link.checked_at AND (
                              (c.product_key, c.chain, c.store_id) = (t.product_key, p.chain, s.store_id)
                                  AND c.ean IS NOT DISTINCT FROM t.ean
                              OR (c.product_key, c.chain, c.store_id) = (p.product_key, t.chain, origin.store_id)
                                  AND c.ean IS NOT DISTINCT FROM p.ean
                          )
                      )
                )
                SELECT peers.target, p.chain, s.store_id, s.price_scope, p.product_key, p.product_id,
                       CASE WHEN p.product_key = ANY($9::text[]) THEN p.title ELSE card.title END AS title,
                       CASE WHEN p.product_key = ANY($9::text[]) THEN p.ean ELSE card.ean END AS ean,
                       o.price, o.stock, o.seen_at, o.unit_price, o.unit_price_unit, o.promotion_ends_at,
                       o.sale_kind, (o.seen_at IS NOT NULL AND {_PANEL_AVAILABLE}) AS available
                FROM peers
                JOIN products p USING (product_key, chain)
                JOIN stores s ON s.chain = p.chain
                LEFT JOIN offers o ON o.product_key = p.product_key AND o.store_id = s.store_id
                LEFT JOIN {_OFFER_CARD_JOIN}
                WHERE p.product_key = ANY($9::text[])
                   OR ({_PANEL_AVAILABLE} AND o.unit_price IS NOT NULL AND card.ean IS NOT DISTINCT FROM p.ean)
                """, *zip(*locations), now, *zip(*identities), search_keys)

    async def product_panel_image(self, chain: str, product_key: str, card_hash: str | None) -> str | None:
        async with self._connection() as connection:
            if card_hash is None:
                source = await connection.fetchval("""
                    SELECT image FROM products WHERE product_key = $1 AND chain = $2
                    """, product_key, chain)
            else:
                source = await connection.fetchval(f"""
                    SELECT {_PANEL_IMAGE} FROM catalog_cards card JOIN products p USING (product_key)
                    WHERE (p.chain, card.product_key, card.content_hash) = ($1, $2, $3)
                    """, chain, product_key, card_hash)
        return source if is_provider_cdn(source) else None

    async def product_panel_photo_keys(self, product_keys: Sequence[str]) -> set[str]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT product_key, image FROM products WHERE product_key = ANY($1::text[]) AND image IS NOT NULL
                """, product_keys)
        return {row["product_key"] for row in rows if is_provider_cdn(row["image"])}

    async def report_store_scan(self, store: Store, *, failed: bool) -> int:
        async with self._connection() as connection:
            return await connection.fetchval("""
                UPDATE store_selection SET fail_streak = CASE WHEN $3 THEN fail_streak + 1 ELSE 0 END
                WHERE chain = $1 AND store_id = $2
                RETURNING fail_streak
                """, store.chain, store.store_id, failed,
            ) or 0

    async def avrora_product_code(self, product_id: str) -> str | None:
        async with self._connection() as connection:
            return await connection.fetchval("""
                SELECT provider_data->>'product_code' FROM products WHERE chain = 'avrora' AND product_id = $1
                """, product_id)

    async def save_avrora_product_code(self, product_id: str, code: str) -> None:
        async with self._connection() as connection:
            await connection.execute("""
                UPDATE products SET provider_data = provider_data || jsonb_build_object('product_code', $2::text)
                WHERE chain = 'avrora' AND product_id = $1
                """, product_id, code)

    async def remember_products(self, offers: Sequence[Offer]) -> None:
        if offers:
            async with self._connection() as connection:
                await connection.executemany(_PRODUCT_UPSERT, (_product_values(o, o.seen_at, complete=False) for o in offers))

    async def record_observation_page(self, offers: Sequence[Offer], now: datetime) -> None:
        """Атомарно записати картки, пропозиції та денні точки публічної сторінки стеження."""
        if not offers:
            return
        # Порядок Unicode збігається з COLLATE "C" для ключів у базі UTF-8.
        ordered = sorted(offers, key=lambda offer: offer.product_key) if len(offers) > 1 else offers
        classified = any(category_for(offer.chain, offer.category) is not None for offer in ordered)
        async with self._connection() as connection, connection.transaction():
            # Однаковий із нічним записом порядок: реєстр → продукти → ціни → проєкція.
            registry = await pin_food_registry(connection) if classified else None
            package = await connection.fetchval(f"SELECT {_PACKAGE_HISTORY_SQL}")
            await self.prepare_price_write(connection, (now.astimezone(KYIV).date(),))
            await connection.executemany(_PRODUCT_UPSERT, (_product_values(offer, now, complete=True)
                                                           for offer in ordered))
            offer_values = (_offer_values(offer, now, origin="public") for offer in ordered)
            accepted = await connection.fetchmany(
                _OFFER_UPSERT + " RETURNING product_key, card_hash, $30::integer AS position",
                ((*values, position) for position, values in enumerate(offer_values)),
            )
            await clear_public_absences(connection, ordered, now)
            result = await history_storage.write_page(
                connection, (history_storage.watch_observation(offer, now, package=package) for offer in offers),
                retention_day=self._clock.today(),
            )
            cards = [(row["product_key"], row["card_hash"], ordered[row["position"]]) for row in accepted]
            await remember_public_display_keys(connection, cards)
            if registry is not None:
                await remember_offer_features(connection, cards, observed_at=now, registry=registry)
        if result.conflicts:
            LOGGER.warning("Конфлікт добових цін: %d точок, попередні пакети збережено.", len(result.conflicts))

    async def record_observation(self, offer: Offer, now: datetime, *, from_mcp: bool = False) -> Offer:
        if not from_mcp:
            await self.record_observation_page((offer,), now)
            return offer
        async with self._connection() as connection, connection.transaction():
            package = await connection.fetchval(f"SELECT {_PACKAGE_HISTORY_SQL}")
            point = history_storage.watch_observation(offer, now, from_mcp=True, package=package)
            offer = replace(offer, public_quantity=None, review=None, promo_from=None, promo_until=None)
            await self.prepare_price_write(connection, (point.day,))
            # Серіалізуємо резерв із публічною сторінкою, яка спочатку пише products.
            await connection.fetchval("SELECT 1 FROM products WHERE product_key = $1 FOR UPDATE", offer.product_key)
            public = await connection.fetchrow(f"""
                SELECT o.price, o.old_price, o.unit_price, o.unit_price_unit, o.weighted, o.sale_kind, o.pack_count,
                       o.stock, o.stock_qty, o.conditional_offer, o.promotion_ends_at, o.public_quantity,
                       o.promo_from, o.promo_until,
                       o.card_price, o.seen_at, card.title, card.brand, card.ean, card.size_value, card.size_unit,
                       card.url, card.image, card.category, card.explicit_package, card.explicit_pack_count
                FROM offers o JOIN {_OFFER_CARD_JOIN}
                WHERE o.product_key = $1 AND o.store_id = $2 AND o.price_origin = 'public'
                  AND o.not_found_since IS NULL AND o.seen_at <= $3
                  AND (o.seen_at AT TIME ZONE 'Europe/Kyiv')::date = $4
                """, offer.product_key, offer.store_id, now, point.day)
            if public is None:
                await connection.execute(_OFFER_UPSERT, *_offer_values(offer, now, origin="account"))
            else:
                retained = dict(public)
                retained["public_quantity"] = PublicQuantityOffer.from_record(retained["public_quantity"])
                retained["stock"] = public["stock"] if offer.stock == "unknown" else offer.stock
                retained["conditional_offer"] = offer.conditional_offer or public["conditional_offer"]
                retained["promotion_ends_at"] = offer.promotion_ends_at or public["promotion_ends_at"]
                offer = replace(offer, **retained)
            result = await history_storage.write_page(connection, (point,), retention_day=self._clock.today())
        if result.conflicts:
            LOGGER.warning("Конфлікт добових цін: %d точок, попередні пакети збережено.", len(result.conflicts))
        return offer

    async def record_personal_offer(self, chain: str, key: str, offer: PersonalOffer,
                                    now: datetime, connected_at: str) -> None:
        async with self._connection() as connection, connection.transaction():
            if await _same_account(connection, chain, connected_at):
                await connection.execute(_PERSONAL_UPSERT, *_personal_values(chain, key, offer, now))

    async def replace_personal_offers(self, chain: str, offers: Collection[tuple[str, PersonalOffer]],
                                      now: datetime, connected_at: str, *, keys: Sequence[str] | None = None) -> None:
        async with self._connection() as connection, connection.transaction():
            if not await _same_account(connection, chain, connected_at):
                return
            await connection.execute("""
                DELETE FROM personal_offers WHERE chain = $1 AND store_id IS NULL
                    AND ($2::text[] IS NULL OR product_key = ANY($2))
                """, chain, keys)
            if offers:
                await connection.executemany(_PERSONAL_UPSERT, (_personal_values(chain, key, offer, now)
                                                               for key, offer in offers))

    async def personal_offers(self, keys: Collection[str], *, for_recipe: bool = False) -> PersonalOffers:
        now = self._clock.now()
        cutoff = now - PERSONAL_AGE
        if not keys:
            return PersonalOffers(cutoff, frozenset(), {})
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT a.chain, a.state, a.expires_at, p.product_key, p.kind, p.price, p.auto_applied,
                       p.conditions, p.valid_until, p.store_id, p.fetched_at
                FROM chain_accounts a
                LEFT JOIN personal_offers p ON p.chain = a.chain AND p.product_key = ANY($1::text[])
                    AND p.fetched_at >= $2 AND (p.valid_until IS NULL OR p.valid_until > $3)
                WHERE a.secret IS NOT NULL AND a.state IN ('connected', 'error')
                ORDER BY p.kind
                """, keys, cutoff, now)
        connected = set()
        expires = {}
        offers = defaultdict(list)
        for row in rows:
            active = row["state"] == "connected"
            account_until = row["expires_at"] if for_recipe else None
            if account_until is not None:
                active = active and now < account_until
                if active:
                    expires[row["chain"]] = account_until
            if active:
                connected.add(row["chain"])
            if (key := row["product_key"]) is not None:
                until = row["valid_until"]
                if for_recipe:
                    until = min(bound for bound in (until, account_until, row["fetched_at"] + PERSONAL_AGE)
                                if bound is not None)
                offers[key].append(PersonalOffer(row["kind"], row["price"], active and row["auto_applied"],
                                                row["conditions"], until, row["store_id"]))
        return PersonalOffers(cutoff, frozenset(connected), offers, expires)

    async def record_availability(self, store_id: str, stocks: Mapping[str, tuple[Stock, Decimal | None]],
                                  started: datetime) -> None:
        if stocks:
            async with self._connection() as connection, connection.transaction():
                await connection.executemany("""
                    UPDATE offers SET stock = $3, stock_qty = $4
                    WHERE product_key = $1 AND store_id = $2 AND seen_at <= $5 AND not_found_since IS NULL
                    """, ((key, store_id, stock, qty, started) for key, (stock, qty) in stocks.items()))
                await record_public_availability(connection, store_id, stocks, started)

    async def mark_not_found(self, product_key: str, store_id: str, now: datetime) -> None:
        async with self._connection() as connection, connection.transaction():
            await record_public_absence(connection, product_key, store_id, now)
            await connection.execute("""
                UPDATE offers SET not_found_since = COALESCE(not_found_since, $3),
                    stock = 'out_of_stock', stock_qty = NULL
                WHERE product_key = $1 AND store_id = $2 AND seen_at <= $3
                """, product_key, store_id, now,
            )

    @asynccontextmanager
    async def iter_history(
        self, product_key: str, scope_id: str, today: date, days: int | None, *,
        include_package: bool = False, public_as_of: datetime | None = None, include_facts: bool = False,
        price_class: PriceClass | None = None,
    ) -> AsyncIterator[AsyncIterator[PricePoint]]:
        retention_day = public_as_of.astimezone(KYIV).date() if public_as_of is not None else self._clock.today()
        async with self._connection() as connection, connection.transaction(readonly=True):
            yield history_reader.iter_scope(connection, (product_key, scope_id), today, days,
                                            retention_day=retention_day, public_as_of=public_as_of,
                                            include_package=include_package, include_facts=include_facts,
                                            price_class=price_class)

    async def history_retention_days(self, scope: ScopeKey, now: datetime, today: date) -> int | None:
        async with self._connection() as connection:
            return await history_reader.scope_retention_days(connection, scope, now, today)

    async def package_history_enabled(self) -> bool:
        async with self._connection() as connection:
            return await connection.fetchval(f"SELECT {_PACKAGE_HISTORY_SQL}")

    async def package_watches(self, product_key: str | None = None) -> list[dict]:
        async with self._connection() as connection:
            rows = await history_reader.package_watches(connection, product_key, self._clock.today())
        return [dict(row) for row in rows]

    async def package_details(self, key: str, scope: str) -> dict | None:
        chain = key.partition(":")[0]
        async with self._connection() as connection, connection.transaction(isolation="repeatable_read", readonly=True):
            if not await connection.fetchval(f"SELECT {_PACKAGE_HISTORY_SQL}"):
                return None
            rows = await history_reader.read_package_rows(connection, key, scope, self._clock.today())
            decisions = {(row["before_gtin"], row["after_gtin"], row["evidence"]): row["decision"]
                         for row in await connection.fetch("""
                SELECT before_gtin, after_gtin, evidence, decision FROM package_decisions
                WHERE chain = $1 AND scope_id = $2
                """, chain, scope)}
        return package_view(key, rows, decisions)

    async def decide_package_pair(self, key: str, scope: str, before: str, after: str, evidence: str,
                                  decision: str) -> bool:
        chain = key.partition(":")[0]
        async with self._connection() as connection, connection.transaction():
            rows = await history_reader.read_package_rows(connection, key, scope, self._clock.today())
            if not any((pair["before_gtin"], pair["after_gtin"], pair["evidence"]) == (before, after, evidence)
                       for pair in package_view(key, rows, {})["candidates"]):
                return False
            return bool(await connection.fetchval(f"""
                INSERT INTO package_decisions (chain, scope_id, before_gtin, after_gtin, evidence, decision)
                SELECT $1, $2, $3, $4, $5, $6 WHERE {_PACKAGE_HISTORY_SQL}
                ON CONFLICT (chain, scope_id, before_gtin, after_gtin, evidence) DO UPDATE SET decision = EXCLUDED.decision
                RETURNING true
                """, chain, scope, before, after, evidence, decision,
            ))

    async def _manual_watch_source(self, connection: asyncpg.Connection, watch: asyncpg.Record,
                                   now: datetime) -> dict:
        await connection.execute("""
            INSERT INTO watch_sources (watch_id, source, ref, added_at)
            VALUES ($1, 'manual', '', $2) ON CONFLICT DO NOTHING
            """, watch["id"], now,
        )
        sources = await connection.fetchval("""
            SELECT array_agg(DISTINCT source ORDER BY source) FROM watch_sources WHERE watch_id = $1
            """, watch["id"],
        )
        return {**watch, "sources": sources}

    async def add_need_watch(self, title: str, query_norm: str, now: datetime) -> dict:
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            watch = await connection.fetchrow(f"""
                INSERT INTO watches (kind, title, query_norm, created_at)
                VALUES ('need', $1, $2, $3)
                ON CONFLICT (query_norm) DO UPDATE SET {_REACTIVATE_NEED}
                RETURNING id, kind, title, product_key
                """, title, query_norm, now,
            )
            return await self._manual_watch_source(connection, watch, now)

    async def _lock_watch_lifecycle(self, connection: asyncpg.Connection) -> None:
        await connection.execute("SELECT pg_advisory_xact_lock(hashtext($1), hashtext('watches'))", self._schema)

    async def recent_receipts(self, since: date, today: date) -> list[dict]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT r.source, r.chain, r.store_id, p.day,
                       jsonb_agg(jsonb_build_object(
                           'title', p.title, 'qty', p.qty, 'price', p.price, 'total', p.total,
                           'product_key', p.product_key, 'chain_product_id', p.chain_product_id
                       ) ORDER BY p.line_no) AS items
                FROM purchases p JOIN receipts r ON r.id = p.receipt_id
                WHERE p.day BETWEEN $1 AND $2
                GROUP BY r.id, p.day
                ORDER BY p.day DESC, r.imported_at DESC, r.id
                """, since, today)
        return [{**row, "day": row["day"].isoformat()} for row in rows]

    async def import_receipt(
        self, receipt: Receipt, *, source: str = "text", receipt_url: str | None = None,
    ) -> tuple[str, bool, Sequence[ReceiptItem]]:
        return await self._import_receipt(receipt, source, checkbox_receipt_id(receipt_url))

    async def import_account_receipt(self, receipt: AccountReceipt) -> tuple[str, bool, Sequence[ReceiptItem]]:
        return await self._import_receipt(receipt, f"account:{receipt.chain}", checkbox_receipt_id(receipt.receipt_url))

    async def _import_receipt(
        self, receipt: Receipt | AccountReceipt, source: str, checkbox_id: str | None,
    ) -> tuple[str, bool, Sequence[ReceiptItem]]:
        now = self._clock.now()
        today = now.astimezone(KYIV).date()
        if isinstance(receipt, AccountReceipt):
            chain, store_id, external_id = receipt.chain, receipt.store_id, receipt.external_id
            fiscal_key = receipt.fiscal_key.strip().upper() if receipt.fiscal_key else None
            receipt_id = f"fiscal:{fiscal_key}" if fiscal_key else f"{source}:{external_id}"
            digest = None
        else:
            chain = store_id = None
            external_id = checkbox_id
            receipt_id, fiscal_key, digest = receipt.id, receipt.fiscal_key, receipt.hash
        aliases = []
        if external_id is not None:
            aliases.append((source, external_id))
        if checkbox_id is not None and source != "checkbox":
            aliases.append(("checkbox", checkbox_id))

        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            existing = await connection.fetchval("""
                SELECT id FROM (
                    SELECT receipt_id AS id, 0 AS priority FROM receipt_external_ids
                    WHERE (source = $4 AND external_id = $5) OR (source = 'checkbox' AND external_id = $6)
                    UNION ALL
                    SELECT id, 1 FROM receipts WHERE id = $1 OR fiscal_key = $2 OR hash = $3
                ) matches
                ORDER BY priority, (id = $1) DESC, id LIMIT 1
                """, receipt_id, fiscal_key, digest, source, external_id, checkbox_id)
            if existing is None:
                await connection.execute("""
                    INSERT INTO receipts (id, fiscal_key, hash, imported_at, store_text,
                                          source, chain, store_id, external_id)
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                    """, receipt_id, fiscal_key, digest, now, receipt.store_text, source, chain, store_id, external_id)
            elif fiscal_key is not None or digest is not None:
                # Нове джерело може доповнити ключі, яких перше джерело не мало.
                await connection.execute("""
                    UPDATE receipts r SET fiscal_key = COALESCE(r.fiscal_key, $2), hash = COALESCE(r.hash, $3)
                    WHERE r.id = $1
                      AND ((r.fiscal_key IS NULL AND $2::text IS NOT NULL) OR (r.hash IS NULL AND $3::text IS NOT NULL))
                      AND NOT EXISTS (SELECT FROM receipts other WHERE other.id <> $1
                                      AND (other.fiscal_key = $2 OR other.hash = $3))
                    """, existing, fiscal_key, digest)
            if aliases:
                await connection.executemany("""
                    INSERT INTO receipt_external_ids (source, external_id, receipt_id)
                    VALUES ($1, $2, $3) ON CONFLICT DO NOTHING
                    """, ((alias_source, alias_id, existing or receipt_id) for alias_source, alias_id in aliases))
            if existing is not None:
                rows = await connection.fetch("""
                    SELECT title, qty, price, total FROM purchases WHERE receipt_id = $1 ORDER BY line_no
                    """, existing)
                return existing, True, [ReceiptItem(*row) for row in rows]

            exact = {}
            if isinstance(receipt, AccountReceipt):
                skus = {item.chain_product_id for item in receipt.items if item.chain_product_id is not None}
                if skus:
                    exact = dict(await connection.fetch("""
                        SELECT product_id, product_key FROM products
                        WHERE chain = $1 AND product_id = ANY($2::text[])
                        """, chain, list(skus)))
            needs, products = [], {}
            if any(not isinstance(item, AccountItem) or item.chain_product_id not in exact for item in receipt.items):
                needs = [NeedQuery(title) for title, in await connection.fetch("""
                    SELECT title FROM watches w WHERE kind = 'need'
                      AND (dismissed OR EXISTS (SELECT FROM watch_sources WHERE watch_id = w.id))
                    """)]
                for key, title in await connection.fetch("""
                    SELECT DISTINCT p.product_key, p.title FROM watch_products wp
                    JOIN products p USING (product_key) JOIN watches w ON w.id = wp.watch_id
                    WHERE w.kind = 'product' AND NOT w.dismissed AND wp.role <> 'excluded'
                      AND EXISTS (SELECT FROM watch_sources WHERE watch_id = w.id)
                    ORDER BY p.product_key
                    """):
                    products.setdefault(title_key(title), key)

            day = receipt.day or today
            positions = []
            unmatched = {}
            for index, item in enumerate(receipt.items):
                normalized, need = title_key(item.title), purchase_name(item.title)
                sku = item.chain_product_id if isinstance(item, AccountItem) else None
                key = exact.get(sku) or products.get(normalized)
                positions.append((receipt_id, index, day, item.title, normalized, need.normalized,
                                  item.qty, item.price, item.total, key, sku))
                if key is None and need.normalized and not any(n.matches(item.title) for n in needs):
                    unmatched[need.normalized] = need
            await connection.executemany("""
                INSERT INTO purchases (receipt_id, line_no, day, title, title_norm, title_key,
                                       qty, price, total, product_key, chain_product_id)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """, positions)
            cutoff = today - timedelta(days=LEARNING_DAYS)
            if unmatched and cutoff <= day <= today:
                eligible = await connection.fetch("""
                    SELECT title_key FROM purchases
                    WHERE title_key = ANY($1::text[]) AND day BETWEEN $2 AND $3
                    GROUP BY title_key HAVING count(DISTINCT receipt_id) >= 2 ORDER BY title_key
                    """, list(unmatched), cutoff, today)
                await connection.executemany("""
                    WITH learned AS (
                        INSERT INTO watches (kind, title, query_norm, created_at)
                        VALUES ('need', $1, $2, $3)
                        ON CONFLICT (query_norm) DO NOTHING
                        RETURNING id
                    )
                    INSERT INTO watch_sources (watch_id, source, ref, added_at)
                    SELECT id, 'receipt', $4, $3 FROM learned
                    UNION ALL
                    SELECT id, 'receipt', $4, $3 FROM watches WHERE query_norm = $2 AND NOT dismissed
                    ON CONFLICT DO NOTHING
                    """, ((unmatched[key].title, key, now, receipt_id) for key, in eligible))
        return receipt_id, False, receipt.items

    async def purchases_for(self, watch_ids: Collection[int], today: date) -> dict[int, list[Purchase]]:
        if not watch_ids:
            return {}
        async with self._connection() as connection:
            bought = [Purchase(*row) for row in await connection.fetch("""
                SELECT title, title_norm, title_key, day, price, product_key FROM purchases WHERE day <= $1
                """, today)]
            if not bought:
                return {}
            watches = await connection.fetch("""
                SELECT w.id, w.kind, w.title, ARRAY(
                    SELECT p.title FROM watch_products wp JOIN products p USING (product_key)
                    WHERE wp.watch_id = w.id AND wp.role <> 'excluded'
                ), ARRAY(
                    SELECT wp.product_key FROM watch_products wp
                    WHERE wp.watch_id = w.id AND wp.role <> 'excluded'
                )
                FROM watches w WHERE w.id = ANY($1::bigint[]) AND NOT w.dismissed
                """, list(watch_ids))
        results = {}
        for watch_id, kind, title, titles, keys in watches:
            if kind == "need":
                need = NeedQuery(title)
                results[watch_id] = [row for row in bought if need.matches(row.title)]
            else:
                names, keys = {title_key(value) for value in titles}, set(keys)
                results[watch_id] = [row for row in bought if row.product_key in keys or row.title_norm in names]
        return results

    async def sync_shopping(self, needs: Mapping[str, str], now: datetime) -> None:
        queries = list(needs)
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            # Після зникнення видалену потребу можна відновити наступною появою в todo.
            await connection.execute("""
                UPDATE watches SET dismissed_in_todo = false
                WHERE dismissed_in_todo IS TRUE AND NOT (query_norm = ANY($1::text[]))
                """, queries,
            )
            await connection.execute("""
                DELETE FROM watch_sources ws USING watches w
                WHERE ws.watch_id = w.id AND ws.source = 'todo' AND NOT (w.query_norm = ANY($1::text[]))
                """, queries,
            )
            if needs:
                await connection.execute(f"""
                    WITH active AS (
                        INSERT INTO watches (kind, title, query_norm, created_at)
                        SELECT 'need', title, query, $3
                        FROM unnest($1::text[], $2::text[]) AS incoming(query, title)
                        ON CONFLICT (query_norm) DO UPDATE SET {_REACTIVATE_NEED}
                        WHERE NOT watches.dismissed OR watches.dismissed_in_todo IS FALSE
                        RETURNING id
                    )
                    INSERT INTO watch_sources (watch_id, source, ref, added_at)
                    SELECT id, 'todo', '', $3 FROM active ON CONFLICT DO NOTHING
                    """, queries, list(needs.values()), now,
                )

    async def due_needs(self, before: Mapping[str, datetime]) -> list[DueNeed]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT w.id, w.title, w.candidate_unit, ARRAY(
                    SELECT wp.product_key FROM watch_products wp WHERE wp.watch_id = w.id AND wp.role = 'excluded'
                ), w.candidate_revision, array_agg(due.chain), ARRAY(
                    SELECT DISTINCT p.chain FROM watch_products wp JOIN products p USING (product_key)
                    JOIN store_selection ss ON ss.chain = p.chain
                    JOIN stores s ON s.chain = ss.chain AND s.store_id = ss.store_id
                    WHERE wp.watch_id = w.id AND wp.role = 'candidate' AND s.gone_at IS NULL
                )
                FROM watches w
                CROSS JOIN unnest($1::text[], $2::timestamptz[]) AS due(chain, cutoff)
                LEFT JOIN settings c ON c.key = 'need_checks.' || w.id::text
                    AND (c.value->>'revision')::int = w.candidate_revision
                WHERE w.kind = 'need' AND NOT w.dismissed
                  AND coalesce(greatest((c.value->'checks'->>due.chain)::timestamptz, w.candidates_checked_at)
                               <= due.cutoff, true)
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                GROUP BY w.id
                ORDER BY w.id
                """, list(before), list(before.values()),
            )
        return [DueNeed(*row) for row in rows]

    async def replace_need_candidates(self, need: DueNeed, unit: str | None, offers: Sequence[Offer],
                                      keep: Collection[str], checked: Collection[str], now: datetime,
                                      *, complete: bool) -> None:
        watch_id = need.watch_id
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            # Пошук, розпочатий до зміни магазинів чи джерел, не скасовує новий підбір.
            updated = await connection.fetchval("""
                UPDATE watches SET candidates_checked_at = CASE WHEN $5 THEN $3 ELSE candidates_checked_at END,
                                   candidate_unit = $2
                WHERE id = $1 AND candidate_revision = $4 AND NOT dismissed
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = watches.id)
                RETURNING id
                """, watch_id, unit, now, need.revision, complete,
            )
            if updated is None:
                return
            await connection.execute("""
                INSERT INTO settings (key, value) VALUES ($1, $2)
                ON CONFLICT (key) DO UPDATE SET value = CASE
                    WHEN settings.value->'revision' = EXCLUDED.value->'revision'
                    THEN jsonb_set(EXCLUDED.value, '{checks}', (settings.value->'checks') || (EXCLUDED.value->'checks'))
                    ELSE EXCLUDED.value END
                """, f"need_checks.{watch_id}", {"revision": need.revision,
                                                 "checks": dict.fromkeys(checked, now.isoformat())},
            )
            keys = [offer.product_key for offer in offers]
            await connection.execute("""
                DELETE FROM watch_products wp USING products p
                WHERE wp.watch_id = $1 AND wp.role = 'candidate' AND wp.product_key = p.product_key
                  AND NOT (wp.product_key = ANY($2::text[]) OR p.chain = ANY($3::text[]))
                """, watch_id, keys, keep,
            )
            if offers:
                await connection.executemany(_PRODUCT_UPSERT,
                                             (_product_values(offer, now, complete=False) for offer in offers))
                await connection.execute("""
                    INSERT INTO watch_products (watch_id, product_key, role, refreshed_at)
                    SELECT $1, key, 'candidate', $3 FROM unnest($2::text[]) AS key
                    ON CONFLICT (watch_id, product_key) DO UPDATE SET refreshed_at = EXCLUDED.refreshed_at
                    WHERE watch_products.role = 'candidate'
                    """, watch_id, keys, now,
                )

    async def reject_watch_match(self, watch_id: int, key: str, now: datetime) -> bool:
        async with self._connection() as connection, connection.transaction():
            active = await connection.fetchval("""
                SELECT id FROM watches WHERE id = $1 AND NOT dismissed
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = watches.id)
                FOR UPDATE
                """, watch_id,
            )
            if active is None:
                return False
            role = await connection.fetchval("""
                SELECT role FROM watch_products WHERE watch_id = $1 AND product_key = $2
                """, watch_id, key,
            )
            if role in ("candidate", "match"):
                await connection.execute("""
                    UPDATE watch_products SET role = 'excluded', refreshed_at = $3
                    WHERE watch_id = $1 AND product_key = $2
                    """, watch_id, key, now,
                )
                await connection.execute("UPDATE watches SET best = NULL, best_habitual = NULL WHERE id = $1", watch_id)
            return role in ("candidate", "match", "excluded")

    async def add_product_watch(self, product_key: str, now: datetime) -> dict | None:
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            watch = await connection.fetchrow("""
                INSERT INTO watches (kind, title, product_key, created_at)
                SELECT 'product', title, product_key, $2 FROM products WHERE product_key = $1
                ON CONFLICT (product_key) DO UPDATE SET dismissed = false
                RETURNING id, kind, title, product_key
                """, product_key, now,
            )
            if watch is None:
                return None
            await connection.execute("""
                INSERT INTO watch_products (watch_id, product_key, role, refreshed_at)
                VALUES ($1, $2, 'self', $3) ON CONFLICT (watch_id, product_key) DO NOTHING
                """, watch["id"], product_key, now,
            )
            return await self._manual_watch_source(connection, watch, now)

    async def dismiss_watch(self, watch_id: int) -> bool:
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            found = await connection.fetchval("""
                UPDATE watches SET dismissed = true, best = NULL, best_habitual = NULL,
                    dismissed_in_todo = (
                        SELECT true FROM watch_sources WHERE watch_id = $1 AND source = 'todo' LIMIT 1
                    )
                WHERE id = $1 AND NOT dismissed RETURNING id
                """, watch_id,
            )
            if found is not None:
                await connection.execute("DELETE FROM watch_sources WHERE watch_id = $1", watch_id)
        return found is not None

    async def product_identity(self, key: str) -> tuple[str, str, str | None] | None:
        async with self._connection() as connection:
            row = await connection.fetchrow("SELECT chain, product_id, ean FROM products WHERE product_key = $1", key)
        return tuple(row) if row is not None else None

    async def search_review_metadata(self, offer: Offer) -> asyncpg.Record | None:
        async with self._connection() as connection:
            return await connection.fetchrow("""
                SELECT p.ean, p.title, p.size_value, p.size_unit,
                       CASE WHEN o.seen_at >= $3 THEN o.unit_price_unit ELSE $4 END AS unit_price_unit,
                       CASE WHEN o.seen_at >= $3 THEN o.weighted ELSE $5 END AS weighted,
                       CASE WHEN o.seen_at >= $3 THEN o.pack_count ELSE $6 END AS pack_count
                FROM products p
                LEFT JOIN offers o ON o.product_key = p.product_key AND o.store_id = $2
                WHERE p.product_key = $1 AND (o.not_found_since IS NULL OR o.not_found_since < $3)
                  AND (o.seen_at IS NULL OR o.seen_at < $3 OR o.stock IN ('in_stock', 'running_out'))
                """, offer.product_key, offer.store_id, offer.seen_at, offer.unit_price_unit, offer.weighted,
                offer.pack_count)

    async def products_by_key(self, keys: Sequence[str]) -> dict[str, asyncpg.Record]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT product_key, chain, product_id, title, url, image, category
                FROM products WHERE product_key = ANY($1::text[])
                """, keys)
        return {row["product_key"]: row for row in rows}

    async def product_brands(self, chains: Sequence[str]) -> list[str]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT DISTINCT brand FROM products WHERE brand IS NOT NULL AND chain = ANY($1::text[])
                """, chains)
        return [row["brand"] for row in rows]

    async def due_product_matches(self, stores: Sequence[Store], before: datetime, scope: CollectionScope
                                  ) -> list[tuple[ProductIdentity, str]]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT p.product_key, p.ean, p.title, p.brand, p.size_value, p.size_unit, s.chain, p.chain, p.category
                FROM watches w JOIN products p USING (product_key)
                CROSS JOIN unnest($1::text[], $2::text[]) s(chain, store_id)
                LEFT JOIN product_match_checks c ON c.product_key = p.product_key AND c.chain = s.chain
                WHERE NOT w.dismissed AND p.chain <> s.chain
                  AND (p.ean IS NOT NULL OR p.chain = 'atb')
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                  AND (c.checked_at IS NULL OR c.checked_at <= $3
                       OR c.store_id <> s.store_id OR c.ean IS DISTINCT FROM p.ean)
                ORDER BY p.product_key, s.chain
                """, [s.chain for s in stores], [s.store_id for s in stores], before,
            )
        return [(ProductIdentity(*row[:6]), row[6]) for row in rows if scope.includes_native(row[7], row[8])]

    async def link_products(self, source: ProductIdentity, store: Store, match: Offer | None, now: datetime,
                            *, score: Decimal | None = None) -> None:
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            if match is not None:
                a, b = sorted((source.key, match.product_key))
                await connection.execute("""
                    DELETE FROM product_links
                    WHERE method = 'fuzzy' AND (
                        (a = $1 AND b <> $2 AND split_part(b, ':', 1) = $3) OR
                        (b = $1 AND a <> $2 AND split_part(a, ':', 1) = $3)
                    )
                    """, source.key, match.product_key, store.chain,
                )
                await connection.execute("""
                    INSERT INTO product_links (a, b, method, score, checked_at)
                    VALUES ($1, $2, $3, $4, $5)
                    ON CONFLICT (a, b) DO UPDATE SET
                        method = EXCLUDED.method, score = EXCLUDED.score, checked_at = EXCLUDED.checked_at
                    WHERE product_links.method = 'fuzzy' OR EXCLUDED.method = 'ean'
                    """, a, b, "ean" if score is None else "fuzzy", 1 if score is None else score, now,
                )
            await connection.execute("""
                INSERT INTO product_match_checks (product_key, chain, store_id, ean, checked_at)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (product_key, chain) DO UPDATE SET store_id = EXCLUDED.store_id,
                    ean = EXCLUDED.ean, checked_at = EXCLUDED.checked_at
                """, source.key, store.chain, store.store_id, source.ean, now,
            )

    async def sync_watch_matches(self, scope: CollectionScope) -> None:
        async with self._connection() as connection, connection.transaction():
            await self._lock_watch_lifecycle(connection)
            # Зникнення товару з магазину не спростовує збіг артикулів; зміна штрихкоду спростовує.
            await connection.execute("""
                DELETE FROM product_links l USING products p, products q
                WHERE l.a = p.product_key AND l.b = q.product_key
                  AND ((l.method = 'ean' AND p.ean IS DISTINCT FROM q.ean)
                       OR (l.method = 'ean' AND p.ean IS NULL)
                       OR (l.method = 'fuzzy' AND p.ean <> q.ean))
                """,
            )
            await connection.execute("""
                DELETE FROM watch_products wp USING watches w
                WHERE wp.watch_id = w.id AND w.kind = 'product' AND wp.role = 'match'
                  AND NOT EXISTS (
                    SELECT FROM product_links l WHERE (l.a = w.product_key AND l.b = wp.product_key)
                                                    OR (l.b = w.product_key AND l.a = wp.product_key)
                )
                """,
            )
            await connection.execute("""
                INSERT INTO watch_products (watch_id, product_key, role, refreshed_at)
                SELECT w.id, matches.product_key, 'match', matches.checked_at
                FROM watches w
                JOIN LATERAL (
                    SELECT b AS product_key, checked_at FROM product_links WHERE a = w.product_key
                    UNION ALL
                    SELECT a AS product_key, checked_at FROM product_links WHERE b = w.product_key
                ) matches ON true
                JOIN products origin ON origin.product_key = w.product_key
                JOIN products candidate ON candidate.product_key = matches.product_key
                WHERE NOT w.dismissed AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                  AND ($1::jsonb IS NULL OR (($1->origin.chain) ? origin.category
                                       AND ($1->candidate.chain) ? candidate.category))
                ON CONFLICT (watch_id, product_key) DO UPDATE SET refreshed_at = EXCLUDED.refreshed_at
                WHERE watch_products.role = 'match' AND watch_products.refreshed_at < EXCLUDED.refreshed_at
                """, scope.native_categories(),
            )

    async def watchlist(self, chains: Collection[str]) -> list[dict]:
        async with self._connection() as connection:
            rows = await connection.fetch(f"""
                SELECT w.id, w.kind, w.title, w.product_key, source_set.sources,
                    p.chain, p.product_id, card.brand, card.size_value, card.size_unit, card.ean,
                    CASE WHEN o.product_key IS NULL THEN p.url ELSE card.url END AS url,
                    CASE WHEN o.product_key IS NULL THEN p.image ELSE card.image END AS image, card.category,
                    o.store_id, o.price, o.old_price, o.unit_price, o.unit_price_unit, o.stock, o.stock_qty,
                    o.conditional_offer, o.seen_at, o.not_found_since, o.promotion_ends_at, o.card_price,
                    o.promo_from, o.promo_until,
                    winners.payload AS winners,
                    ARRAY(
                        SELECT jsonb_build_object('product_key', cp.product_key, 'title', cp.title, 'brand', cp.brand,
                            'url', cp.url, 'image', cp.image)
                        FROM watch_products wp JOIN products cp USING (product_key)
                        JOIN store_selection cs ON cs.chain = cp.chain
                        JOIN stores sr ON (sr.chain, sr.store_id) = (cs.chain, cs.store_id) AND sr.gone_at IS NULL
                        WHERE wp.watch_id = w.id AND cp.chain = ANY($1::text[])
                          AND wp.role = CASE WHEN w.kind = 'need' THEN 'candidate' ELSE 'match' END
                        ORDER BY cp.title, cp.product_key
                    ) AS alternatives
                FROM watches w LEFT JOIN products p USING (product_key)
                JOIN LATERAL (
                    SELECT array_agg(DISTINCT source ORDER BY source) AS sources
                    FROM watch_sources WHERE watch_id = w.id HAVING count(*) > 0
                ) source_set ON true
                LEFT JOIN store_selection s ON s.chain = p.chain AND s.chain = ANY($1::text[])
                LEFT JOIN offers o ON o.product_key = p.product_key AND o.store_id = s.store_id
                LEFT JOIN {_OFFER_CARD_JOIN}
                LEFT JOIN LATERAL (
                    SELECT jsonb_object_agg(slot, payload || CASE WHEN latest.product_key IS NOT NULL
                        THEN jsonb_build_object('stock', latest.stock, 'stock_qty', latest.stock_qty)
                        ELSE '{{}}'::jsonb END) AS payload
                    FROM (VALUES ('best', w.best), ('best_habitual', w.best_habitual)) AS outcome(slot, payload)
                    JOIN watch_products wp ON wp.watch_id = w.id AND wp.product_key = payload->>'product_key'
                        AND wp.role <> 'excluded'
                    JOIN store_selection chosen ON chosen.chain = payload->>'chain'
                        AND chosen.chain = ANY($1::text[]) AND chosen.store_id = payload->>'store_id'
                    JOIN stores ref ON (ref.chain, ref.store_id) = (chosen.chain, chosen.store_id) AND ref.gone_at IS NULL
                    LEFT JOIN offers latest ON latest.product_key = wp.product_key AND latest.store_id = chosen.store_id
                ) winners ON true
                WHERE NOT w.dismissed ORDER BY w.id
                """, chains,
            )
        watch_fields = ("id", "kind", "title", "product_key", "sources", "url", "image")
        result = []
        for row in rows:
            winners = row["winners"] or {}
            best = winners.get("best")
            if best is None and row["store_id"] is not None:
                best = {key: row[key] for key in row.keys()
                        if key not in ("id", "kind", "sources", "winners", "alternatives")
                        and (key != "promotion_ends_at" or row[key] is not None)}
            result.append({**{key: row[key] for key in watch_fields}, "best": best,
                           "best_habitual": winners.get("best_habitual"),
                           ("candidates" if row["kind"] == "need" else "matches"): row["alternatives"]})
        return result

    async def active_watch_products(
        self, scope: CollectionScope | None = None, *, allow_out_of_scope_manual: bool = True,
    ) -> list[tuple[str, str, str, dict[int, str | None]]]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT p.chain, p.product_key, p.product_id, p.category,
                    w.id, w.candidate_unit, w.product_key = p.product_key AND EXISTS (
                        SELECT FROM watch_sources ws WHERE ws.watch_id = w.id AND ws.source = 'manual'
                    ) AS explicit
                FROM watch_products wp JOIN products p USING (product_key) JOIN watches w ON w.id = wp.watch_id
                WHERE wp.role <> 'excluded' AND NOT w.dismissed
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                ORDER BY p.chain, p.product_key, w.id
                """,
            )
        active = {}
        for chain, key, ref, category, watch, unit, explicit in rows:
            if scope is None or (explicit and allow_out_of_scope_manual) or scope.includes_native(chain, category):
                active.setdefault((chain, key, ref), {})[watch] = unit
        return [(*product, watches) for product, watches in active.items()]

    async def manual_product_watches(self) -> dict[str, set[int]]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT w.product_key, w.id FROM watches w WHERE NOT w.dismissed AND w.product_key IS NOT NULL
                  AND EXISTS (SELECT FROM watch_sources s WHERE s.watch_id = w.id AND s.source = 'manual')
                """)
        watches = defaultdict(set)
        for key, watch_id in rows:
            watches[key].add(watch_id)
        return watches

    async def plan_watch_keys(self, queries: Sequence[str], keys: Sequence[str]) -> dict[tuple[str, str], tuple[str, ...]]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                WITH active AS (
                    SELECT id, query_norm, product_key FROM watches w WHERE NOT dismissed
                    AND EXISTS (SELECT FROM watch_sources s WHERE s.watch_id = w.id)
                )
                SELECT 'query' AS kind, a.query_norm AS ref,
                       ARRAY(SELECT wp.product_key FROM watch_products wp
                             WHERE wp.watch_id = a.id AND wp.role <> 'excluded' ORDER BY wp.product_key) AS keys
                FROM active a WHERE a.query_norm = ANY($1::text[])
                UNION ALL
                SELECT 'product_key', a.product_key,
                       ARRAY(SELECT wp.product_key FROM watch_products wp
                             WHERE wp.watch_id = a.id AND wp.role <> 'excluded' ORDER BY wp.product_key)
                FROM active a WHERE a.product_key = ANY($2::text[])
                UNION ALL
                SELECT DISTINCT 'product_key', wp.product_key, ARRAY[wp.product_key]
                FROM watch_products wp JOIN active a ON a.id = wp.watch_id
                WHERE wp.product_key = ANY($2::text[]) AND wp.role <> 'excluded'
                  AND NOT EXISTS (SELECT FROM active source WHERE source.product_key = wp.product_key)
                """, queries, keys,
            )
        return {(kind, ref): tuple(found) for kind, ref, found in rows}

    async def recipe_watch_products(self, queries: Sequence[str]) -> dict[str, dict[str, str]]:
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT w.query_norm, wp.product_key, wp.role
                FROM watches w JOIN watch_products wp ON wp.watch_id = w.id
                WHERE w.query_norm = ANY($1::text[]) AND NOT w.dismissed
                    AND EXISTS (SELECT FROM watch_sources s WHERE s.watch_id = w.id)
                """, queries)
        result: dict[str, dict[str, str]] = defaultdict(dict)
        for query, key, role in rows:
            result[query][key] = role
        return result

    async def recipe_input_revision(self, keys: Sequence[str], chains: Sequence[str],
                                    queries: Sequence[str]) -> tuple[str, ...]:
        # Версії поточних рядків, не історія. Не читаємо облікові дані акаунтів.
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT token FROM (
                    SELECT 'settings:' || key || ':' || xmin::text AS token FROM settings
                    WHERE key IN ('discovery', 'policy_revision')
                    UNION ALL
                    SELECT 'store:' || chain || ':' || xmin::text FROM store_selection WHERE chain = ANY($2::text[])
                    UNION ALL
                    SELECT 'account:' || chain || ':' || xmin::text FROM chain_accounts WHERE chain = ANY($2::text[])
                    UNION ALL
                    SELECT 'product:' || product_key || ':' || md5((to_jsonb(p) - 'provider_data')::text)
                    FROM products p WHERE product_key = ANY($1::text[])
                    UNION ALL
                    SELECT 'watch:' || w.id || ':' || w.xmin::text || ':' || coalesce(wp.product_key, '') ||
                        ':' || coalesce(wp.xmin::text, '') || ':' || coalesce(ws.xmin::text, '')
                    FROM watches w LEFT JOIN watch_products wp ON wp.watch_id = w.id
                    LEFT JOIN watch_sources ws ON ws.watch_id = w.id WHERE w.query_norm = ANY($3::text[])
                    UNION ALL
                    SELECT 'offer:' || product_key || ':' || store_id || ':' || xmin::text
                    FROM offers WHERE product_key = ANY($1::text[])
                    UNION ALL
                    SELECT 'personal:' || product_key || ':' || kind || ':' || coalesce(store_id, '') || ':' || xmin::text
                    FROM personal_offers WHERE product_key = ANY($1::text[])
                ) versions ORDER BY token
                """, keys, chains, queries)
        return tuple(row["token"] for row in rows)

    async def recipe_offer_keys(self, stores: Sequence[Store], earliest: datetime) -> tuple[str, ...]:
        if not stores:
            return ()
        async with self._connection() as connection:
            rows = await connection.fetch("""
                SELECT DISTINCT o.product_key FROM offers o JOIN products p USING (product_key)
                JOIN unnest($1::text[], $2::text[]) s(chain, store_id)
                    ON (s.chain, s.store_id) = (p.chain, o.store_id)
                WHERE o.not_found_since IS NULL AND o.seen_at > $3
                  AND o.stock IN ('in_stock', 'running_out') AND (o.stock_qty IS NULL OR o.stock_qty > 0)
                ORDER BY o.product_key
                """, [s.chain for s in stores], [s.store_id for s in stores], earliest)
        return tuple(row["product_key"] for row in rows)

    async def plan_offers(self, keys: Sequence[str], stores: Sequence[Store],
                          scopes: Mapping[str, PriceScope]) -> dict[tuple[str, str, str], Offer]:
        if not keys or not stores:
            return {}
        async with self._connection() as connection:
            rows = await connection.fetch(f"""
                SELECT p.product_key, p.chain, p.product_id, card.title, card.brand, card.size_value, card.size_unit,
                       card.ean, card.url, card.image, card.category,
                       s.store_id, s.price_scope, s.pickup_mode, o.price, o.old_price, o.unit_price, o.unit_price_unit,
                       CASE WHEN o.store_id = s.store_id THEN o.stock ELSE 'unknown' END AS stock,
                       CASE WHEN o.store_id = s.store_id THEN o.stock_qty END AS stock_qty,
                       o.conditional_offer, o.seen_at, o.weighted, o.promotion_ends_at, o.card_price,
                       o.sale_kind, o.pack_count, o.promo_from, o.promo_until,
                       CASE WHEN o.store_id = s.store_id THEN o.public_quantity END AS public_quantity
                FROM unnest($2::text[], $3::text[], $4::text[], $5::text[]) s(chain, store_id, price_scope, pickup_mode)
                JOIN products p ON p.chain = s.chain
                CROSS JOIN LATERAL (
                    SELECT o.* FROM offers o
                    WHERE o.product_key = p.product_key AND (o.store_id = s.store_id OR s.price_scope = 'chain')
                    ORDER BY (o.store_id = s.store_id) DESC, o.seen_at DESC, o.store_id LIMIT 1
                ) o
                JOIN {_OFFER_CARD_JOIN}
                WHERE p.product_key = ANY($1::text[]) AND o.not_found_since IS NULL
                """, keys, [s.chain for s in stores], [s.store_id for s in stores],
                [scopes[s.chain] for s in stores], [s.pickup_mode for s in stores],
            )
        return {(row["chain"], row["store_id"], row["product_key"]): Offer(
            public_quantity=PublicQuantityOffer.from_record(row["public_quantity"]),
            **{name: row[name] for name in row.keys() if name not in ("product_key", "public_quantity")},
        ) for row in rows}

    async def save_plan(self, plan_id: UUID, payload: dict, now: datetime) -> None:
        async with self._connection() as connection:
            await connection.execute("INSERT INTO plans (plan_id, payload, created_at) VALUES ($1, $2, $3)",
                                     plan_id, payload, now)

    async def saved_plan(self, plan_id: UUID, now: datetime, *, include_recipe_inputs: bool = False) -> dict | None:
        private = ["_target_inputs"] if include_recipe_inputs else ["_target_inputs", "_recipe_inputs"]
        async with self._connection() as connection:
            return await connection.fetchval(f"""
                SELECT payload - $3::text[] FROM plans
                WHERE plan_id = $1 AND created_at > $2::timestamptz - {_PLAN_DAYS_SQL} * interval '24 hours'
                """, plan_id, now, private)

    async def target_plan_draft(self, plan_id: UUID, now: datetime) -> list[dict] | None:
        async with self._connection() as connection, connection.transaction(isolation="repeatable_read", readonly=True):
            original = await connection.fetchrow(f"""
                SELECT payload->'_target_inputs' AS items FROM plans
                WHERE plan_id = $1 AND created_at > $2::timestamptz - {_PLAN_DAYS_SQL} * interval '24 hours'
                """, plan_id, now)
            if original is None:
                return None
            if (items := original["items"]) is None:
                return []
            product_keys = {item["product_key"] for item in items if item["product_key"] is not None}
            linked = {} if not product_keys else dict(await connection.fetch("""
                SELECT wp.product_key, CASE WHEN count(*) FILTER (WHERE wp.role = 'self') = 1
                    THEN min(w.id) FILTER (WHERE wp.role = 'self')
                    WHEN count(*) = 1 THEN min(w.id) END
                FROM watch_products wp JOIN watches w ON w.id = wp.watch_id
                WHERE wp.product_key = ANY($1::text[]) AND wp.role IN ('self', 'match') AND NOT w.dismissed
                    AND EXISTS (SELECT FROM watch_sources WHERE watch_id = w.id)
                GROUP BY wp.product_key
                """, list(product_keys)))
        return [{"label": item["label"], "unit": item["unit"], "amount": item["amount"],
                 "watch_id": linked.get(item["product_key"])} for item in items]

    async def watched_image(self, product_key: str) -> str | None:
        # Поточні пропозиції теж належать до активних товарів стеження.
        async with self._connection() as connection:
            return await connection.fetchval("""
                SELECT p.image
                FROM products p
                WHERE p.product_key = $1 AND EXISTS (
                    SELECT FROM watch_products wp JOIN watches w ON w.id = wp.watch_id
                    WHERE wp.product_key = p.product_key AND wp.role <> 'excluded' AND NOT w.dismissed
                      AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                )
                """, product_key,
            )

    async def last_scan(self) -> str | None:
        async with self._connection() as connection:
            return await connection.fetchval("SELECT value FROM settings WHERE key = 'last_scan'")

    async def deal_retention_days(self) -> int:
        async with self._connection() as connection:
            return await connection.fetchval(f"SELECT {_DEAL_DAYS_SQL}")

    async def _finish_price_targets(self, connection: asyncpg.Connection, results: Sequence[TargetResult]) -> None:
        if await connection.fetchval("SELECT value FROM settings WHERE key = $1", f"policy.{PRICE_TARGETS_KEY}") is not True:
            return
        latest = {row["id"]: row for row in await connection.fetch("""
            SELECT * FROM price_targets WHERE enabled AND id = ANY($1::uuid[])
            """, [result.id for result in results])}
        valid = [(result, row) for result in results if (row := latest.get(result.id)) is not None
                 and result.epoch == row["epoch"] and result.previous_at == row["observed_at"]
                 and (row["observed_at"] is None or row["observed_at"] < result.observed_at)]
        if not valid:
            return
        definitions = [row["definition"] for _, row in valid]
        watches, stores = await self._price_target_references(connection, definitions)
        refs = await self._price_target_matching(connection, definitions)
        updates = []
        for result, row in valid:
            definition = row["definition"]
            if (any(target_issues(definition, watches, stores)) or
                    any(result.references.get(cell) != refs.get(cell) for _, _, cell in cell_specs(definition))):
                continue
            updates.append((result.id, result.coverage, result.evaluation, result.valid_until, result.observed_at,
                            *advance(row, result.evaluation, result.observed_at)))
        if updates:
            await connection.executemany("""
                UPDATE price_targets SET coverage = $2, evaluation = $3, valid_until = $4, observed_at = $5,
                    last_complete_above = $6, crossing_seq = $7, crossed_at = $8, last_complete = $9
                WHERE id = $1
                """, updates)

    async def finish_scan(self, now: datetime, deals: Sequence[dict], best: Mapping[int, dict],
                          best_habitual: Mapping[int, dict], *, scanned: Collection[str],
                          enabled: Collection[str], target_results: Sequence[TargetResult] = ()) -> None:
        by_id: dict[str, list[dict]] = {}
        for deal in deals:
            by_id.setdefault(deal["id"], []).append(deal)
        async with self._connection() as connection, connection.transaction():
            if target_results:
                await self._lock_price_targets(connection)
            await self._lock_watch_lifecycle(connection)
            if target_results:
                await self._finish_price_targets(connection, target_results)
            await connection.execute("""
                UPDATE watches SET best = $1::jsonb -> id::text, best_habitual = $2::jsonb -> id::text
                WHERE NOT dismissed AND (best IS NOT NULL OR best_habitual IS NOT NULL
                      OR $1::jsonb ? id::text OR $2::jsonb ? id::text)
                """, best, best_habitual,
            )
            if by_id:
                await connection.executemany("""
                    INSERT INTO deal_snapshots (deal_id, scan_at, payload, first_seen, last_seen)
                    VALUES ($1, $2, $3, $2, $2)
                    ON CONFLICT (deal_id) DO UPDATE SET scan_at = EXCLUDED.scan_at,
                        last_seen = EXCLUDED.last_seen, payload = EXCLUDED.payload
                    """, ((deal_id, now, payload) for deal_id, payload in by_id.items()),
                )
            await connection.execute("""
                INSERT INTO settings (key, value)
                SELECT 'chain_scans', coalesce(jsonb_object_agg(chain, old.value), '{}'::jsonb) || $1::jsonb
                FROM settings old CROSS JOIN unnest($2::text[]) chain
                WHERE old.key = 'last_scan'
                ON CONFLICT (key) DO UPDATE SET value = settings.value || $1::jsonb
                """, dict.fromkeys(scanned, now.isoformat()), enabled,
            )
            await connection.execute("""
                INSERT INTO settings (key, value) VALUES ('last_scan', $1)
                ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
                """, now.isoformat(),
            )

    async def card_snapshot(self, deal_id: str) -> tuple[datetime, datetime, dict, int] | None:
        async with self._connection() as connection:
            row = await connection.fetchrow(f"""
                SELECT first_seen, scan_at, payload -> 0 AS deal, {_DEAL_DAYS_SQL} AS days
                FROM deal_snapshots
                WHERE deal_id = $1 AND last_seen >= $2::timestamptz - {_DEAL_DAYS_SQL} * interval '24 hours'
                """, deal_id, self._clock.now(),
            )
        return (row["first_seen"], row["scan_at"], row["deal"], row["days"]) if row else None

    @staticmethod
    async def deal_entries(connection: asyncpg.Connection, now: datetime) -> list[dict]:
        """Знімки звичайного скану в тій самій транзакції, що й їхні споживачі."""
        rows = await connection.fetch(f"""
                SELECT deal
                FROM deal_snapshots s CROSS JOIN LATERAL jsonb_array_elements(s.payload) AS d(deal)
                JOIN watches w ON w.id = (d.deal->>'watch_id')::bigint
                JOIN watch_products wp ON wp.watch_id = w.id
                    AND wp.product_key = d.deal#>>'{{offer,product_key}}'
                CROSS JOIN (SELECT value->'chains' AS chains FROM settings WHERE key = 'discovery') cfg
                LEFT JOIN settings cs ON cs.key = 'chain_scans'
                LEFT JOIN settings ls ON ls.key = 'last_scan'
                WHERE s.scan_at = (CASE WHEN cs.key IS NULL THEN ls.value#>>'{{}}'
                                       ELSE cs.value->>(deal#>>'{{offer,chain}}') END)::timestamptz
                  AND s.last_seen >= $1::timestamptz - {_DEAL_DAYS_SQL} * interval '24 hours'
                  AND NOT w.dismissed AND wp.role <> 'excluded'
                  AND NOT EXISTS (
                      SELECT FROM watch_products rejected WHERE rejected.watch_id = w.id
                        AND rejected.role = 'excluded' AND rejected.refreshed_at > s.scan_at
                  )
                  AND (cfg.chains = '[]'::jsonb OR cfg.chains ? (deal#>>'{{offer,chain}}'))
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
                ORDER BY (deal#>>'{{evaluation,score}}')::numeric DESC, s.deal_id, w.id
            """, now,
        )
        return [row["deal"] for row in rows]

    async def prune(self, now: datetime, registry: PolicyRegistry, *, activate: bool = False) -> bool:
        async with self._connection() as connection, connection.transaction():
            if activate:
                await self._lock_price_targets(connection)
            discovery, current = await self._settings_state(connection)
            policy = registry.activate_retention(current) if activate else current
            if activate and policy is current:
                return False
            if policy is not current:
                await self._save_policy(connection, policy, current)

            def age(field: PolicyField) -> timedelta:
                return timedelta(days=registry.resolve(field.key, policy["values"], discovery)["value"])

            today = now.astimezone(KYIV).date()
            await connection.execute("DELETE FROM account_request_limits WHERE day < $1", today)
            await connection.execute("DELETE FROM personal_offers WHERE fetched_at < $1 OR valid_until <= $2",
                                     now - PERSONAL_AGE, now)
            await connection.execute("DELETE FROM deal_snapshots WHERE last_seen < $1", now - age(DEAL_RETENTION))
            await connection.execute("DELETE FROM plans WHERE created_at <= $1", now - age(PLAN_RETENTION))
            return activate and DEAL_RETENTION.key in current["pending_retention"]["shortenings"]

    async def prune_history_batch(
        self, now: datetime, *, batch_size: int = 256, stale_product_days: int = _STALE_PRODUCT_DAYS,
    ) -> tuple[int, int]:
        """Один фоновий пакет поза сканом: повертає кількість видалених цін і товарів."""
        async with self._connection() as connection:
            return await history_retention.prune_batch(
                connection, now, batch_size=batch_size, stale_product_days=stale_product_days,
            )

    async def active_host_pauses(self) -> dict[str, HostPause]:
        async with self._connection() as connection:
            return await read_active_host_pauses(connection, self._clock.now())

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
