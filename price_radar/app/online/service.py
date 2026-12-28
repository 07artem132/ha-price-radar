"""Планувальник виконує один обмежений зріз; HTTP і PostgreSQL мають спільні межі застосунку."""

import asyncio
import re
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from urllib.parse import urlsplit

import aiohttp
from asyncpg import Connection

from ..analysis import DEFAULT_MIN_REAL_DISCOUNT, SUMMARY_HISTORY_DAYS, evaluate
from ..catalog.scope import CollectionScope, SelectedRows
from ..catalog.taxonomy import CLASSIFICATION_VERSION, Category
from ..catalog_registry import active_catalog_tree
from ..clock import KYIV, Clock
from ..db import Database
from ..history import storage
from ..history.contract import DailyFacts, DailyPoint
from ..http import HostPaused, HttpClient, HttpResponse
from ..providers.base import Offer
from ..quantity_offers import Unit
from ..settings import InvalidSettings
from .basket import BasketOffer, BasketPrice, OrderKey
from .history import OnlineHistory, decode_tiers, merchandise_price, no_points, quantity_points
from .prom import PromOnlineSource
from .rozetka import RozetkaSource
from .selection import READERS, Selection, known_source, parse_targets, source_status
from .sources import MAX_STOREFRONT_DETAILS, OnlineObservation, OnlineSelection

FRESH_FOR = timedelta(hours=24)
_MAX_PAGE_BYTES = 4 * 1024 * 1024
_MAX_BASKET_KEYS = 100
_MAX_BASKET_OFFERS = 300
_INVALID_PG_TEXT = re.compile(r"[\x00\ud800-\udfff]")
_STOREFRONT_READERS = {reader.source: reader for reader in (PromOnlineSource, RozetkaSource)}
OnlineBudget = Callable[[str], Awaitable[None]]
StorageGate = Callable[[Connection], Awaitable[str | None]]
_POLICIES = ["policy_revision", "policy.catalog_collection_mode", "policy.catalog_included_categories",
             "policy.catalog_excluded_categories"]
_REASONS = {"partial": "incomplete_source_evidence", "not_seen": "not_in_selected_slice",
            "closed": "listing_gone", "unknown_availability": "availability_not_confirmed",
            "format_changed": "source_format_changed", "unavailable": "source_unavailable",
            "unsupported": "unsupported_online_target"}


class OnlineBudgetDenied(Exception):
    """Відмова спільного лічильника; reason — його стабільний код."""


class _Superseded(Exception):
    pass


@dataclass(frozen=True, slots=True)
class OnlineJob:
    window_day: date
    selection_revision: int
    policy_revision: int
    classification_version: int
    registry_revision: int
    selection: Selection
    related: tuple[Selection, ...]

    @property
    def window(self) -> tuple:
        return (self.window_day, self.selection_revision, self.policy_revision, self.classification_version,
                self.registry_revision)


@dataclass(frozen=True, slots=True)
class _Snapshot:
    revision: int
    targets: tuple[Selection, ...]
    policy_revision: int
    registry_revision: int
    scope: CollectionScope
    tree: tuple[Category, ...]

    def matches(self, job: OnlineJob) -> bool:
        return (job.selection_revision == self.revision and job.policy_revision == self.policy_revision
                and job.classification_version == CLASSIFICATION_VERSION
                and job.registry_revision == self.registry_revision and job.selection in self.targets
                and self.allows(job.selection) and all(self.allows(target) for target in job.related))

    def selected_zones(self, source: str | None = None) -> dict[str, str]:
        return {target.id: target.zone for target in self.targets
                if (source is None or target.source == source) and self.allows(target)}

    def allows(self, selection: Selection) -> bool:
        return selection.scope_reason(self.scope) is None


async def _policy_scope(connection: Connection, tree: tuple[Category, ...]) -> tuple[int, CollectionScope]:
    rules = dict(await connection.fetch("SELECT key, value FROM settings WHERE key = ANY($1::text[])", _POLICIES))
    scope = CollectionScope.from_policy({"global": {
        name.removeprefix("policy."): {"value": rules.get(name, default)}
        for name, default in zip(_POLICIES[1:], ("all", (), ()), strict=True)
    }}, tree)
    return rules.get("policy_revision", 0), scope


