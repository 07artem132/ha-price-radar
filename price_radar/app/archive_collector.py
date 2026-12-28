"""Відтворення публічного каталогу в БД архіву через спільний CatalogWorker."""

import asyncio
import json
import re
from collections import defaultdict
from collections.abc import Callable
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from urllib.parse import urlsplit

import asyncpg

from .catalog.capacity import configure_storage
from .catalog.worker import CatalogWorker
from .clock import Clock
from .db import Database, DatabaseUnavailable, PostgresPauseStore, StoreSelection, postgres_version_error
from .discovery import Discovery
from .history_timescale import price_chunk_oids
from .http import HttpClient, HttpResponse, ReplayTransport
from .providers.base import Registry, Store
from .providers.registry import create_registry
from .settings import CATALOG_POLICY_FIELDS, SCHEMA_VERSION, InvalidSettings, PolicyRegistry

ARCHIVE_REPLAY_SCHEMA = 'price_radar_archive_replay'
_ID = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]{0,127}')
_SCOPE_FIELDS = ('catalog_collection_mode', 'catalog_included_categories', 'catalog_excluded_categories')
_POLICY_KEYS = frozenset({
    'catalog_window', 'catalog_request_interval_seconds', 'catalog_host_budget', 'catalog_zakaz_host_budget',
    *_SCOPE_FIELDS,
})
_TERMINAL = ('complete', 'incomplete', 'unsupported')


class ArchiveReplayError(RuntimeError):
    """Код відмови без сирих параметрів, відповіді або DSN."""


class _Responses(dict):
    def __missing__(self, key):
        raise ArchiveReplayError('response_not_recorded')


@dataclass(frozen=True, slots=True)
class ReplayRecording:
    stores: tuple[Store, ...]
    responses: _Responses
    policy: dict
    quota_bytes: int
    reserve_bytes: int


def _public_label(value: object) -> bool:
    return isinstance(value, str) and 0 < len(value.strip()) <= 512 and '\x00' not in value


def _store(data: object) -> Store:
    if (not isinstance(data, dict)
            or data.keys() != {'chain', 'store_id', 'name', 'address', 'lat', 'lon', 'city', 'pickup_mode'}
            or not all(isinstance(data[key], str) and _ID.fullmatch(data[key]) for key in ('chain', 'store_id'))
            or not all(_public_label(data[key]) for key in ('name', 'address'))
            or (data['city'] is not None and not _public_label(data['city']))
            or type(data['lat']) not in (int, float) or not -90 <= data['lat'] <= 90
            or type(data['lon']) not in (int, float) or not -180 <= data['lon'] <= 180
            or data['pickup_mode'] not in ('shelf', 'online_pickup')):
        raise ArchiveReplayError('invalid_public_store')
    return Store(**data)


def _responses(entries: object) -> _Responses:
    if not isinstance(entries, list) or not entries:
        raise ArchiveReplayError('recorded_responses_required')
    responses = _Responses()
    for item in entries:
        if not isinstance(item, dict) or not {'method', 'url', 'status', 'body'} <= item.keys() <= {
            'method', 'url', 'status', 'body', 'headers',
        }:
            raise ArchiveReplayError('invalid_recorded_response')
        method, url, status, body = (item[k] for k in ('method', 'url', 'status', 'body'))
        headers = item.get('headers', {})
        if (method not in ('GET', 'POST') or not isinstance(url, str) or any(c.isspace() for c in url)
                or type(status) is not int or not 100 <= status <= 599 or not isinstance(body, str)
                or not isinstance(headers, dict) or any(
                    k.lower() not in ('content-type', 'cf-mitigated') or not isinstance(v, str) for k, v in headers.items()
                )):
            raise ArchiveReplayError('invalid_recorded_response')
        try:
            target = urlsplit(url)
            if (target.scheme != 'https' or not target.hostname or target.username is not None or target.fragment
                    or (method, url) in responses):
                raise ValueError
            payload = body.encode()
        except ValueError:
            raise ArchiveReplayError('invalid_recorded_response') from None
        responses[method, url] = HttpResponse(status, payload, headers)
    return responses


