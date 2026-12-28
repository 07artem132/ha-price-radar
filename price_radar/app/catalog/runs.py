"""Оренда роботи прив'язана до магазину, ночі й обсягу. Жодних HTTP-запитів у транзакціях."""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256

from asyncpg import Record

from ..catalog_registry import active_catalog_tree, active_catalog_version
from ..clock import KYIV, Clock
from ..db import Database
from ..http import http_collection_admission
from ..providers.base import Store
from ..settings import PolicyRegistry
from .capacity import record_target, storage_gate
from .pages import commit_page
from .publication import analyze_batch, publish
from .scope import CollectionScope
from .taxonomy import Category
from .windows import CatalogWindows

FORMAT_VERSION = 1
_RULES = ('catalog_collection_mode', 'catalog_included_categories', 'catalog_excluded_categories')


@dataclass(frozen=True, slots=True)
class Selection:
    policy: dict
    scope: CollectionScope
    registry_revision: int
    scope_hash: str
    categories: tuple[Category, ...]

    def value(self, name: str, chain: str | None = None):
        return self.policy['chains'].get(chain, {}).get(name, self.policy['global'][name])['value']


@dataclass(frozen=True, slots=True)
class Work:
    row: Record
    selection: Selection


class StaleWork(Exception):
    """Старий виконавець не змінює стан нового."""


class StoragePaused(Exception):
    pass


@dataclass(frozen=True, slots=True)
class CollectionWork:
    runs: 'Runs'
    selection: Selection

    @property
    def scope(self) -> CollectionScope:
        return self.selection.scope

    async def _guard(self, conn) -> None:
        # Скан завершує роботу за старим розкладом і строками. Лише зміна D8/D13
        # робить його відповідь недійсною; оренда нічного обходу має окрему перевірку.
        _, revision = await active_catalog_version(conn, lock=True)
        if (revision != self.selection.registry_revision
                or await self.runs.db.collection_scope_changed(conn, self.selection.policy['revision'])):
            raise StaleWork

    def transaction(self):
        return self.runs.db.collection_transaction(self._guard)

    async def check(self) -> None:
        async with self.transaction():
            pass

    def requests(self):
        return http_collection_admission(self.check, allow_browser=not self.scope.restricted)