async def _target_reports(
    conn: Connection, targets: tuple[Selection, ...], scope: CollectionScope, tree: tuple[Category, ...],
    reports: dict, now: datetime, *, labels: bool,
) -> list[dict]:
    """Підписи для адміністратора, не частина ключа цілі чи звіту пілоту."""
    results = []
    exact = {}
    titles = {node.key: node.title for node in tree} if labels and targets else {}
    for target in targets:
        key = target.id
        reason = target.scope_reason(scope)
        latest = reports.get(key)
        row = dict(target.payload(), latest=latest, scope_reason=reason)
        results.append(row)
        if not labels or reason:
            continue
        groups = target.section_groups()
        if len(groups) == 1 and groups[0] in scope.mapped_groups(target.source):
            row["section_title"] = titles[groups[0]]
        if target.target.kind != "category":
            exact[key] = row
    if not exact:
        return results

    # Спільний SKU міг оновитися в іншій зоні. Перевіряємо останній результат саме цієї
    # цілі навіть після зміни порядку. Вікно до опівночі може завершитись наступного дня.
    cutoff = now - FRESH_FOR
    matches = {}
    async for row in conn.cursor("""
        WITH recent AS (
            SELECT DISTINCT ON (target_id) target_id, accepted FROM online_runs
            WHERE target_id = ANY($1::text[]) AND window_day >= $3 AND finished_at > $4 AND finished_at <= $2
            ORDER BY target_id, finished_at DESC, window_day DESC, selection_revision DESC,
                     policy_revision DESC, registry_revision DESC, classification_version DESC
        )
        SELECT target_id, o.source, o.native_category, o.facts->>'title' AS title
        FROM recent JOIN online_target_observations t USING (target_id) JOIN online_observations o USING (product_key)
        WHERE recent.accepted = 1 AND o.observed_at <= $2 AND o.expires_at > $2
            AND NOT o.quarantined AND o.closed_at IS NULL AND o.facts->>'availability' = 'in_stock'
    """, list(exact), now, cutoff.astimezone(KYIV).date() - timedelta(days=1), cutoff):
        category = scope.provider_category(row["source"], row["native_category"])
        if scope.decide((category,)) != "accepted":
            continue
        key = row["target_id"]
        matches[key] = None if key in matches else row["title"]
    for key, title in matches.items():
        if title:
            exact[key]["display_title"] = title
    return results


async def _snapshot(connection: Connection, *, lock: bool = False) -> _Snapshot:
    tree, registry_revision = await active_catalog_tree(connection, lock=lock)
    if lock:
        # Кожна зміна глобальної політики оновлює policy_revision у тій самій транзакції.
        if await connection.fetchval("SELECT true FROM settings WHERE key = 'policy_revision' FOR SHARE") is None:
            # На чистій інсталяції перший запис політики ще може вставити рядок.
            await connection.execute("LOCK TABLE settings IN SHARE MODE")
    selected = await connection.fetchrow("SELECT revision, targets FROM online_selection" + (" FOR UPDATE" if lock else ""))
    policy_revision, scope = await _policy_scope(connection, tree)
    return _Snapshot(selected["revision"], parse_targets(selected["targets"]), policy_revision, registry_revision, scope, tree)


async def selection_diagnostics(conn: Connection, *, now: datetime, today: date, enabled: bool,
                                include_windows: bool = False) -> dict:
    """Діагностика з узгодженого знімка БД без клієнта HTTP."""
    state = await _snapshot(conn)
    reports = {}
    coverage = []
    freshness = []
    windows = []
    proof_scope = {"selection_revision": state.revision, "policy_revision": state.policy_revision,
                   "classification_version": CLASSIFICATION_VERSION, "registry_revision": state.registry_revision}
    active = {target.id: target.source for target in state.targets if state.allows(target)}
    ids = list(active)
    if state.targets:
        oldest = today - timedelta(days=29)
        token = tuple(proof_scope.values())
        projection = "" if include_windows else "DISTINCT ON (target_id)"
        rows = await conn.fetch(f"""
            SELECT {projection} target_id, source, window_day, finished_at, status, reason,
                   requests, inspected, accepted, excluded, unselected, unclassified, unresolved
            FROM online_runs WHERE target_id = ANY($1::text[]) AND window_day BETWEEN $2 AND $3
                AND finished_at <= $4 AND selection_revision = $5 AND policy_revision = $6
                AND classification_version = $7 AND registry_revision = $8
            ORDER BY target_id, window_day DESC
        """, [target.id for target in state.targets], oldest, today, now, *token)
        for row in rows:
            if row["target_id"] not in reports:
                reports[row["target_id"]] = {key: value.isoformat() if isinstance(value, date) else value
                                             for key, value in dict(row).items() if key not in {"target_id", "source"}}
        # Публічне зведення показує історію джерела; локальний доказ — лише чинні цілі цієї редакції.
        current_runs = """
            AND r.target_id = ANY($3::text[]) AND r.selection_revision = $4 AND r.policy_revision = $5
            AND r.classification_version = $6 AND r.registry_revision = $7
        """ if include_windows else ""
        summary_scope = proof_scope if include_windows else {}
        coverage = [dict(row, mode="selection", **summary_scope) for row in await conn.fetch(f"""
            SELECT r.source, v.days, r.status, r.reason, count(*) AS completed_runs,
                   sum(r.requests) AS requests, sum(r.inspected) AS inspected, sum(r.accepted) AS accepted,
                   sum(r.excluded) AS excluded, sum(r.unselected) AS unselected,
                   sum(r.unclassified) AS unclassified, sum(r.unresolved) AS unresolved
            FROM online_runs r CROSS JOIN (VALUES (7), (30)) v(days)
            WHERE r.window_day BETWEEN $1::date - (v.days - 1) AND $1::date AND r.finished_at <= $2 {current_runs}
            GROUP BY r.source, v.days, r.status, r.reason
            ORDER BY r.source, v.days, r.status, r.reason
        """, today, now, *((ids, *token) if include_windows else ()))]
        counts = ({source: dict.fromkeys(("fresh", "stale", "unavailable", "closed"), 0)
                   for source in set(active.values())} if include_windows else {})
        async for row in conn.cursor("""
            SELECT source, native_category, closed_at, expires_at, quarantined, facts->>'availability' AS stock
            FROM online_observations o WHERE EXISTS (
                SELECT FROM online_target_observations t
                WHERE t.product_key = o.product_key AND t.target_id = ANY($1::text[])
            )
        """, ids):
            if state.scope.decide((state.scope.provider_category(row["source"], row["native_category"]),)) != "accepted":
                continue
            source = row["source"]
            if (counts_row := counts.get(source)) is None:
                counts[source] = counts_row = dict.fromkeys(("fresh", "stale", "unavailable", "closed"), 0)
            status, _ = _offer_state(row, row["stock"], now)
            counts_row[status] += 1
        freshness = [dict(counts[source], source=source, mode="selection", **summary_scope)
                     for source in sorted(counts)]
        if include_windows:
            windows = [dict(row, mode="selection", **proof_scope) for row in rows if row["target_id"] in active]
    result = {"revision": state.revision, "enabled": enabled, "sources": source_status(),
              "targets": await _target_reports(conn, state.targets, state.scope, state.tree, reports, now,
                                               labels=not include_windows),
              "coverage": coverage, "freshness": freshness}
    if include_windows:
        result.update(windows=windows, active_targets=ids, proof_scope=proof_scope)
    return result


