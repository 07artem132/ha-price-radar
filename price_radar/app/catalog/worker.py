"""Низькопріоритетний виконавець каталогу. Поза транзакцією одночасно летить одна сторінка."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

import asyncpg

from ..clock import Clock
from ..db import Database, DatabaseUnavailable
from ..discovery import Discovery
from ..http import catalog_attempt_budget
from ..online.service import OnlineBudgetDenied, OnlineService
from ..providers.atb_selection import select_atb_catalog
from ..providers.base import ProviderError, Store
from .calendar import Calendar
from .capacity import HostLimit, Root, Target, plan_window, record_target, storage_gate
from .enrichment import CatalogEnrichment
from .pages import IncompletePage
from .publication import read_publication
from .runs import Runs, Selection, StaleWork, StoragePaused
from .windows import BudgetState, CatalogAttemptDenied, window_bounds

_LOG = logging.getLogger(__name__)
# Суцільні обходи та окрема вибіркова вітрина АТБ. Пошук працює незалежно.
_ROUTES = {'silpo': ('sf-ecom-api.silpo.ua', 100), 'varus': ('varus.ua', 500),
           'zakaz': ('stores-api.zakaz.ua', 100), 'atb': ('www.atbmarket.com', 36)}
_UNSUPPORTED_COVERAGE = {
    'avrora': 'branch_availability_requires_product_requests',
    'eva': 'search_is_bounded_and_branch_inventory_unavailable',
}
_RECHECK = timedelta(minutes=1)


@dataclass(slots=True)
class _Candidate:
    store: Store
    host: str
    limit: int
    budget: BudgetState
    row: asyncpg.Record | None
    publication: asyncpg.Record | None

    @property
    def key(self):
        return f'{self.store.chain}:{self.store.store_id}'


class CatalogWorker:
    def __init__(self, db: Database, discovery: Discovery, clock: Clock, *,
                 scanning: Callable[[], bool], scheduled: Callable[[], datetime | None],
                 online: OnlineService | None = None, enrichment: CatalogEnrichment | None = None):
        self.db, self.discovery, self.clock = db, discovery, clock
        self.online = online
        self.enrichment = enrichment
        self._check_online_at = None
        self.scanning, self.scheduled = scanning, scheduled
        self.runs = Runs(db, discovery.policy, clock)
        self.calendar = Calendar()
        self._changed = asyncio.Event()
        self._request: asyncio.Task | None = None
        self._diagnostics: dict[str, str] = {}
        self._enabled = False

    def configure(self, enabled: bool):
        self._enabled = enabled
        self.wake()

    def wake(self):
        self._check_online_at = None
        self._changed.set()
        if self._request is not None:
            self._request.cancel()

    def _yields(self, selection: Selection) -> bool:
        next_scan = self.scheduled()
        return self.scanning() or self._changed.is_set() or (next_scan is not None and
            next_scan - self.clock.now() <= timedelta(seconds=selection.value('catalog_scan_buffer_seconds')))

    async def _wait(self, deadline):
        change = asyncio.create_task(self._changed.wait())
        timer = asyncio.create_task(self.clock.sleep((deadline - self.clock.now()).total_seconds()))
        try:
            await asyncio.wait((change, timer), return_when=asyncio.FIRST_COMPLETED)
        finally:
            timer.cancel()
            change.cancel()
            await asyncio.gather(change, timer, return_exceptions=True)

    async def run(self):
        while True:
            await self.db.wait_ready()
            if self._changed.is_set():
                self.calendar.invalidate()
            self._changed.clear()
            try:
                if self.db.schema_version < 45 or self.scanning():
                    await self._changed.wait()
                    continue
                if not self._enabled:
                    async with self.db.acquire() as conn:
                        await self.calendar.observe(conn, self.clock.now(), None, (), {})
                    await self._changed.wait()
                    continue
                delay = await self._dispatch()
                if delay is not None:
                    await self._wait(delay)
            except (StaleWork, DatabaseUnavailable):
                continue
            except StoragePaused:
                await self._wait(self.clock.now() + _RECHECK)
            except asyncpg.PostgresError as error:
                # Не виносимо параметрів SQL у журнал і не гасимо основний цикл скану.
                _LOG.error('Запис каталогу зупинено: PostgreSQL %s', error.sqlstate)
                await self._wait(self.clock.now() + _RECHECK)

    def _route(self, chain, selection):
        route = _ROUTES.get(self.discovery.registry[chain].catalog)
        if chain == 'atb' and not select_atb_catalog(selection.policy, scope=selection.scope).roots:
            return None
        return route

    async def _candidates(self, stores, selection):
        windows = self.runs.windows
        result = []
        for store in stores:
            chain = store.chain
            route = self._route(chain, selection)
            if not route or not selection.value('catalog_enabled', chain):
                continue
            host, limit = route
            state = await windows.state(chain, host)
            async with self.db.acquire() as conn:
                run = await self.runs.current(conn, store, state.window_day, selection)
                previous = await read_publication(conn, chain, store.store_id)
                if previous and (previous['scope_hash'] != selection.scope_hash or not await conn.fetchval(
                    'SELECT true FROM store_selection WHERE chain=$1 AND store_id=$2 AND catalog_revision=$3',
                    chain, store.store_id, previous['selection_revision'],
                )):
                    previous = None
            result.append(_Candidate(store, host, limit, state, run, previous))
        return result

    async def _dispatch(self):
        now = self.clock.now()
        deadline = now + _RECHECK
        async with self.db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
            selection = await self.runs.selection(conn)
        if self._yields(selection):
            return min(deadline, self.scheduled() or deadline)
        stores = await self.discovery.selected_stores(refresh=False) if not selection.scope.empty else ()
        if self._changed.is_set():
            return None
        routes = {s.chain: route[0] for s in stores if (route := self._route(s.chain, selection))}
        async with self.db.acquire() as conn:
            if not await self.calendar.observe(conn, now, selection, stores, routes):
                return deadline
        if selection.scope.empty:
            return deadline
        candidates = await self._candidates(stores, selection)
        self._diagnostics.clear()
        active = []
        for candidate in candidates:
            state, row = candidate.budget, candidate.row
            if state.next_at and state.next_at > now:
                deadline = min(deadline, state.next_at)
            if state.reason in ('disabled', 'outside_window'):
                continue
            if row and row['state'] in ('complete', 'incomplete') and row['reason'] != 'superseded':
                continue
            if row and row['retry_at'] and row['retry_at'] > now:
                deadline = min(deadline, row['retry_at'])
                continue
            active.append(candidate)
        if self.online and selection.value('catalog_enabled') and (
            self._check_online_at is None or self._check_online_at <= now
        ):
            # Не чекати кінця великого каталогу, але й не затримувати наступну
            # сторінку заради всієї черги вибіркових оголошень.
            if await self._online(selection):
                self._check_online_at = now + _RECHECK if active else None
                return None
            self._check_online_at = now + _RECHECK
        if not active:
            if self.enrichment and selection.value('catalog_enrichment_enabled'):
                if await self._request_page(self.enrichment.run_once(selection, permit=lambda: not self._yields(selection))):
                    return None
            return deadline
        async with self.db.acquire() as conn:
            if reason := await storage_gate(conn):
                await self.calendar.blocked(conn, reason)
                self._diagnostics.update((c.store.chain, reason) for c in active)
                return deadline
        for c in active:
            if c.row and c.row['collected']:
                # Усі спроби могли бути витрачені на останню сторінку. Аналіз не робить HTTP.
                return await self._work(c, selection)
        candidate, retry = await self._plan(active, selection, now)
        if candidate is None:
            return min(deadline, retry) if retry and retry > now else deadline
        return await self._work(candidate, selection)

    async def _online(self, selection: Selection) -> bool:
        windows = self.runs.windows
        night = await windows.state('online')
        if night.reason or not (jobs := await self.online.jobs(night.window_day)):
            return False
        state = await windows.acquire('online')
        if state.reason or state.window_day != night.window_day or self._yields(selection):
            return False
        charge = windows.charge_for('online', night.window_day)

        async def budget(host):
            if self._yields(selection):
                raise StaleWork
            try:
                await charge(host)
            except CatalogAttemptDenied as exc:
                raise OnlineBudgetDenied(exc.state.reason) from exc
            if self._yields(selection):
                raise StaleWork

        async def permits_commit(conn):
            return not self._yields(selection) and await windows.permits_commit(conn, 'online', night.window_day)

        result = await self._request_page(self.online.run(jobs[0], budget=budget, permits_commit=permits_commit))
        return result is not None and 'requests' in result

    async def _request_page(self, operation):
        self._request = asyncio.create_task(operation)
        try:
            return await self._request
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            return None
        finally:
            self._request = None

    async def _plan(self, active, selection, now):
        day = active[0].budget.window_day
        night = window_bounds(day, selection.value('catalog_window'))
        pauses = await self.db.active_host_pauses()
        targets, hosts = [], {}
        async with self.db.acquire() as conn:
            saved = await conn.fetchrow('SELECT starts_at, ends_at FROM catalog_windows WHERE window_day=$1', day)
            start, end = (saved['starts_at'], saved['ends_at']) if saved else (night.starts_at, night.ends_at)
            for c in active:
                b, row = c.budget, c.row
                chain = c.store.chain
                available = pauses[c.host].until if c.host in pauses else now
                if b.reason == 'interval':
                    available = max(available, b.next_at)
                seconds = b.interval_seconds
                if c.host in hosts:
                    seconds = max(seconds, hosts[c.host].seconds_per_attempt)
                next_scan = self.scheduled()
                blocks = () if not next_scan else ((next_scan - timedelta(seconds=selection.value('catalog_scan_buffer_seconds')),
                                                     next_scan + timedelta(seconds=1)),)
                hosts[c.host] = HostLimit(seconds, paused_until=available, remaining_attempts=b.host_remaining,
                                          scan_blocks=blocks)
                roots = [Root(None, c.limit)]
                roots_complete = False
                zakaz = self.discovery.registry[chain].catalog == 'zakaz'
                if row and row['pages']:
                    if row['total'] is not None:
                        roots = [Root(row['total'], c.limit, row['pages'])]
                        roots_complete = True
                    else:
                        current = await conn.fetchrow('''
                            SELECT root_total, root_done, root FROM catalog_pages
                            WHERE run_id=$1 AND page=$2
                        ''', row['id'], row['pages'])
                        if not current['root_done']:
                            pages = await conn.fetchval('SELECT count(*) FROM catalog_pages WHERE run_id=$1 AND root=$2',
                                                        row['id'], current['root'])
                            roots = [Root(current['root_total'], c.limit, pages)]
                revision = self.calendar.version(c.key)
                first = not row or not row['pages']
                targets.append(Target(c.key, c.host, b.starts_at, b.ends_at, revision, roots,
                                      last_complete=c.publication['published_at'] if c.publication else None,
                                      mode='sample' if selection.scope.restricted else 'full',
                                      overhead_attempts=(3 if first else 2) if chain == 'atb' else int(zakaz and first),
                                      attempt_limit=b.chain_remaining, roots_complete=roots_complete))
            plan = await plan_window(conn, window_start=start, window_end=end, now=now,
                                     schedule_revision=self.calendar.revision, targets=targets,
                                     remaining_attempts=sum(h.remaining_attempts for h in hosts.values()), host_limits=hosts)
        for c in active:
            forecast = plan.targets.get(c.key)
            if forecast and not forecast.reserved_attempts and forecast.reason:
                self._diagnostics[c.store.chain] = forecast.reason
        if plan.queue:
            return next(c for c in active if c.key == plan.queue[0]), None
        return None, plan.next_at

    async def _work(self, candidate, selection):
        store, chain = candidate.store, candidate.store.chain
        if self._yields(selection):
            return self.clock.now() + _RECHECK
        state = await self.runs.windows.acquire(chain, candidate.host)
        if state.reason and not (candidate.row and candidate.row['collected']):
            return state.next_at or self.clock.now() + _RECHECK
        work = await self.runs.acquire(store, state.window_day, selection)
        if work is None:
            return self.clock.now() + _RECHECK
        try:
            if work.row['collected']:
                await self.runs.finish(store, work)
            elif not self._yields(selection):
                page = await self._request_page(self._fetch(store, work, candidate.limit))
                if page is not None and not self._yields(selection):
                    await self.runs.write(store, work, page)
        except CatalogAttemptDenied as denied:
            await self.runs.failed(work, denied.state.reason, retry_at=denied.state.next_at)
        except ProviderError as error:
            retry = error.until
            if error.kind == 'unavailable':
                retry = self.clock.now() + _RECHECK
            await self.runs.failed(work, error.kind, retry_at=retry)
        except IncompletePage as error:
            await self.runs.failed(work, str(error))
        await self._progress(candidate, selection, state.window_day)

    async def _progress(self, candidate, selection, day):
        async with self.db.acquire() as conn:
            row = await self.runs.current(conn, candidate.store, day, selection)
            if not row:
                return
            start, attempts = await conn.fetchrow('''
                SELECT w.starts_at, c.attempts FROM catalog_windows w JOIN catalog_chain_windows c USING (window_day)
                WHERE w.window_day=$1 AND c.chain=$2
            ''', day, candidate.store.chain)
            status = 'missed' if row['state'] == 'incomplete' else row['state']
            await record_target(conn, start, candidate.key, attempts=attempts, pages=row['pages'], status=status,
                                reason=row['reason'], schedule_revision=self.calendar.revision,
                                fresh=row['accepted'] if status == 'complete' else 0, now=self.clock.now())

    async def _fetch(self, store, work, limit):
        chain = self.discovery.registry[store.chain]
        charge = self.runs.windows.charge_for(store.chain, work.row['window_day'])

        async def admit(host):
            if self._yields(work.selection):
                raise StaleWork
            async with self.runs.guarded(store, work):
                pass
            await charge(host)
            if self._yields(work.selection):
                raise StaleWork
            async with self.runs.guarded(store, work):
                pass

        params = {'excluded_roots': work.selection.scope.excluded_roots(store.chain)} if chain.catalog == 'zakaz' else {}
        if chain.catalog == 'atb':
            plan = select_atb_catalog(work.selection.policy, scope=work.selection.scope)
            if not plan.roots:
                raise StaleWork
            params['selected_roots'] = plan.roots
        with catalog_attempt_budget(admit):
            return await chain.provider.catalog_page(store, work.row['cursor'], limit, **params)

    async def health(self):
        if self.db.schema_version < 45:
            return {'chains': {}}
        # health не чекає discovery._lock, поки мережа відповідає на зміну магазину.
        settings = await self.db.discovery_settings()
        if not settings:
            return {'chains': {}}
        stores = await self.db.selected_stores(settings['chains'] or self.discovery.registry.keys())
        if not self._enabled:
            return {'chains': {store.chain: {'state': 'disabled', 'last_complete': None} for store in stores}}
        async with self.db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
            selection = await self.runs.selection(conn)
        result = {}
        for store in stores:
            chain = store.chain
            if not selection.value('catalog_enabled', chain):
                result[chain] = {'state': 'disabled', 'last_complete': None}
            elif (catalog := self.discovery.registry[chain].catalog) not in _ROUTES:
                result[chain] = {'state': 'unsupported', 'last_complete': None,
                                 'reason': _UNSUPPORTED_COVERAGE.get(catalog, 'coverage_unverified')}
            elif chain == 'atb' and not select_atb_catalog(selection.policy, scope=selection.scope).roots:
                result[chain] = {
                    'state': 'unsupported', 'last_complete': None,
                    'reason': ('full_store_inventory_unverified' if not selection.scope.restricted else
                               'selected_roots_unverified'),
                }
            elif selection.scope.empty:
                result[chain] = {'state': 'paused', 'reason': 'empty_scope', 'last_complete': None}
        if not selection.scope.empty:
            for candidate in await self._candidates(stores, selection):
                chain = candidate.store.chain
                budget, row, previous = candidate.budget, candidate.row, candidate.publication
                state = row['state'] if row else 'paused'
                reason = row['reason'] if row else None
                if state not in ('complete', 'incomplete'):
                    reason = reason or self._diagnostics.get(chain) or budget.reason
                    if reason:
                        state = 'paused'
                result[chain] = {
                    'state': state, 'reason': reason, 'remaining': budget.remaining,
                    'last_complete': previous['last_complete'].isoformat() if previous else None,
                    'coverage': 'selected_showcase' if chain == 'atb' else 'selected' if selection.scope.restricted else 'all',
                    **{k: row[k] if row else 0 for k in ('pages', 'received', 'accepted', 'excluded', 'unselected',
                                                         'unclassified', 'invalid', 'missing', 'duplicate_count')},
                }
        return {'chains': result}