class Runs:
    def __init__(self, database: Database, policy: PolicyRegistry, clock: Clock):
        self.db = database
        self.policy = policy
        self.clock = clock
        self.windows = CatalogWindows(clock, database, self._window_policy)

    async def _window_policy(self, conn):
        # Інтернет-магазини мають спільне глобальне вікно, але окремі бюджети хостів.
        policy = await self._policy(conn)
        policy['chains']['online'] = {}
        return policy

    async def _policy(self, conn):
        settings, raw = await self.db._settings_state(conn)
        return self.policy.response(raw, settings, include_admin=True)

    async def selection(self, conn, *, lock=False):
        categories, revision = await active_catalog_tree(conn, lock=lock)
        if lock:
            await self.db._lock_price_targets(conn)
        policy = await self._policy(conn)
        scope = CollectionScope.from_policy(policy, categories)
        fields = policy['global']
        rules = [fields[k]['value'] for k in _RULES]
        if rules[0] == 'all':
            rules[1] = []  # Запам'ятаний список зараз не впливає на область.
        # Поля фільтрів можуть змінюватися без зміни складу вже зібраної публікації.
        identity = json.dumps([scope.taxonomy_version, rules], separators=(',', ':'))
        return Selection(policy, scope, revision, sha256(identity.encode()).hexdigest(), categories)

    async def collection_work(self) -> CollectionWork:
        async with self.db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
            return CollectionWork(self, await self.selection(conn))

    async def guard_scope(self, conn, expected: Selection):
        selection = await self.selection(conn, lock=True)
        if (selection.scope_hash != expected.scope_hash
                or selection.registry_revision != expected.registry_revision
                or selection.policy['revision'] != expected.policy['revision']):
            raise StaleWork
        return selection

    async def _guard(self, conn, store: Store, day: date, expected: Selection):
        selection = await self.guard_scope(conn, expected)
        if selection.scope.empty:
            raise StaleWork
        revision = await conn.fetchval("""
            SELECT ss.catalog_revision FROM store_selection ss JOIN stores s USING (chain, store_id)
            WHERE ss.chain=$1 AND ss.store_id=$2 AND s.gone_at IS NULL FOR SHARE OF ss, s
        """, store.chain, store.store_id)
        enabled = selection.value('chains')
        if revision is None or enabled and store.chain not in enabled:
            raise StaleWork
        if not await self.windows.permits_commit(conn, store.chain, day):
            raise StaleWork
        if reason := await storage_gate(conn):
            raise StoragePaused(reason)
        return revision

    async def acquire(self, store: Store, day: date, selection: Selection) -> Work | None:
        async with self.db.acquire() as conn, conn.transaction():
            revision = await self._guard(conn, store, day, selection)
            now = self.clock.now()
            await conn.execute("""
                UPDATE catalog_runs SET state='incomplete', reason='superseded', finished_at=$6,
                    updated_at=$6, lease=lease+1
                WHERE chain=$1 AND state IN ('running', 'paused') AND
                    (store_id<>$2 OR window_day<>$3 OR selection_revision<>$4 OR scope_hash<>$5 OR format_version<>$7)
            """, store.chain, store.store_id, day, revision, selection.scope_hash, now, FORMAT_VERSION)
            row = await conn.fetchrow("""
                INSERT INTO catalog_runs AS r (chain, store_id, window_day, selection_revision, policy_revision,
                    registry_revision, scope_hash, restricted, format_version, lease, state, started_at, updated_at)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,1,'running',$10,$10)
                ON CONFLICT (chain, store_id, window_day, selection_revision, scope_hash, format_version)
                DO UPDATE SET lease=r.lease+1, policy_revision=excluded.policy_revision,
                              registry_revision=excluded.registry_revision, updated_at=$10,
                              state='running', retry_at=NULL, reason=NULL
                WHERE (r.state IN ('running','paused') AND (r.retry_at IS NULL OR r.retry_at <= $10))
                   OR (r.state='incomplete' AND r.reason='superseded')
                RETURNING *
            """, store.chain, store.store_id, day, revision, selection.policy['revision'], selection.registry_revision,
                selection.scope_hash, selection.scope.restricted, FORMAT_VERSION, now)
            return Work(row, selection) if row else None

    @asynccontextmanager
    async def guarded(self, store, work):
        expected = work.row
        async with self.db.acquire() as conn, conn.transaction():
            revision = await self._guard(conn, store, expected['window_day'], work.selection)
            row = await conn.fetchrow("""
                SELECT * FROM catalog_runs WHERE id=$1 AND lease=$2 AND selection_revision=$3
                    AND format_version=$4 AND state='running' AND pages=$5 AND cursor IS NOT DISTINCT FROM $6::text
                FOR UPDATE
            """, expected['id'], expected['lease'], revision, FORMAT_VERSION, expected['pages'], expected['cursor'])
            if not row:
                raise StaleWork
            yield conn, row
            # Остання оплачена сторінка має право завершитися, але не за межею вікна.
            if not await self.windows.permits_commit(conn, store.chain, expected['window_day']):
                raise StaleWork

    async def write(self, store, work, page, *, schedule_revision: int):
        async with self.guarded(store, work) as (conn, row):
            if self.db.history_storage == 'timescaledb' and page.offers:
                await self.db.prepare_price_write(conn, {o.seen_at.astimezone(KYIV).date() for o in page.offers})
            await commit_page(conn, row, page, work.selection.scope, now=self.clock.now(),
                              package=work.selection.value('package_history_enabled'))
            await self._record_progress(conn, work, schedule_revision)

    async def finish(self, store, work, *, schedule_revision: int):
        kwargs = dict(min_real_discount=work.selection.value('min_real_discount', store.chain),
                      enabled=work.selection.value('catalog_analysis_enabled', store.chain))
        async with self.guarded(store, work) as (conn, row):
            if not row['collected']:
                raise StaleWork
            if not await analyze_batch(conn, row['id'], now=self.clock.now(), **kwargs):
                return
        async with self.guarded(store, work) as (conn, row):
            now = self.clock.now()
            if await analyze_batch(conn, row['id'], now=now, **kwargs):
                await publish(conn, row['id'], now=now)
                # Публікація та звіт мають пережити зупинку лише разом.
                await self._record_progress(conn, work, schedule_revision)

    async def failed(self, work: Work, reason: str, *, schedule_revision: int, retry_at: datetime | None = None):
        row = work.row
        async with self.db.acquire() as conn, conn.transaction():
            if await conn.fetchval("""
                UPDATE catalog_runs SET updated_at=$3, reason=$4, retry_at=$5,
                  state=CASE WHEN $5::timestamptz IS NULL THEN 'incomplete' ELSE 'paused' END,
                  finished_at=CASE WHEN $5::timestamptz IS NULL THEN $3::timestamptz END
                WHERE id=$1 AND lease=$2 AND state='running' AND pages=$6
                RETURNING true
            """, row['id'], row['lease'], self.clock.now(), reason, retry_at, row['pages']):
                await self._record_progress(conn, work, schedule_revision)

    async def interrupted(self, work: Work, *, schedule_revision: int):
        # Спробу могли списати до скасування запиту, навіть якщо сторінку не збережено.
        async with self.db.acquire() as conn:
            await self._record_progress(conn, work, schedule_revision)

    @staticmethod
    async def _record_progress(conn, work: Work, schedule_revision: int):
        row = await conn.fetchrow("""
            SELECT r.chain, r.store_id, r.state, r.reason, r.pages, r.accepted, r.finished_at,
                   w.starts_at, c.attempts
            FROM catalog_runs r JOIN catalog_windows w USING (window_day)
            JOIN catalog_chain_windows c USING (window_day, chain)
            WHERE r.id=$1 AND r.lease=$2
        """, work.row['id'], work.row['lease'])
        if row is None:
            return
        status = 'missed' if row['state'] == 'incomplete' else row['state']
        await record_target(conn, row['starts_at'], f"{row['chain']}:{row['store_id']}",
                            attempts=row['attempts'], pages=row['pages'], status=status, reason=row['reason'],
                            schedule_revision=schedule_revision, fresh=row['accepted'] if status == 'complete' else 0,
                            now=row['finished_at'])

    @staticmethod
    async def current(conn, store, day, selection):
        return await conn.fetchrow("""
            SELECT r.* FROM catalog_runs r JOIN store_selection s USING (chain, store_id)
            WHERE r.chain=$1 AND r.store_id=$2 AND r.window_day=$3 AND r.scope_hash=$4
                AND r.selection_revision=s.catalog_revision AND r.format_version=$5
        """, store.chain, store.store_id, day, selection.scope_hash, FORMAT_VERSION)
