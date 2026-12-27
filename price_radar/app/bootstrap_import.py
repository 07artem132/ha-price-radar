"""Фоновий споживач D11–D13. IPC не приймає URL, ключі чи довіру від клієнта."""

import asyncio
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Sequence
from contextlib import ExitStack, suppress
from dataclasses import dataclass
from datetime import date, timedelta
import errno
from hashlib import sha256
from itertools import islice
import shutil
from threading import Event
from uuid import UUID

import asyncpg

from .bootstrap import Manifest, Part, canonical_json, verify_part
from .bootstrap_apply import apply_batch
from .bootstrap_records import BootstrapError
from .bootstrap_store import LocalBootstrapStore
from .catalog.scope import CollectionScope
from .clock import Clock
from .db import Database, DatabaseUnavailable
from .reference.storage import LOCAL_SOURCES, Tombstone, VerifiedFact, apply_release, fact_digest, reference_key

_DAY = 86400
_BATCH = 128
_STATE = 'SELECT * FROM bootstrap_state WHERE singleton'
_SHARED = {'dictionary', 'tombstone'}


@dataclass(frozen=True, slots=True)
class ArchivePlan:
    """Актуальна серверна політика та дозволені точні ключі власної історії."""

    scope: CollectionScope
    scope_hash: str
    price_scopes: frozenset[tuple[str, str]]
    taxonomy_version: str
    known_chains: frozenset[str]
    policy_revision: int
    target_revisions: tuple[tuple[str, str, int], ...]

    @property
    def chains(self) -> set[str]:
        return {chain for chain, _ in self.price_scopes}


def archive_plan(runs, *, chain_scopes: Collection[str] = (), online_targets=None):
    """Читає підтверджені області; прапорці показу та онлайн-сканування не є згодою на імпорт."""
    chain_scopes = frozenset(chain_scopes)

    async def read(conn, *, lock: bool) -> ArchivePlan:
        selection = await runs.selection(conn, lock=lock)
        query = '''
            SELECT ss.chain, ss.store_id, ss.catalog_revision
            FROM store_selection ss JOIN stores s USING (chain, store_id)
            WHERE s.gone_at IS NULL ORDER BY ss.chain, ss.store_id
            '''
        targets = await conn.fetch(query + ('FOR SHARE OF ss, s' if lock else ''))
        known = frozenset(selection.policy['chains'])
        enabled = frozenset(selection.value('chains')) or known  # Як Discovery: [] означає всі мережі.
        revisions = tuple(tuple(row) for row in targets if row['chain'] in known and row['chain'] in enabled)
        allowed = {(chain, '*' if chain in chain_scopes else store) for chain, store, _ in revisions}
        if online_targets is not None:
            # Окремий серверний список підтверджених джерел оголошень D14.
            online = await online_targets(conn, lock=lock)
            allowed.update((chain, '*') for chain in online)
            known |= frozenset(online)
        return ArchivePlan(selection.scope, selection.scope_hash, frozenset(allowed), selection.scope.taxonomy_version,
                           known_chains=known,
                           policy_revision=selection.policy['revision'], target_revisions=revisions)
    return read


def _scope_key(plan: ArchivePlan, since: date | None) -> str:
    return sha256(canonical_json([plan.scope_hash, plan.taxonomy_version,
                                 sorted(plan.price_scopes), since.isoformat() if since else None])).hexdigest()