def read_recording(raw: bytes) -> ReplayRecording:
    """Версія 1 приймає лише публічні філії та запис їхніх відповідей без акаунта."""
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ArchiveReplayError('invalid_recording') from None
    if (not isinstance(data, dict) or not {'version', 'stores', 'storage', 'responses'} <= data.keys() <= {
        'version', 'stores', 'storage', 'responses', 'policy',
    } or type(data['version']) is not int or data['version'] != 1):
        raise ArchiveReplayError('invalid_recording')
    storage = data['storage']
    if (not isinstance(storage, dict) or storage.keys() != {'quota_bytes', 'reserve_bytes'}
            or any(type(v) is not int for v in storage.values())
            or not 0 < storage['reserve_bytes'] < storage['quota_bytes'] < 2**53):
        raise ArchiveReplayError('invalid_archive_storage')
    policy = data.get('policy', {})
    if not isinstance(policy, dict) or policy.keys() - _POLICY_KEYS:
        raise ArchiveReplayError('invalid_archive_policy')
    if not isinstance(data['stores'], list) or not data['stores']:
        raise ArchiveReplayError('public_stores_required')
    stores = tuple(sorted((_store(store) for store in data['stores']), key=lambda store: store.chain))
    if len({store.chain for store in stores}) != len(stores):
        raise ArchiveReplayError('one_store_per_chain_required')
    return ReplayRecording(stores, _responses(data['responses']), policy, **storage)


@asynccontextmanager
async def _dedicated_database(dsn: str):
    try:
        target = urlsplit(dsn)
        if target.scheme not in ('postgresql', 'postgres') or not target.path.strip('/'):
            raise ValueError
    except ValueError:
        raise ArchiveReplayError('archive_database_required') from None
    try:
        connection = await asyncpg.connect(dsn, timeout=5, command_timeout=5)
        try:
            if postgres_version_error(connection):
                raise ArchiveReplayError('version_unsupported')
            # Тримаємо блокування сеансу до закриття пулу worker; ключ міграцій окремий.
            if not await connection.fetchval(
                "SELECT pg_try_advisory_lock(hashtext($1), hashtext('collector'))", ARCHIVE_REPLAY_SCHEMA,
            ):
                raise ArchiveReplayError('archive_database_in_use')
            # Окрема схема у БД зі сторонніми таблицями не є окремою БД.
            chunks = await price_chunk_oids(connection, ARCHIVE_REPLAY_SCHEMA)
            if await connection.fetchval('''
                SELECT EXISTS (
                    SELECT FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
                    WHERE c.relkind IN ('r','p','m','f','v','S') AND n.nspname<>$1 AND n.nspname !~ '^pg_'
                      AND n.nspname <> 'information_schema' AND c.oid <> ALL($2::oid[])
                      AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.classid='pg_class'::regclass
                                      AND d.objid=c.oid AND d.deptype='e')
                )
            ''', ARCHIVE_REPLAY_SCHEMA, chunks):
                raise ArchiveReplayError('archive_database_not_dedicated')
            yield
        finally:
            await connection.close(timeout=5)
    except (ValueError, asyncpg.PostgresError, asyncpg.InterfaceError, DatabaseUnavailable, OSError, TimeoutError):
        raise ArchiveReplayError('archive_database_unavailable') from None