def _offer_payload(item: OnlineObservation) -> dict:
    return {
        "product_key": item.product_key, "source": item.source, "seller_id": item.seller_id,
        "listing_id": item.listing_id, "variant_id": item.variant_id, "title": item.title, "url": item.url,
        "image": item.image, "gtin": item.gtin, "condition": item.condition, "complete": item.complete,
        "availability": item.availability, "package_count": item.package_count,
        "price_kop": item.price_kop if item.availability == "in_stock" else None,
        "stock_qty": item.stock_qty if item.availability == "in_stock" else None,
        "quantity_terms": [
            {key: str(value) if isinstance(value, Decimal) else value for key, value in asdict(tier).items()}
            for tier in item.quantity_terms
        ] if item.availability == "in_stock" else [],
    }


class _PageTooLarge(aiohttp.ClientError):
    pass


async def _read_page(response: aiohttp.ClientResponse) -> bytes:
    if response.status != 200:
        # Зберігаємо тільки префікс, потрібний спільному клієнту для виявлення challenge.
        return await response.content.read(4096)
    size = 0
    chunks = []
    async for chunk in response.content.iter_any():
        size += len(chunk)
        if size > _MAX_PAGE_BYTES:
            raise _PageTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


class _RunHttp:
    def __init__(self, http: HttpClient, check: Callable[[], Awaitable[_Snapshot]], budget: OnlineBudget, *,
                 keep_partial: bool) -> None:
        self._http = http
        self._check = check
        self._budget = budget
        self._keep_partial = keep_partial
        self._stopped: dict[str, str] = {}
        self.attempts: list[str] = []
        self.failures: dict[str, str] = {}

    async def request(self, method: str, url: str, *, browser_fallback: bool, single_attempt: bool) -> HttpResponse:
        assert method == "GET" and not browser_fallback and single_attempt
        host = urlsplit(url).netloc
        if reason := self._stopped.get(host):
            self.failures[url] = reason
            raise aiohttp.ClientError(reason)

        async def before_send() -> None:
            await self._check()
            await self._budget(host)
            # Ліміт спільного хоста може очікувати. Застарілий вибір після очікування не відправляємо.
            await self._check()
            self.attempts.append(url)

        try:
            result = await self._http.request(method, url, browser_fallback=False, single_attempt=True,
                                              before_send=before_send, read_body=_read_page)
        except (HostPaused, OnlineBudgetDenied) as exc:
            if not self._keep_partial:
                raise
            # Зупиняємо хост, але не втрачаємо докази з уже отриманих карток.
            reason = _pause_reason(exc) if isinstance(exc, HostPaused) else str(exc)
            self._stopped[host] = self.failures[url] = reason
            raise aiohttp.ClientError(reason) from exc
        except _PageTooLarge:
            self.failures[url] = "source_page_too_large"
            raise
        except TimeoutError:
            self.failures[url] = "timeout"
            raise
        except aiohttp.ClientError:
            self.failures[url] = "transport_error"
            raise
        if result.status != 200:
            self.failures[url] = f"http_{result.status}"
        return result


def _pause_reason(exc: HostPaused) -> str:
    return f"http_{exc.status}" if exc.status is not None else "host_paused"