def _parts(manifest: Manifest, plan: ArchivePlan, *, today: date, priority: int, since: date | None,
           proposed_chains: set[str] | None = None) -> list[Part]:
    chains = plan.chains if proposed_chains is None else proposed_chains
    floor = since.strftime('%Y-%m') if since else ''
    recent = (today - timedelta(days=min(priority - 1, today.toordinal() - 1))).strftime('%Y-%m')
    price_areas = {(source, chain, geography) for source, admission in manifest.sources.items() if admission.level == 'B'
                   for chain, location, geography in admission.scopes if (chain, location) in plan.price_scopes}
    compatible = manifest.taxonomy_version == plan.taxonomy_version

    def selected(part):
        if part.kind == 'tombstone':
            return True  # Межа відкликання не є наповненням і не залежить від D13.
        if part.kind == 'dictionary':
            return bool(chains and not plan.scope.empty or any(p.kind == 'tombstone' for p in manifest.parts))
        if (part.chain not in chains and part.kind != 'statistic') or not chains or plan.scope.empty:
            return False
        if part.month != 'all' and part.month < floor:
            return False
        if part.kind == 'price' and proposed_chains is None and (part.source, part.chain, part.geography) not in price_areas:
            return False
        if plan.scope.restricted and (not compatible or not part.categories):
            return False
        return plan.scope.request_part(part.categories, compatible=compatible)

    def order(part):
        phase = {'dictionary': 0, 'tombstone': 1, 'product': 2}.get(part.kind, 3 if part.month >= recent else 4)
        period = -int(part.month.replace('-', '')) if part.month != 'all' else 0
        return phase, period, part.partition, part.shard

    return sorted(filter(selected, manifest.parts), key=order)


def _advertised(manifest: Manifest, chains: set[str], parts: list[Part]) -> dict:
    gaps = None if manifest.gaps is None else [gap for gap in manifest.gaps if gap.chain in chains or gap.chain == 'stat']
    origin_ids = {part.source for part in parts if part.kind != 'dictionary'}
    origin_ids.update(gap.source for gap in gaps or ())
    return dict(released_on=manifest.released_on,
                available_periods=sorted({p.month for p in parts if p.kind not in _SHARED and p.month != 'all'}),
                download_bytes=sum(p.compressed_bytes for p in parts), expanded_bytes=sum(p.expanded_bytes for p in parts),
                coverage=None if gaps is None else [gap.wire for gap in gaps],
                sources=[dict(id=source, level=admission.level, source_url=admission.source_url,
                              attribution=admission.attribution, permission=admission.permission,
                              rules_version=admission.rules_version)
                         for source in sorted(origin_ids) if (admission := manifest.sources.get(source)) is not None])


def _policy(plan: ArchivePlan, chains: set[str]) -> dict:
    return dict(chains=sorted(chains), scope=plan.scope_hash, taxonomy_version=plan.taxonomy_version,
                restricted=plan.scope.restricted)


def _same_head(snapshot: Manifest, delta: Manifest) -> bool:
    return delta.head_sha256 == snapshot.sha256 and all(snapshot.sources.get(key) == value for key, value in delta.sources.items()) and (
        snapshot.revision, snapshot.released_on, snapshot.schema_version, snapshot.taxonomy_version,
        snapshot.source_revisions, snapshot.gaps, next(p.sha256 for p in snapshot.parts if p.kind == 'dictionary')
    ) == (delta.revision, delta.released_on, delta.schema_version, delta.taxonomy_version,
          delta.source_revisions, delta.gaps, next(p.sha256 for p in delta.parts if p.kind == 'dictionary'))


async def _thread(fn, *args, cancel: Event | None = None, **kwargs):
    # Не закривати staging, доки потік ще читає/пише в нього.
    job = asyncio.create_task(asyncio.to_thread(fn, *args, **kwargs))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        if cancel is not None:
            cancel.set()
        with suppress(Exception):
            while not job.done():
                try:
                    await asyncio.shield(job)
                except asyncio.CancelledError:
                    continue
            job.result()
        raise