async def _prepare(db: Database, clock: Clock, registry: Registry, policy: PolicyRegistry,
                   recording: ReplayRecording) -> dict:
    catalogs = defaultdict(list)
    desired = {}
    for store in recording.stores:
        chain = registry.get(store.chain)
        if chain is None or chain.price_scope != 'store':
            raise ArchiveReplayError('unsupported_public_store')
        catalogs[chain.catalog].append(store)
        desired[store.chain] = StoreSelection(store.store_id, True)
    settings, previous = await db.settings_state()
    values = {key: None for key in _POLICY_KEYS.intersection(previous['values']) - recording.policy.keys()}
    values.update(recording.policy, catalog_enabled=False, catalog_enabled_overrides=dict.fromkeys(desired, True),
                  catalog_analysis_enabled=False, catalog_show_enabled=False, package_history_enabled=False)
    scoped = {'chains': list(desired)}
    now = clock.now()
    try:
        updated = policy.patch(previous, {'schema_version': SCHEMA_VERSION, 'revision': previous['revision'],
                                          'values': values}, is_admin=True)
        existing = {(store.chain, store.store_id): store for store in await db.active_stores(scoped['chains'])}
        for catalog, stores in catalogs.items():
            changed = [store for store in stores if existing.get((store.chain, store.store_id)) != store]
            if changed:
                await db.refresh_catalog(catalog, [], changed, now, None)
        choices = await db.store_selections()
        changes = {chain: choice for chain, choice in desired.items() if choices.get(chain) != choice}
        changes.update(dict.fromkeys(choices.keys() - desired.keys()))
        if settings != scoped or updated != previous or changes:
            await db.save_discovery(scoped, changes, now, stores_changed=False, policy=updated, previous_policy=previous)
    except InvalidSettings:
        raise ArchiveReplayError('invalid_archive_policy') from None
    async with db.acquire() as conn:
        await configure_storage(conn, quota_bytes=recording.quota_bytes, reserve_bytes=recording.reserve_bytes)
    return updated['values']


@asynccontextmanager
async def _running(coroutine):
    task = asyncio.create_task(coroutine)
    try:
        yield task
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _monitor(worker: CatalogWorker, db: Database, clock: Clock, scopes: dict, task: asyncio.Task,
                   seconds: int, emit: Callable[[dict], None]) -> dict:
    end = clock.now() + timedelta(seconds=seconds)
    previous = None
    while True:
        if task.done():
            task.result()
        pauses = {host: pause.until.isoformat() for host, pause in (await db.active_host_pauses()).items()}
        health = (await worker.health(pauses))['chains']
        targets = {chain: {'scope': scope, **health[chain]} for chain, scope in scopes.items()}
        states = {target['state'] for target in targets.values()}
        finished = states.issubset(_TERMINAL)
        if len(states) == 1:
            state, = states
        elif finished:
            state = 'incomplete'
        else:
            state = 'running' if 'running' in states else 'paused'
        if task.done():
            task.result()
        report = {'mode': 'replay', 'source': 'catalog', 'price_class': 'B', 'state': state,
                  'host_pauses': pauses, 'targets': targets}
        remaining = (end - clock.now()).total_seconds()
        if remaining <= 0 and not finished:
            report['stop'] = 'deadline'
        if report != previous:
            emit(report)
            previous = report
        if finished or remaining <= 0:
            return report
        async with _running(clock.sleep(min(1, remaining))) as timer:
            await asyncio.wait((timer, task), return_when=asyncio.FIRST_COMPLETED)


async def collect_replay(dsn: str, recording: ReplayRecording, *, clock: Clock, seconds: int,
                         emit: Callable[[dict], None]) -> dict:
    """Запустити штатний обхід і зберегти підтверджені сторінки та оплачені спроби."""
    async with _dedicated_database(dsn):
        db = Database(dsn, clock, schema=ARCHIVE_REPLAY_SCHEMA)
        async with _running(db.run()):
            async with asyncio.timeout(15):
                await db.wait_ready()
            if db.schema_version < 45:
                raise ArchiveReplayError('archive_schema_required')
            http = HttpClient(ReplayTransport(recording.responses), clock, PostgresPauseStore(db))
            registry = create_registry(http, clock, product_codes=db)
            policy = PolicyRegistry(registry.keys(), {}, extra_fields=CATALOG_POLICY_FIELDS,
                                    zakaz_chains={slug for slug, entry in registry.items() if entry.catalog == 'zakaz'})
            values = await _prepare(db, clock, registry, policy, recording)
            mode, include, exclude = (policy.resolve(key, values, {})['value'] for key in _SCOPE_FIELDS)
            scopes = {
                store.chain: {'kind': 'store', 'chain': store.chain, 'id': store.store_id, 'mode': mode,
                              'include': list(include) if mode == 'selected' else [], 'exclude': list(exclude)}
                for store in recording.stores
            }
            discovery = Discovery(db, clock, registry, policy)
            worker = CatalogWorker(db, discovery, clock, scanning=lambda: False, scheduled=lambda: None)
            worker.configure(True)
            async with _running(worker.run()) as task:
                return await _monitor(worker, db, clock, scopes, task, seconds, emit)