def _page_batches(group: list[Selection]) -> list[list[Selection]]:
    reader = _STOREFRONT_READERS.get(group[0].source)
    if reader is None or group[0].target.section is None:
        return [group]
    listings: dict[str, int] = {}
    batches: list[list[Selection]] = [[]]
    for selection in group:
        listing = reader.listing_id(selection.target)
        index = listings.setdefault(listing, len(listings) // MAX_STOREFRONT_DETAILS) if listing is not None else 0
        if index == len(batches):
            batches.append([])
        batches[index].append(selection)
    return batches


def _storefront_metrics(results: tuple[OnlineSelection, ...], request: _RunHttp,
                        section: str) -> list[tuple[str | None, int]]:
    owners = {section: 0}
    category_index = 0
    for index, result in enumerate(results):
        if result.detail_url is not None:
            owners.setdefault(result.detail_url, index)
        elif result.target.kind == "category":
            category_index = index
    counts = [0] * len(results)
    for url in request.attempts:
        counts[owners.get(url, category_index)] += 1
    return [(request.failures.get(result.detail_url or section), count)
            for result, count in zip(results, counts, strict=True)]


class OnlineService:
    def __init__(self, database: Database, http: HttpClient, clock: Clock, *,
                 enabled: Callable[[], bool] = lambda: True, storage_gate: StorageGate | None = None) -> None:
        self._db = database
        self._http = http
        self._clock = clock
        self._enabled = enabled
        self._storage_gate = storage_gate
        self._run_lock = asyncio.Lock()

    async def selection(self) -> dict:
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            return await selection_diagnostics(conn, now=self._clock.now(), today=self._clock.today(),
                                               enabled=self._enabled())

    async def save_selection(self, data: dict) -> dict:
        if (data.keys() != {"revision", "targets"} or type(data["revision"]) is not int
                or not 0 <= data["revision"] < 2**63 - 1):
            raise InvalidSettings("invalid_online_selection")
        targets = parse_targets(data["targets"])
        async with self._db.acquire() as conn, conn.transaction():
            changed = await conn.fetchval("""
                UPDATE online_selection SET revision = revision + 1, targets = $2
                WHERE revision = $1 RETURNING revision
            """, data["revision"], [target.payload() for target in targets])
            if changed is None:
                raise InvalidSettings("stale_online_selection", status=409)
            tree, _ = await active_catalog_tree(conn)
            _, scope = await _policy_scope(conn, tree)
            summaries = await _target_reports(conn, targets, scope, tree, {}, self._clock.now(), labels=True)
        return {"revision": changed, "enabled": self._enabled(), "sources": source_status(),
                "targets": summaries, "coverage": [], "freshness": []}

    async def jobs(self, day: date) -> tuple[OnlineJob, ...]:
        """Поточний вибір для дня нічного вікна (може початися до півночі)."""
        if not self._enabled():
            return ()
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            state = await _snapshot(conn)
            if state.scope.empty:
                return ()
            done = await conn.fetch("""
                SELECT target_id FROM online_runs WHERE window_day = $1 AND selection_revision = $2
                    AND policy_revision = $3 AND classification_version = $4 AND registry_revision = $5
            """, day, state.revision, state.policy_revision, CLASSIFICATION_VERSION, state.registry_revision)
        done_ids = {row["target_id"] for row in done}
        groups = defaultdict(list)
        for target in state.targets:
            if target.id not in done_ids and state.allows(target):
                groups[target.page_key].append(target)
        return tuple(OnlineJob(day, state.revision, state.policy_revision, CLASSIFICATION_VERSION,
                               state.registry_revision, batch[0], tuple(batch[1:]))
                     for group in groups.values() for batch in _page_batches(group))

    async def run(self, job: OnlineJob, *, budget: OnlineBudget,
                  permits_commit: Callable[[Connection], Awaitable[bool]] | None = None) -> dict:
        """Одна сторінка для сумісних цілей. `budget(host)` — резерв кожної спроби спільного нічного бюджету."""
        async with self._run_lock:
            try:
                state = await self._check(job)
                async with self._db.acquire() as conn:
                    if await self._done(conn, job):
                        return {"status": "already_finished"}
                    if self._storage_gate is not None and (reason := await self._storage_gate(conn)) is not None:
                        return {"status": "unavailable", "reason": reason}
                selection = job.selection
                targets = (selection.target, *(other.target for other in job.related))
                reader = READERS[selection.source]
                section = selection.target.section if selection.source in _STOREFRONT_READERS else None
                request = _RunHttp(self._http, lambda: self._check(job), budget, keep_partial=section is not None)
                source = (PromOnlineSource(request, self._clock, classify_detail=lambda native:
                                           state.scope.decide((state.scope.provider_category(selection.source, native),)))
                          if reader is PromOnlineSource and state.scope.restricted else reader(request, self._clock))
                gone_url = None
                if section is not None:
                    if reader is PromOnlineSource and any(t.kind == "category" for t in targets):
                        # Розділ не витрачає залишок бюджету на точні позиції з іншого пакета.
                        reserved = frozenset(
                            listing for other in state.targets
                            if other.page_key == selection.page_key and other.target not in targets
                            and (listing := PromOnlineSource.listing_id(other.target)) is not None
                        )
                        results = await source.observe_page(targets, reserved=reserved)
                    else:
                        results = await source.observe_page(targets)
                    metrics = _storefront_metrics(results, request, section)
                else:
                    try:
                        results = (await source.observe_page(targets) if job.related
                                   else (await source.observe(selection.target),))
                        reason = next(iter(request.failures.values()), None)
                        if reason == "http_410" and reader is not RozetkaSource:
                            gone_url = next(iter(request.failures))
                    except HostPaused as exc:
                        results = tuple(OnlineSelection(t, "unavailable") for t in targets)
                        reason = _pause_reason(exc)
                    except OnlineBudgetDenied as exc:
                        results = tuple(OnlineSelection(t, "unavailable") for t in targets)
                        reason = str(exc)
                    metrics = [(reason, len(request.attempts)), *((reason, 0) for _ in job.related)]
                return await self._finish(job, results, metrics, gone_url, permits_commit)
            except _Superseded:
                return {"status": "superseded", "reason": "policy_or_selection_changed"}

    async def _check(self, job: OnlineJob) -> _Snapshot:
        if not self._enabled():
            raise _Superseded
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            state = await _snapshot(conn)
        if not state.matches(job):
            raise _Superseded
        return state

    @staticmethod
    async def _done(conn: Connection, job: OnlineJob) -> bool:
        return await conn.fetchval("""
            SELECT EXISTS(SELECT 1 FROM online_runs WHERE window_day = $1 AND selection_revision = $2
              AND policy_revision = $3 AND classification_version = $4 AND registry_revision = $5
              AND target_id = ANY($6::text[]))
        """, *job.window, [job.selection.id, *(target.id for target in job.related)])

    async def _finish(self, job: OnlineJob, results: tuple[OnlineSelection, ...],
                      metrics: list[tuple[str | None, int]], gone_url: str | None,
                      permits_commit: Callable[[Connection], Awaitable[bool]] | None) -> dict:
        async with self._db.acquire() as conn, conn.transaction():
            state = await _snapshot(conn, lock=True)
            if not self._enabled() or not state.matches(job):
                raise _Superseded
            if await self._done(conn, job):
                return {"status": "already_finished"}
            if self._storage_gate is not None and (blocked := await self._storage_gate(conn)) is not None:
                return {"status": "unavailable", "reason": blocked}
            now = self._clock.now()
            rows = tuple(state.scope.select(result.observations, lambda item: (
                state.scope.provider_category(item.source, item.category),
            )) for result in results)
            ids = [job.selection.id, *(other.id for other in job.related)]
            rejected = await self._save_page(conn, ids, rows)
            for result, (reason, _) in zip(results, metrics, strict=True):
                if result.status != "closed" or result.target.kind == "category":
                    continue
                url = result.detail_url or (gone_url if result.closed_key is None else None)
                if (job.selection.source == RozetkaSource.source
                        and (url != result.target.key or reason != "http_410")):
                    continue
                previous = await conn.fetch("""
                    SELECT product_key, native_category FROM online_observations
                    WHERE source = $1 AND observed_at <= $2
                        AND ($4::text IS NULL OR facts->>'url' = $4)
                        AND (product_key = $3 OR ($3 IS NULL AND $4 IS NOT NULL))
                    LIMIT 2
                """, job.selection.source, now, result.closed_key, url)
                # 410 стосується раніше підтвердженої точної картки, не продавців із пошуку.
                if len(previous) == 1:
                    row, = previous
                    category = state.scope.provider_category(job.selection.source, row["native_category"])
                    if state.scope.decide((category,)) == "accepted":
                        await conn.execute("UPDATE online_observations SET closed_at = $2 WHERE product_key = $1",
                                           row["product_key"], now)
            reports = [_run_report(result, selected, rejected, reason, requests)
                       for result, selected, (reason, requests) in zip(results, rows, metrics, strict=True)]
            await conn.executemany("""
                INSERT INTO online_runs (window_day, selection_revision, policy_revision, classification_version,
                    registry_revision, target_id, source, finished_at, status, reason, requests, inspected, accepted,
                    excluded, unselected, unclassified, unresolved)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17)
            """, ((*job.window, target_id, job.selection.source, now, *report.values())
                  for target_id, report in zip(ids, reports, strict=True)))
            if permits_commit is not None and not await permits_commit(conn):
                raise _Superseded
            return reports[0]

    async def _save_page(self, conn: Connection, ids: list[str],
                         rows: tuple[SelectedRows[OnlineObservation], ...]) -> dict[str, str]:
        # Одна позиція може належати і розділу, і точній цілі. Дані та денну ціну пишемо один раз.
        offers = {}
        links = defaultdict(list)
        for target_id, selected in zip(ids, rows, strict=True):
            for item in selected.items:
                key = item.product_key
                offers[key] = item
                links[key].append(target_id)
        if self._db.history_storage == 'timescaledb' and offers:
            days = {item.observed_at.astimezone(KYIV).date() for item in offers.values()}
            await self._db.prepare_price_write(conn, days)
        points = []
        rejected = {}
        for key, item in offers.items():
            point, reason = await _save_offer(conn, links[key], item)
            if reason is not None:
                rejected[key] = reason
            elif point is not None:
                points.append(point)
        if points:
            saved = await storage.write_page(conn, points, retention_day=self._clock.today())
            if saved.conflicts or saved.expired:
                rejected.update((key, "daily_facts_conflict") for key, _, _ in saved.conflicts)
                rejected.update((key, "expired_observation") for key, _, _ in saved.expired)
                await conn.execute("""
                    UPDATE online_observations SET quarantined = true WHERE product_key = ANY($1::text[])
                """, [key for key, _, _ in (*saved.conflicts, *saved.expired)])
        return rejected

    async def image_source(self, product_key: str) -> str | None:
        rows = await self.fresh_offers(gtins=(), product_keys=(product_key,))
        return rows[0]["image"] if rows else None

    async def fresh_offers(self, *, gtins: Collection[str], product_keys: Collection[str] = ()) -> list[dict]:
        """Свіжі пропозиції за точним доказом товару; ніколи не шукаємо за назвою або по всьому каталогу."""
        if len(gtins) + len(product_keys) > _MAX_BASKET_KEYS:
            raise InvalidSettings("online_basket_key_limit")
        if not self._enabled() or not (gtins or product_keys):
            return []
        items = []
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            state = await _snapshot(conn)
            selected = state.selected_zones()
            if not selected or state.scope.empty:
                return items
            now = self._clock.now()
            async for row in conn.cursor("""
                SELECT o.*, links.targets, NULL AS archive_day, NULL AS archive_price, NULL AS archive_quantity_terms
                FROM online_observations o
                JOIN LATERAL (
                    SELECT array_agg(t.target_id) AS targets FROM online_target_observations t
                    WHERE t.product_key = o.product_key AND t.target_id = ANY($3::text[])
                ) links ON links.targets IS NOT NULL
                WHERE (o.product_key = ANY($1::text[])
                    OR (o.facts->>'gtin' IS NOT NULL AND o.facts->>'gtin' = ANY($2::text[])))
                  AND o.closed_at IS NULL AND NOT o.quarantined AND o.observed_at <= $4 AND o.expires_at > $4
                  AND o.facts->>'availability' = 'in_stock'
                ORDER BY o.product_key
            """, list(product_keys), list(gtins), list(selected), now):
                if (item := _public_offer(row, state, selected, now)) is not None:
                    if len(items) == _MAX_BASKET_OFFERS:
                        raise InvalidSettings("online_basket_offer_limit")
                    items.append(item)
        return items

    @asynccontextmanager
    async def history(self, product_key: str, days: int | None, *, quantity: Decimal = Decimal(1),
                      unit: Unit = "piece", min_real_discount: int | float = DEFAULT_MIN_REAL_DISCOUNT
                      ) -> AsyncIterator[OnlineHistory | None]:
        """Поточна оцінка й потокові ціни партії без доставки, за одним ключем продавця/оголошення/варіанта."""
        source, _, product_id = product_key.partition(":")
        if (source not in READERS or not product_id.startswith("v1.") or len(product_key) > 2400
                or _INVALID_PG_TEXT.search(product_key) or (days is not None and days < 1)
                or unit not in ("piece", "kg") or not quantity.is_finite() or not 0 < quantity <= 10**9
                or (unit == "piece" and quantity != quantity.to_integral_value())):
            raise InvalidSettings("invalid_online_history_query")
        now = self._clock.now()
        today = now.astimezone(KYIV).date()
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            snapshot = await _snapshot(conn)
            saved = await conn.fetchrow("""
                SELECT o.facts, o.observed_at, o.closed_at, o.expires_at, o.quarantined, o.native_category,
                       p.title, p.url, p.image, EXISTS (
                           SELECT FROM online_target_observations t
                           WHERE t.product_key = wanted.key AND t.target_id = ANY($2::text[])
                       ) AS selected
                FROM (VALUES ($1::text)) wanted(key)
                LEFT JOIN online_observations o ON o.product_key = wanted.key
                LEFT JOIN products p ON p.product_key = wanted.key
                WHERE o.product_key IS NOT NULL OR p.product_key IS NOT NULL
            """, product_key, list(snapshot.selected_zones(source)))
            if saved is None or snapshot.scope.decide((snapshot.scope.provider_category(source, saved["native_category"]),)) != "accepted":
                yield None
                return
            facts = saved["facts"]
            metadata = facts if facts is not None else saved
            title, url, image = metadata["title"], metadata["url"], metadata["image"]
            state, reason = _offer_state(saved, facts["availability"], now) if facts else ("stale", "archive_only")
            current_price = verdict = None
            if state == "fresh" and not (self._enabled() and saved["selected"] and saved["observed_at"] <= now):
                state, reason = "stale", "not_currently_selected"
            if state == "fresh":
                if facts["stock_qty"] is None or quantity <= facts["stock_qty"]:
                    current_price = merchandise_price(Decimal(facts["price_kop"]).scaleb(-2), facts["quantity_terms"],
                                                      quantity, unit)
                if current_price is None:
                    reason = "quantity_not_confirmed"
                else:
                    offer = Offer(source, "*", "chain", product_id, title, current_price, url,
                                  "in_stock", saved["observed_at"])
                    baseline = [point async for point in quantity_points(
                        conn, product_key, today, SUMMARY_HISTORY_DAYS, now=now, quantity=quantity, unit=unit
                    ) if point["day"] < today]
                    verdict = evaluate(offer, baseline, today=today, min_real_discount=min_real_discount)
            points = no_points() if reason == "identity_conflict" else quantity_points(
                conn, product_key, today, days, now=now, quantity=quantity, unit=unit,
            )
            yield OnlineHistory(product_key, today, title, url, image, quantity, unit, state, reason,
                                current_price, verdict, points)

    async def read(self, *, source: str | None = None, after: str = "", limit: int = 50) -> dict:
        if ((source is not None and not known_source(source)) or not 1 <= limit <= 100
                or len(after) > 2700 or _INVALID_PG_TEXT.search(after)):
            raise InvalidSettings("invalid_online_query")
        items = []
        capabilities = [dict(entry, last_attempt=None) for entry in source_status()]
        enabled = self._enabled()
        async with self._db.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            state = await _snapshot(conn)
            now = self._clock.now()
            if enabled and state.targets and not state.scope.empty:
                latest = await conn.fetch("""
                    SELECT DISTINCT ON (source) source, status, reason, finished_at FROM online_runs
                    WHERE window_day BETWEEN $1 AND $2
                        AND selection_revision = $3 AND policy_revision = $4 AND classification_version = $5
                        AND registry_revision = $6
                    ORDER BY source, finished_at DESC, target_id
                """, self._clock.today() - timedelta(days=29), self._clock.today(), state.revision,
                    state.policy_revision, CLASSIFICATION_VERSION, state.registry_revision)
                attempts = {row["source"]: {"status": row["status"], "reason": row["reason"],
                                            "finished_at": row["finished_at"].isoformat()} for row in latest}
                for capability in capabilities:
                    capability["last_attempt"] = attempts.get(capability["source"])
                selected = state.selected_zones(source)
                query = """
                    SELECT o.*, links.targets, archive.day AS archive_day, archive.price AS archive_price,
                        archive.quantity_terms AS archive_quantity_terms
                    FROM online_observations o
                    JOIN LATERAL (
                        SELECT array_agg(t.target_id) AS targets FROM online_target_observations t
                        WHERE t.product_key = o.product_key AND t.target_id = ANY($3::text[])
                    ) links ON links.targets IS NOT NULL
                    LEFT JOIN LATERAL (
                        SELECT p.day, p.price, p.quantity_terms FROM prices p
                        WHERE NOT o.quarantined AND p.product_key = o.product_key AND p.scope_id = '*'
                            AND p.catalog_seen AND NOT p.from_mcp AND p.day <= $4 AND p.seen_at <= $5
                        ORDER BY p.day DESC LIMIT 1
                    ) archive ON true
                    WHERE o.product_key > $1 AND ($2::text IS NULL OR o.source = $2)
                    ORDER BY o.product_key
                """
                args = (after, source, list(selected), self._clock.today(), now)
                # Без активних правил БД повертає тільки необхідну сторінку; інакше читаємо курсором.
                async for row in conn.cursor(query + (" LIMIT $6" if not state.scope.restricted else ""),
                                             *args, *((limit + 1,) if not state.scope.restricted else ())):
                    if (item := _public_offer(row, state, selected, now)) is not None:
                        items.append(item)
                        if len(items) > limit:
                            break
        if items:
            titles = {node.key: node.title for node in state.tree}
            for item in items:
                item["category_title"] = titles.get(item["category"])
        return {"version": 1, "mode": "selection", "enabled": enabled, "checked_at": now.isoformat(),
                "sources": capabilities, "offers": items[:limit],
                "next": items[limit - 1]["product_key"] if len(items) > limit else None}


def as_basket_offer(offer: dict, *, item_id: str, order: OrderKey, confirmed_match: bool,
                    shipment_id: str | None = None) -> BasketOffer | None:
    """Адаптер D14 для публічного запису онлайн. Тариф і склад відправлення не є фактами ціни."""
    if offer["state"] != "fresh" or (order.source, order.seller_id) != (offer["source"], offer["seller_id"]):
        return None
    tiers = decode_tiers(offer["quantity_terms"])
    stock = offer["stock_qty"]
    return BasketOffer(item_id=item_id, order=order, offer_id=offer["product_key"],
                       price=tiers or BasketPrice(price=Decimal(offer["price_kop"]).scaleb(-2)),
                       stock=None if stock is None else Decimal(stock), shipment_id=shipment_id,
                       checked_at=datetime.fromisoformat(offer["observed_at"]),
                       valid_until=datetime.fromisoformat(offer["expires_at"]),
                       new=offer["condition"] == "new", complete=offer["complete"] is True,
                       confirmed_match=confirmed_match, revision=offer["observed_at"])


def _offer_state(row, availability: str, now: datetime) -> tuple[str, str | None]:
    if row["quarantined"]:
        return "unavailable", "identity_conflict"
    if row["closed_at"] is not None:
        return "closed", "listing_gone"
    if now >= row["expires_at"]:
        return "stale", "confirmation_expired"
    if availability == "unknown":
        return "unavailable", "availability_not_confirmed"
    if availability == "out_of_stock":
        return "unavailable", "out_of_stock"
    return "fresh", None


def _public_offer(row, state: _Snapshot, selected: dict[str, str], now: datetime) -> dict | None:
    category = state.scope.provider_category(row["source"], row["native_category"])
    if state.scope.decide((category,)) != "accepted":
        return None
    return dict(_read_offer(row, now), zones=sorted({selected[key] for key in row["targets"]}), category=category)


def _read_offer(row, now: datetime) -> dict:
    result = dict(row["facts"])
    state, reason = _offer_state(row, result["availability"], now)
    if state != "fresh":
        result.update(price_kop=None, stock_qty=None, quantity_terms=[])
        if reason != "out_of_stock":
            result["availability"] = "unknown"
    archive_day = row["archive_day"]
    return dict(result, state=state, reason=reason, available=state == "fresh", scope_id="*",
                archive_day=archive_day.isoformat() if archive_day is not None else None,
                archive_price_kop=int(row["archive_price"].scaleb(2)) if archive_day is not None else None,
                archive_quantity_terms=row["archive_quantity_terms"] or [],
                observed_at=row["observed_at"].isoformat(), expires_at=row["expires_at"].isoformat())


def _run_report(result: OnlineSelection, rows: SelectedRows[OnlineObservation], rejected: dict[str, str],
                reason: str | None, requests: int) -> dict:
    reason = reason or (None if result.skipped else _REASONS.get(result.status))
    failed = 0
    if rejected:
        for item in rows.items:
            if issue := rejected.get(item.product_key):
                failed += 1
                reason = reason or issue
    status = result.status
    excluded = rows.excluded + result.skipped.count("excluded")
    unselected = rows.unselected + result.skipped.count("unselected")
    unclassified = rows.unclassified + result.skipped.count("unclassified")
    if unclassified or excluded or unselected or failed:
        status = "partial"
        reason = reason or ("unclassified_category" if unclassified else "collection_scope")
    return {"status": status, "reason": reason, "requests": requests, "inspected": result.inspected,
            "accepted": len(rows.items) - failed, "excluded": excluded, "unselected": unselected,
            "unclassified": unclassified, "unresolved": result.unresolved + failed}


async def _save_offer(conn: Connection, target_ids: list[str],
                      item: OnlineObservation) -> tuple[DailyPoint | None, str | None]:
    key = item.product_key
    facts = _offer_payload(item)
    if (any(_INVALID_PG_TEXT.search(field) for field in (item.category, *facts.values()) if isinstance(field, str))
            or len(key.encode()) > 2400 or len(item.url.encode()) > 2048
            or (item.gtin is not None and len(item.gtin) > 14) or not 0 < item.price_kop <= 9_999_999_999):
        return None, "facts_outside_storage_bounds"
    identity = {name: facts[name] for name in ("title", "gtin", "condition", "complete", "package_count")}
    previous = await conn.fetchrow("SELECT identity, observed_at, closed_at, quarantined, facts FROM online_observations "
                                   "WHERE product_key = $1 FOR UPDATE", key)
    if previous is not None:
        if previous["quarantined"]:
            return None, "identity_conflict"
        old = previous["identity"]
        same_time = item.observed_at == previous["observed_at"]
        if (any(old[name] != identity[name] for name in ("title", "condition", "complete"))
                or old["package_count"] is not None and identity["package_count"] is not None
                and old["package_count"] != identity["package_count"]
                or old["gtin"] and identity["gtin"] and old["gtin"] != identity["gtin"]
                or same_time and any(previous["facts"][name] != facts[name] for name in
                                     ("price_kop", "availability", "quantity_terms"))):
            await conn.execute("UPDATE online_observations SET quarantined = true WHERE product_key = $1", key)
            return None, "identity_conflict"
        identity["gtin"] = identity["gtin"] or old["gtin"]
        # Той самий продавець, оголошення, варіант і назва: брак поля у списку не спростовує картки.
        if identity["package_count"] is None:
            identity["package_count"] = facts["package_count"] = old["package_count"]
    expires = item.observed_at + FRESH_FOR
    if item.valid_until is not None:
        expires = min(expires, item.valid_until)
    await conn.execute("""
        INSERT INTO online_observations (product_key, source, native_category, identity, facts, observed_at, expires_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7)
        ON CONFLICT (product_key) DO UPDATE SET native_category = EXCLUDED.native_category,
            identity = EXCLUDED.identity, facts = EXCLUDED.facts, observed_at = EXCLUDED.observed_at,
            expires_at = EXCLUDED.expires_at, closed_at = NULL
        WHERE (online_observations.observed_at < EXCLUDED.observed_at
            OR (online_observations.observed_at = EXCLUDED.observed_at
                AND online_observations.identity->>'package_count' IS NULL
                AND EXCLUDED.identity->>'package_count' IS NOT NULL))
            AND (online_observations.closed_at IS NULL OR online_observations.closed_at < EXCLUDED.observed_at)
    """, key, item.source, item.category, identity, facts, item.observed_at, expires)
    await conn.execute("""
        INSERT INTO online_target_observations SELECT target_id, $2 FROM unnest($1::text[]) AS target_id
        ON CONFLICT DO NOTHING
    """, target_ids, key)
    if (item.availability != "in_stock" or expires <= item.observed_at
            or previous is not None and previous["closed_at"] is not None and item.observed_at <= previous["closed_at"]):
        return None, None
    # prices має FK до products. Не створюємо offers і не підмінюємо картку фізичного каталогу.
    await conn.execute("""
        INSERT INTO products (chain, product_id, title, title_norm, norm_version, url, last_seen)
        VALUES ($1,$2,$3,$4,1,$5,$6) ON CONFLICT (product_key) DO NOTHING
    """, item.source, item.product_id, item.title, " ".join(item.title.casefold().split()), item.url, item.observed_at)
    point = DailyPoint(key, item.scope_id, DailyFacts(
        price=Decimal(item.price_kop).scaleb(-2), old_price=None, seen_at=item.observed_at,
        from_mcp=False, winner_source="catalog", quantity_terms=item.quantity_terms,
    ), watch_seen=False, catalog_seen=True)
    return point, None
