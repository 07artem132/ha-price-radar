"""Плановий прямий збір довідки, без участі стартових пакетів та оцінки цін."""

import asyncio
from collections import Counter, defaultdict
from collections.abc import Collection
from contextlib import suppress
from datetime import date, timedelta
from functools import partial

import asyncpg
from aiohttp import ClientError
from yarl import URL

from ..catalog.capacity import storage_gate
from ..catalog.runs import Runs, Selection, StaleWork
from ..clock import KYIV, Clock
from ..db import Database, DatabaseUnavailable
from ..geo import home_city
from ..http import HostBlocked, HostPaused, HttpClient
from ..package_history import checked_gtin
from ..providers.base import ProviderError
from . import DEFAULT_REFERENCE_SOURCES
from .minfin import MinfinProduct, MinfinSource, category_coverage, product_category
from .pereplata import PereplataQuery, fetch_pereplata, pereplata_query
from .storage import IndexEntry, ReferencePoint, read_index, write_index, write_page

_PEREPLATA_BUDGET = 300

type TargetCategories = dict[tuple[str, str], set[str | None]]


class _Paused(Exception):
    pass


class _NoLongerEligible(Exception):
    pass


class _Exhausted(Exception):
    pass


def _month(today: date, months_ago: int = 0) -> date:
    year, month = divmod(today.year * 12 + today.month - 1 - months_ago, 12)
    return date(year, month + 1, 1)


def _codes(gtins: Collection[str]) -> list[str]:
    # Збережені картки можуть містити UPC-A або GTIN-14 з індикатором 0.
    return [raw for code in gtins for raw in ((code, '0' + code, code[1:]) if code[0] == '0' else (code, '0' + code))]


def _blocked_reason(error: HostBlocked) -> str:
    return 'challenge_not_passed' if error.reason == 'challenge_not_passed' else 'browser_unavailable'


async def _targets(
    conn: asyncpg.Connection, selection: Selection, gtins: Collection[str] | None = None,
) -> TargetCategories:
    rows = await conn.fetch("""
        SELECT DISTINCT p.chain, p.ean, p.category FROM watch_products wp
        JOIN products p USING (product_key) JOIN watches w ON w.id = wp.watch_id
        WHERE p.ean IS NOT NULL AND ($1::text[] IS NULL OR p.ean = ANY($1))
          AND wp.role <> 'excluded' AND NOT w.dismissed
          AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
        """, _codes(gtins) if gtins is not None else None)
    chains = set(selection.value('chains'))
    targets: TargetCategories = defaultdict(set)
    for chain, ean, category in rows:
        if len(ean) not in (12, 13, 14) or chains and chain not in chains:
            continue
        if (gtin := checked_gtin(ean.zfill(13))) and gtin != '0000000000000':
            targets[chain, gtin].add(selection.scope.provider_category(chain, category))
    return targets


def _minfin_eligible(selection: Selection, targets: TargetCategories, key: str, entry: IndexEntry) -> bool:
    chain, gtin = key.split(':', 1)
    if not (categories := targets.get((chain, gtin))):
        return False
    return selection.scope.decide((*categories, product_category(entry.ref['page_url']))) == 'accepted'


def _pereplata_eligible(selection: Selection, targets: TargetCategories) -> set[str]:
    by_gtin = defaultdict(set)
    for (_, gtin), categories in targets.items():
        by_gtin[gtin].update(categories)
    return {gtin for gtin, categories in by_gtin.items() if selection.scope.decide(categories) == 'accepted'}