class BootstrapService:
    def __init__(self, database: Database, clock: Clock, *, session_id: UUID,
                 plan: Callable[..., Awaitable[ArchivePlan]], store: LocalBootstrapStore | None = None):
        self.db = database
        self.clock = clock
        self.plan = plan
        self.session_id = session_id
        self.store = store
        self._wake = asyncio.Event()
        self._closed = False
        self._refresh_lock = asyncio.Lock()
        self._command_lock = asyncio.Lock()
        self._step: asyncio.Task | None = None

    def selection_changed(self) -> None:
        """Після підтверджених змін мереж/обсягу не чекати добового таймера."""
        self._wake.set()

    async def verify_references(self, conn, entries: Sequence[VerifiedFact | Tombstone]) -> set[int]:
        """D7: у транзакції відновлення звірити факти, дати та маркери з чинним випуском."""
        if self.store is None or not entries:
            return set()
        await conn.execute("""SELECT source FROM reference_checkpoints
                              WHERE source = ANY($1::text[]) ORDER BY source FOR UPDATE""", sorted(LOCAL_SOURCES))
        keys, claims = [], []
        for entry in entries:
            if isinstance(entry, Tombstone):
                key, fact = entry.key, (None,) * 6
            else:
                point = entry.point
                key = reference_key(point)
                fact = (fact_digest(point), point.fetched_at, point.source_updated_at, point.input_sha256,
                        point.row_id, point.rules_version)
            keys.append((*key, entry.revision, entry.release_id))
            claims.append(fact)
        rows = await conn.fetch("""
            SELECT q.ordinality, r.fact_digest, p.fetched_at, p.source_updated_at, p.input_sha256,
                   p.row_id, p.rules_version
            FROM unnest($1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::date[],
                        $7::bigint[], $8::text[]) WITH ORDINALITY
                 AS q(source, chain, gtin, source_scope, price_kind, day, revision, release_id, ordinality)
            JOIN reference_revisions r USING (source, chain, gtin, source_scope, price_kind, day, revision, release_id)
            JOIN reference_checkpoints c USING (source)
            LEFT JOIN reference_prices p USING (source, chain, gtin, source_scope, price_kind, day)
            WHERE c.session_id = $9 AND r.revision <= c.revision
            """, *zip(*keys, strict=True), self.session_id)
        return {row['ordinality'] - 1 for row in rows if tuple(row)[1:] == claims[row['ordinality'] - 1]}

    async def preview(self, *, chains: Sequence[str], since: date | None = None) -> dict:
        """Показати розмір до підтвердження мереж, не оновлюючи БД або watermark."""
        today = self.clock.today()
        self._validate_since(since, today)
        if isinstance(chains, str) or any(not isinstance(chain, str) for chain in chains):
            raise ValueError('invalid_chains')
        requested = set(chains)
        async with self.db.acquire() as conn:
            plan = await self.plan(conn, lock=False)
            saved = await conn.fetchrow(_STATE)
        if requested - plan.known_chains:
            raise ValueError('invalid_chains')
        if not requested:
            requested = set(plan.known_chains)
        policy = _policy(plan, requested)
        result = dict(state='waiting', reason='no_archive', revision=None, released_on=None, available_periods=None,
                      download_bytes=None, expanded_bytes=None, coverage=None, sources=None, policy=policy)
        if self.store is None:
            return result
        try:
            snapshot = await _thread(self.store.manifest, 'snapshot', max_schema_version=self.db.schema_version, today=today)
            if snapshot is None:
                if saved['head_revision'] is not None:
                    result['reason'] = 'repository_unavailable'
                return result
            await _thread(self.store.attest, snapshot, persist=False)
        except BootstrapError as exc:
            return dict(result, state='error', reason=str(exc))
        except OSError:
            return dict(result, state='error', reason='repository_unavailable')
        if plan.scope.empty:
            reason = 'empty_scope'
        elif not requested:
            reason = 'no_selected_chains'
        elif plan.scope.restricted and snapshot.taxonomy_version != plan.taxonomy_version:
            reason = 'taxonomy_incompatible'
        else:
            reason = None
        parts = _parts(snapshot, plan, today=today, priority=saved['priority_days'], since=since,
                       proposed_chains=requested) if reason is None else []
        return dict(result, **_advertised(snapshot, requested, parts), revision=snapshot.revision,
                    state='ready' if reason is None else 'waiting', reason=reason)

    async def _state(self, state: str, reason: str | None = None) -> None:
        async with self.db.acquire() as conn:
            await conn.execute('UPDATE bootstrap_state SET state=$1, reason=$2 WHERE singleton AND enabled', state, reason)

    async def status(self) -> dict:
        async with self.db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
            saved = await conn.fetchrow(_STATE)
            plan = await self.plan(conn, lock=False)
            key = _scope_key(plan, saved['since_day'])
            summary = await conn.fetchrow('''
                SELECT array_agg(DISTINCT period ORDER BY period)
                           FILTER (WHERE period <> 'all' AND kind <> 'tombstone') AS periods,
                       sum(received_bytes)::bigint AS bytes, sum(accepted)::bigint AS accepted,
                       sum(excluded)::bigint AS excluded, sum(unselected)::bigint AS unselected,
                       sum(unclassified)::bigint AS unclassified,
                       sum(expired)::bigint AS expired, sum(conflicts)::bigint AS conflicts
                FROM bootstrap_parts WHERE scope_hash = $1
                ''', key)
        advertised = saved['advertised'] or {}
        return {
            'state': 'waiting' if self.store is None and saved['enabled'] else saved['state'],
            'reason': 'no_archive' if self.store is None and saved['enabled'] else saved['reason'],
            'enabled': saved['enabled'], 'priority_days': saved['priority_days'],
            'since': saved['since_day'].isoformat() if saved['since_day'] else None,
            'checked_at': saved['checked_at'].isoformat() if saved['checked_at'] else None,
            'revision': saved['head_revision'] if self.store is not None else None,
            'applied_revision': saved['applied_revision'],
            'released_on': advertised.get('released_on') if self.store is not None else None,
            'available_periods': advertised.get('available_periods') if self.store is not None else None,
            'received_periods': summary['periods'] or [],
            'download_bytes': advertised.get('download_bytes') if self.store is not None else None,
            'expanded_bytes': advertised.get('expanded_bytes') if self.store is not None else None,
            'received_bytes': summary['bytes'] or 0,
            **{key: summary[key] or 0 for key in ('accepted', 'excluded', 'unselected', 'unclassified', 'expired', 'conflicts')},
            'coverage': advertised.get('coverage') if self.store is not None else None,
            'sources': advertised.get('sources') if self.store is not None else None,
            'policy': _policy(plan, plan.chains),
        }

    async def _command(self, enabled: bool, *, update=None) -> dict:
        async with self._command_lock:
            if self._step is not None and not self._step.done():
                self._step.cancel()
                await asyncio.gather(self._step, return_exceptions=True)
            async with self.db.acquire() as conn:
                if update is not None:
                    await conn.execute('''
                        UPDATE bootstrap_state SET enabled=true, state='waiting', reason=NULL,
                               priority_days=$1, since_day=$2 WHERE singleton
                        ''', *update)
                else:
                    await conn.execute("""
                        UPDATE bootstrap_state SET enabled=$1, state=$2, reason=$3
                        WHERE singleton AND reason IS DISTINCT FROM 'choice_pending'
                        """, enabled, 'waiting' if enabled else 'paused', None if enabled else 'user_paused')
            self._wake.set()
        return await self.status()

    @staticmethod
    def _validate_since(since: date | None, today: date) -> None:
        if since is not None and (type(since) is not date or since > today):
            raise ValueError('invalid_since')

    async def choose(self, *, download: bool, since: date | None = None) -> dict:
        if type(download) is not bool:
            raise ValueError('invalid_download_choice')
        self._validate_since(since, self.clock.today())
        async with self._command_lock, self.db.acquire() as conn:
            changed = await conn.fetchval("""
                UPDATE bootstrap_state SET enabled=$1, since_day=$2, state=$3, reason=$4
                WHERE singleton AND reason='choice_pending' RETURNING singleton
                """, download, since if download else None, 'waiting' if download else 'paused',
                      None if download else 'user_skipped')
            if changed:
                self._wake.set()
        return await self.status()

    async def start(self, *, priority_days: int = 90, since: date | None = None) -> dict:
        if type(priority_days) is not int or not 1 <= priority_days <= 3660:
            raise ValueError('invalid_priority_days')
        self._validate_since(since, self.clock.today())
        return await self._command(True, update=(priority_days, since))

    async def stop(self) -> dict:
        return await self._command(False)

    async def resume(self) -> dict:
        return await self._command(True)

    async def run(self) -> None:
        """Завдання add-on'а; не блокує готовність БД чи локальний скан."""
        if self.store is None:
            return
        await self.db.wait_ready()
        async with self.db.acquire() as conn:
            if not await conn.fetchval("SELECT to_regclass('bootstrap_state') IS NOT NULL"):
                return
        while not self._closed:
            self._wake.clear()
            self._step = asyncio.create_task(self.refresh())
            try:
                await asyncio.shield(self._step)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    self._step.cancel()
                    await asyncio.gather(self._step, return_exceptions=True)
                    raise
            finally:
                self._step = None
            if self._closed:
                break
            sleepers = [asyncio.create_task(self._wake.wait()), asyncio.create_task(self.clock.sleep(_DAY))]
            try:
                await asyncio.wait(sleepers, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for sleeper in sleepers:
                    sleeper.cancel()
                await asyncio.gather(*sleepers, return_exceptions=True)

    async def close(self) -> None:
        self._closed = True
        self._wake.set()
        if self._step is not None:
            self._step.cancel()
            await asyncio.gather(self._step, return_exceptions=True)

    async def _guard(self, conn, expected: ArchivePlan, scope_hash: str, priority: int,
                     since: date | None, snapshot: Manifest) -> ArchivePlan:
        plan = await self.plan(conn, lock=True)
        saved = await conn.fetchrow(_STATE + ' FOR UPDATE')
        if (not saved['enabled'] or saved['since_day'] != since or saved['priority_days'] != priority
                or plan.policy_revision != expected.policy_revision or plan.target_revisions != expected.target_revisions
                or _scope_key(plan, since) != scope_hash or saved['head_sha256'] != snapshot.sha256):
            raise BootstrapError('selection_changed')
        return plan

    async def _space(self, part: Part) -> None:
        if (await _thread(shutil.disk_usage, self.store.staging)).free < part.expanded_bytes:
            raise BootstrapError('staging_disk_full')
        async with self.db.acquire() as conn:
            await self._database_space(conn, part)

    @staticmethod
    async def _database_space(conn, part: Part) -> None:
        row = await conn.fetchrow('''
            SELECT quota_bytes, reserve_bytes,
                   CASE WHEN has_database_privilege(current_database(), 'CONNECT')
                     OR pg_has_role('pg_read_all_stats', 'USAGE') THEN pg_database_size(current_database()) END AS used
            FROM catalog_storage_policy WHERE singleton FOR SHARE
            ''')
        if row is None or row['used'] is None:
            raise BootstrapError('storage_unknown')
        # Окрім задекларованого запасу враховуємо розмір нових даних і запис індексів/WAL.
        if row['used'] + row['reserve_bytes'] + part.expanded_bytes * 3 > row['quota_bytes']:
            raise BootstrapError('storage_insufficient')

    async def _activate(self, snapshot, manifest, part, expected, scope_hash, priority, since, today) -> None:
        async with self.db.acquire() as conn:
            if await conn.fetchval('SELECT 1 FROM bootstrap_parts WHERE scope_hash=$1 AND sha256=$2',
                                   scope_hash, part.sha256):
                return
        await self._space(part)
        stack = ExitStack()
        cancellation = Event()
        try:
            path = await _thread(self.store.part, manifest, part)
            verified = verify_part(path, manifest, part, staging_dir=self.store.staging, cancelled=cancellation.is_set)
            checked = await _thread(stack.enter_context, verified, cancel=cancellation)
            async with self.db.acquire() as conn, conn.transaction():
                plan = await self._guard(conn, expected, scope_hash, priority, since, snapshot)
                if await conn.fetchval('SELECT 1 FROM bootstrap_parts WHERE scope_hash=$1 AND sha256=$2',
                                       scope_hash, part.sha256):
                    return
                await self._database_space(conn, part)
                if part.kind != 'dictionary' and not await conn.fetchval('''
                    SELECT categories ?& $2::text[] FROM bootstrap_dictionary WHERE taxonomy_version=$1
                    ''', manifest.taxonomy_version, part.categories):
                    raise BootstrapError('missing_dictionary_dependency')
                # Один порядок блокувань до першого SKU всієї частини, не кожного пакета окремо.
                if checked.price_days:
                    await self.db.prepare_price_write(conn, checked.price_days)
                counts = Counter()
                while batch := await _thread(tuple, islice(checked.rows, _BATCH)):
                    await apply_batch(conn, batch, manifest, part, plan, scope_hash, since, today, counts,
                                      release_id=snapshot.sha256)
                await conn.execute('''
                    INSERT INTO bootstrap_parts (scope_hash, sha256, kind, period, received_bytes,
                                                 accepted, excluded, unselected, unclassified, expired, conflicts)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                    ''', scope_hash, part.sha256, part.kind, part.month, part.compressed_bytes,
                    counts['accepted'] - counts['expired'], counts['excluded'], counts['unselected'],
                    counts['unclassified'], counts['expired'], counts['conflicts'])
        finally:
            stack.close()

    async def _begin(self, snapshot: Manifest, plan: ArchivePlan, saved, parts: list[Part]):
        advertised = _advertised(snapshot, plan.chains, parts)
        async with self.db.acquire() as conn, conn.transaction():
            actual = await self.plan(conn, lock=True)
            current = await conn.fetchrow(_STATE + ' FOR UPDATE')
            if (not current['enabled'] or current['priority_days'] != saved['priority_days']
                    or current['since_day'] != saved['since_day']
                    or actual.policy_revision != plan.policy_revision or actual.target_revisions != plan.target_revisions
                    or _scope_key(plan, saved['since_day']) != _scope_key(actual, current['since_day'])):
                raise BootstrapError('selection_changed')
            previous = current['head_revision']
            if previous is not None and (snapshot.revision < previous or
                                         snapshot.revision == previous and snapshot.sha256 != current['head_sha256']):
                raise BootstrapError('release_replay')
            reference_heads = dict(await conn.fetch('SELECT source, revision FROM reference_checkpoints WHERE revision > 0'))
            if any(snapshot.source_revisions.get(source, 0) < revision for source, revision in reference_heads.items()):
                raise BootstrapError('source_revision_replay')
            await _thread(self.store.attest, snapshot)
            # Попередня редакція цієї сесії доступна до активації. Відкликання
            # обробляються першими; відновлена стара БД має UUID іншої сесії.
            await conn.execute('''
                UPDATE bootstrap_state SET head_revision=$1, head_sha256=$2, checked_at=$3, advertised=$4,
                       state='importing', reason=NULL WHERE singleton
                ''', snapshot.revision, snapshot.sha256, self.clock.now(), advertised)
            return current, reference_heads

    async def _refresh(self) -> None:
        # Без джерела status() сам показує no_archive. Не затираємо стан
        # іншого процесу, який продовжує імпорт у цю саму БД.
        if self.store is None:
            return
        async with self.db.acquire() as conn:
            saved = await conn.fetchrow(_STATE)
            if not saved['enabled']:
                return
            plan = await self.plan(conn, lock=False)

        waiting = 'empty_scope' if plan.scope.empty else 'no_selected_chains' if not plan.chains else None
        if waiting and saved['head_revision'] is None:
            await self._state('waiting', waiting)
            return
        today = self.clock.today()
        options = {'max_schema_version': self.db.schema_version, 'today': today}
        snapshot = await _thread(self.store.manifest, 'snapshot', **options)
        if snapshot is None:
            await self._state('waiting', 'no_archive' if saved['head_revision'] is None else 'repository_unavailable')
            return
        if waiting is None and plan.scope.restricted and snapshot.taxonomy_version != plan.taxonomy_version:
            waiting = 'taxonomy_incompatible'
        priority, since = saved['priority_days'], saved['since_day']
        scope_hash = _scope_key(plan, since)
        selection = _parts(snapshot, plan, today=today, priority=priority, since=since)
        previous, heads = await self._begin(snapshot, plan, saved, selection)
        manifest = snapshot
        if previous['applied_scope'] == scope_hash and previous['applied_revision'] != snapshot.revision:
            delta = await _thread(self.store.manifest, 'delta', **options)
            if (delta is not None and _same_head(snapshot, delta)
                    and (delta.base_revision, delta.base_sha256) == (previous['applied_revision'], previous['applied_sha256'])
                    and all(heads.get(source, 0) == revision for source, revision in delta.source_bases.items()
                            if source in LOCAL_SOURCES)):
                manifest = delta
                selection = _parts(delta, plan, today=today, priority=priority, since=since)
        if previous['applied_scope'] != scope_hash or previous['applied_sha256'] != snapshot.sha256:
            for part in selection:
                await self._activate(snapshot, manifest, part, plan, scope_hash, priority, since, today)
        async with self.db.acquire() as conn, conn.transaction():
            await self._guard(conn, plan, scope_hash, priority, since, snapshot)
            # Сесія процесу не відновлюється з дампу. Показуємо керовані факти
            # лише після звірки активного знімка, включно з усіма tombstones.
            for source, revision in sorted(snapshot.source_revisions.items()):
                if source in LOCAL_SOURCES:
                    await apply_release(conn, source, revision, (), current_session=self.session_id)
            if waiting == 'taxonomy_incompatible':
                await conn.execute("UPDATE bootstrap_state SET state='waiting', reason=$1 WHERE singleton", waiting)
                return
            await conn.execute('''
                UPDATE bootstrap_state SET applied_scope=$1, applied_revision=$2, applied_sha256=$3,
                       state=$4, reason=$5 WHERE singleton
                ''', scope_hash, snapshot.revision, snapshot.sha256,
                'waiting' if waiting else 'complete', waiting)

    async def refresh(self) -> None:
        """Одне оновлення, також шов S1 для перевіреного локального випуску."""
        async with self._refresh_lock:
            try:
                await self._refresh()
            except BootstrapError as exc:
                reason = str(exc)
                paused = reason in {'storage_unknown', 'storage_insufficient', 'staging_disk_full', 'selection_changed'}
                with suppress(DatabaseUnavailable):
                    await self._state('paused' if paused else 'error', reason)
                if reason == 'selection_changed':
                    self._wake.set()
            except (asyncpg.DiskFullError, PermissionError, OSError) as exc:
                disk = isinstance(exc, asyncpg.DiskFullError) or getattr(exc, 'errno', None) == errno.ENOSPC
                with suppress(DatabaseUnavailable):
                    await self._state('paused' if disk else 'error', 'storage_insufficient' if disk else 'repository_unavailable')
            except asyncpg.DeadlockDetectedError:
                with suppress(DatabaseUnavailable):
                    await self._state('paused', 'concurrent_write')
            except asyncpg.DataError:
                with suppress(DatabaseUnavailable):
                    await self._state('error', 'incompatible_data')
            except DatabaseUnavailable:
                return