class ReferenceSources:
    def __init__(self, database: Database, runs: Runs, http: HttpClient, clock: Clock,
                 enabled: Collection[str] = DEFAULT_REFERENCE_SOURCES) -> None:
        self._db, self._runs, self._http, self._clock = database, runs, http, clock
        self._enabled = tuple(source for source in DEFAULT_REFERENCE_SOURCES if source in enabled)
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._enabled and self._db.schema_version >= 47 and (self._task is None or self._task.done()):
            self._task = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def health(self, *, ready: bool) -> dict:
        rows = {}
        if ready and self._db.schema_version >= 47:
            with suppress(DatabaseUnavailable):
                async with self._db.acquire() as conn:
                    rows = {row['source']: row for row in await conn.fetch('SELECT * FROM reference_collection')}
        status = {}
        for source in DEFAULT_REFERENCE_SOURCES:
            row = rows.get(source, {})
            item = {'state': row.get('state', 'ok'), 'reason': row.get('reason'),
                    'last_run': stamp.isoformat() if (stamp := row.get('last_run')) else None}
            if source not in self._enabled:
                item.update(state='disabled', reason=None)
            if source == 'minfin':
                item['indexed_at'] = indexed.isoformat() if (indexed := row.get('indexed_at')) else None
            elif source in self._enabled and (diagnostics := row.get('diagnostics')):
                item['diagnostics'] = diagnostics
            status[source] = item
        return status

    async def _run(self) -> None:
        collectors = {'minfin': self._minfin, 'pereplata': self._pereplata}
        for source in self._enabled:
            started = self._clock.now()
            diagnostics = Counter()
            state, reason = 'ok', None
            try:
                async with self._db.acquire() as conn, conn.transaction():
                    selection = await self._guard(conn)
                await collectors[source](selection, diagnostics)
            except DatabaseUnavailable:
                continue
            except _Exhausted:
                reason = 'budget_exhausted'
            except StaleWork:
                state, reason = 'paused', 'scope_changed'
            except _Paused as exc:
                state, reason = 'paused', str(exc)
            except HostPaused:
                state, reason = 'paused', 'host_paused'
            except HostBlocked as exc:
                state, reason = 'paused', _blocked_reason(exc)
            except ProviderError as exc:
                if isinstance(exc.__cause__, HostBlocked):
                    state, reason = 'paused', _blocked_reason(exc.__cause__)
                else:
                    state, reason = ('paused' if exc.kind in ('blocked', 'paused') else 'error'), exc.kind
            except (ClientError, OSError, TimeoutError):
                state, reason = 'error', 'unavailable'
            with suppress(DatabaseUnavailable):
                async with self._db.acquire() as conn:
                    await conn.execute("""
                        INSERT INTO reference_collection AS r (source, state, last_run, reason, diagnostics)
                        VALUES ($1, $2, $3, $4, $5)
                        ON CONFLICT (source) DO UPDATE SET state = EXCLUDED.state, last_run = EXCLUDED.last_run,
                            reason = EXCLUDED.reason, diagnostics = EXCLUDED.diagnostics
                        WHERE r.last_run IS NULL OR r.last_run <= EXCLUDED.last_run
                        """, source, state, started, reason or next(iter(diagnostics), None), dict(diagnostics))

    async def _guard(self, conn: asyncpg.Connection, expected: Selection | None = None) -> Selection:
        current = (await self._runs.selection(conn, lock=True) if expected is None
                   else await self._runs.guard_scope(conn, expected))
        if current.scope.empty:
            raise _Paused('empty_scope')
        if reason := await storage_gate(conn):
            raise _Paused(reason)
        return current

    async def _before_minfin_index(self, selection: Selection) -> None:
        async with self._db.acquire() as conn, conn.transaction():
            await self._guard(conn, selection)

    async def _index_minfin(self, selection: Selection, minfin: MinfinSource) -> None:
        products = {}
        for category in await minfin.categories():
            coverage = category_coverage(category)
            if selection.scope.restricted and (not coverage or not selection.scope.request_part(coverage)):
                continue
            for page in await minfin.products(category):
                if page not in products and selection.scope.decide((product_category(page),)) == 'accepted':
                    products[page] = await minfin.product(page)
        now = self._clock.now()
        async with self._db.acquire() as conn, conn.transaction():
            await self._guard(conn, selection)
            candidates = defaultdict(list)
            graph_codes = defaultdict(set)
            for product in products.values():
                for chain, gtin in product.gtins.items():
                    candidates[f'{chain}:{gtin}'].append((chain, gtin, product))
                    graph_codes[product.svg_url, chain].add(gtin)
            # Невідома історія заміни не стає цінами нового представника.
            changes = {(product.source_url, chain): gtin for product in products.values()
                       for chain, gtin in product.gtins.items()}
            previous = {(page, chain): (gtin, cutoff) for page, chain, gtin, cutoff in await conn.fetch("""
                SELECT page_url, chain, gtin, verified_from FROM reference_minfin_bindings
                WHERE page_url = ANY($1::text[]) FOR UPDATE
                """, list(products))}
            day = now.astimezone(KYIV).date()
            bounds = {key: (day if key in previous and previous[key][0] != gtin else previous.get(key, (gtin, None))[1])
                      for key, gtin in changes.items()}
            if changes:
                await conn.executemany("""
                    INSERT INTO reference_minfin_bindings (page_url, chain, gtin, verified_from)
                    VALUES ($1, $2, $3, $4)
                    ON CONFLICT (page_url, chain) DO UPDATE SET gtin = EXCLUDED.gtin, verified_from = EXCLUDED.verified_from
                    """, ((*key, gtin, bounds[key]) for key, gtin in changes.items()))
            entries, ambiguous = [], []
            for key, matches in candidates.items():
                chain, _, product = matches[0]
                if len(matches) != 1 or len(graph_codes[product.svg_url, chain]) != 1:
                    ambiguous.append(key)
                    continue
                bound = bounds[product.source_url, chain]
                entries.append(IndexEntry(key, {'page_url': product.source_url, 'svg_url': str(product.svg_url),
                                               'from': bound.isoformat() if bound else None}, now))
            if ambiguous:
                await conn.execute("DELETE FROM reference_index WHERE source='minfin' AND key=ANY($1::text[])", ambiguous)
            if selection.scope.restricted and products:
                await conn.execute("""
                    DELETE FROM reference_index WHERE source = 'minfin' AND ref->>'page_url' = ANY($1::text[])
                    AND NOT (key = ANY($2::text[]))
                    """, list(products), [entry.key for entry in entries])
            await write_index(conn, 'minfin', entries, replace=not selection.scope.restricted)
            await conn.execute("""
                INSERT INTO reference_collection (source, indexed_at, index_scope) VALUES ('minfin', $1, $2)
                ON CONFLICT (source) DO UPDATE SET indexed_at = EXCLUDED.indexed_at, index_scope = EXCLUDED.index_scope,
                    invalid_index_day = NULL, invalid_index_scope = NULL
                """, now, selection.scope_hash)

    async def _minfin(self, selection: Selection, _diagnostics: Counter) -> None:
        index = MinfinSource(self._http, self._clock, browser_fallback=not selection.scope.restricted,
                             before_send=partial(self._before_minfin_index, selection))
        async with self._db.acquire() as conn:
            refreshed = await conn.fetchrow("""
                SELECT indexed_at, index_scope, invalid_index_day, invalid_index_scope
                FROM reference_collection WHERE source='minfin'
                """)
        today = self._clock.today()
        if (refreshed and refreshed['invalid_index_scope'] == selection.scope_hash
                and today - refreshed['invalid_index_day'] < timedelta(days=7)):
            raise ProviderError('format_changed')
        if (not refreshed or not refreshed['indexed_at'] or refreshed['index_scope'] != selection.scope_hash
                or today - refreshed['indexed_at'].astimezone(KYIV).date() >= timedelta(days=7)):
            # Залишаємо останній повний індекс, але не збираємо нові ціни за ним,
            # якщо актуальну відповідність карток перевірити не вдалося.
            try:
                await self._index_minfin(selection, index)
            except ProviderError as exc:
                if exc.kind == 'format_changed':
                    async with self._db.acquire() as conn, conn.transaction():
                        await self._guard(conn, selection)
                        await conn.execute("""
                            INSERT INTO reference_collection (source, invalid_index_day, invalid_index_scope)
                            VALUES ('minfin', $1, $2)
                            ON CONFLICT (source) DO UPDATE SET invalid_index_day=EXCLUDED.invalid_index_day,
                                invalid_index_scope=EXCLUDED.invalid_index_scope
                            """, today, selection.scope_hash)
                raise
        async with self._db.acquire() as conn:
            targets = await _targets(conn, selection)
            entries = await read_index(conn, 'minfin', [f'{chain}:{gtin}' for chain, gtin in targets])
            progress = {key: (day, set(months)) for key, day, months in await conn.fetch("""
                SELECT key, graph_day, backfill_months FROM reference_index WHERE source='minfin' AND key = ANY($1::text[])
                """, list(entries))}
        graphs = defaultdict(dict)
        for key, entry in entries.items():
            if _minfin_eligible(selection, targets, key, entry):
                graphs[entry.ref['svg_url']][key] = entry
        months = tuple(_month(today, offset) for offset in range(1, 7))
        graph_error = None
        for url, entries in graphs.items():
            for month in (None, *months):
                if month is None:
                    pending = {key: entry for key, entry in entries.items() if progress[key][0] != today}
                else:
                    pending = {key: entry for key, entry in entries.items()
                               if entry.backfilled_at is None and month not in progress[key][1]}
                if not pending:
                    continue
                try:
                    await self._graph(selection, url, pending, month, today, months)
                except _NoLongerEligible:
                    continue
                except ProviderError as exc:
                    if exc.kind in ('blocked', 'paused'):
                        raise
                    graph_error = graph_error or exc
        if graph_error is not None:
            raise graph_error

    async def _graph(self, selection: Selection, url: str, entries: dict[str, IndexEntry], month: date | None,
                     today: date, months: tuple[date, ...]) -> None:
        gtins = {key.split(':', 1)[1] for key in entries}

        async def eligible(conn):
            current = await self._guard(conn, selection)
            targets = await _targets(conn, current, gtins)
            live = await read_index(conn, 'minfin', list(entries))
            filtered = {key: entry for key, entry in entries.items() if key in live and live[key].ref == entry.ref
                        and _minfin_eligible(current, targets, key, entry)}
            if not filtered:
                raise _NoLongerEligible
            return filtered

        async def before_send() -> None:
            async with self._db.acquire() as conn, conn.transaction():
                await eligible(conn)

        minfin = MinfinSource(self._http, self._clock, browser_fallback=not selection.scope.restricted,
                              before_send=before_send)
        rows = await minfin.daily(MinfinProduct(next(iter(entries.values())).ref['page_url'], URL(url, encoded=True), {}),
                                  month=month)
        async with self._db.acquire() as conn, conn.transaction():
            live = await eligible(conn)
            wanted = defaultdict(list)
            for key, entry in live.items():
                chain, gtin = key.split(':', 1)
                cutoff = entry.ref.get('from')
                wanted[chain].append((gtin, entry.ref['page_url'], date.fromisoformat(cutoff) if cutoff else date.min))
            await write_page(conn, (ReferencePoint('minfin', row.chain, gtin, row.source_scope, row.price_kind,
                                                   row.day, row.price, source_url=page, fetched_at=row.fetched_at)
                                    for row in rows if row.day <= today
                                    for gtin, page, cutoff in wanted[row.chain] if row.day >= cutoff))
            if month is None:
                await conn.execute("UPDATE reference_index SET graph_day = $2 WHERE source='minfin' AND key=ANY($1)",
                                   list(live), today)
            else:
                await conn.execute("""
                    UPDATE reference_index SET backfill_months = array_append(backfill_months, $2::date)
                    WHERE source='minfin' AND key=ANY($1::text[]) AND NOT ($2 = ANY(backfill_months))
                    """, list(live), month)
            await conn.execute("""
                UPDATE reference_index SET backfilled_at=$2, backfill_months='{}'
                WHERE source='minfin' AND key=ANY($1::text[]) AND graph_day IS NOT NULL
                    AND backfilled_at IS NULL AND backfill_months @> $3::date[]
                """, list(live), self._clock.now(), months)

    async def _pereplata(self, selection: Selection, diagnostics: Counter) -> None:
        async with self._db.acquire() as conn:
            settings, _ = await self._db._settings_state(conn)
            gtins = _pereplata_eligible(selection, await _targets(conn, selection))
            last = await read_index(conn, 'pereplata', sorted(gtins)) if gtins else {}
        city = home_city((settings['latitude'], settings['longitude']), settings['city_override']) if settings else None
        today = self._clock.today()
        queue = sorted(gtins, key=lambda code: (code in last, last[code].checked_at if code in last else None, code))
        for code in queue:
            if code in last and last[code].checked_at.astimezone(KYIV).date() >= today:
                continue
            query = pereplata_query(code, city)
            reservation_day = None

            async def before_send() -> None:
                nonlocal reservation_day
                async with self._db.acquire() as conn, conn.transaction():
                    await self._pereplata_guard(conn, selection, query)
                    day = self._clock.today()
                    now = self._clock.now()
                    await conn.execute("INSERT INTO reference_collection (source) VALUES ('pereplata') ON CONFLICT DO NOTHING")
                    budget_day, requests = await conn.fetchrow("""
                        SELECT budget_day, requests FROM reference_collection WHERE source='pereplata' FOR UPDATE
                        """)
                    if budget_day is not None and (budget_day > day or (budget_day == day and requests >= _PEREPLATA_BUDGET)):
                        raise _Exhausted
                    if reservation_day != day:
                        entry = await conn.fetchval("SELECT checked_at FROM reference_index WHERE source='pereplata' AND key=$1", code)
                        if entry and entry.astimezone(KYIV).date() >= day:
                            raise _NoLongerEligible
                        # Денний резерв, а не результат відповіді; зберігається після зміни обсягу.
                        await write_index(conn, 'pereplata', [IndexEntry(code, {}, now)])
                    await conn.execute("""
                        UPDATE reference_collection SET budget_day=$1, requests=$2 WHERE source='pereplata'
                        """, day, requests + 1 if budget_day == day else 1)
                reservation_day = day

            try:
                result = await fetch_pereplata(self._http, self._clock, query,
                                               browser_fallback=not selection.scope.restricted,
                                               before_send=before_send)
                async with self._db.acquire() as conn, conn.transaction():
                    await self._pereplata_guard(conn, selection, query)
                    written = await write_page(conn, result.points)
                diagnostics.update(item.reason for item in result.diagnostics)
                diagnostics.update(reason for _, reason in written.errors)
                if any(item.reason.startswith('http_') or item.reason == 'invalid_encoding' for item in result.diagnostics):
                    raise ProviderError('unavailable')
            except _NoLongerEligible:
                continue

    async def _pereplata_guard(self, conn: asyncpg.Connection, selection: Selection, query: PereplataQuery) -> None:
        current = await self._guard(conn, selection)
        if query.gtin not in _pereplata_eligible(current, await _targets(conn, current, (query.gtin,))):
            raise _NoLongerEligible
        settings, _ = await self._db._settings_state(conn)
        city = home_city((settings['latitude'], settings['longitude']), settings['city_override']) if settings else None
        if pereplata_query(query.gtin, city).slug != query.slug:
            raise _Paused('scope_changed')
