"""Одноразові XML-оновлення за явною дією, без пошукової фрази або розкладу."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import uuid4

from .clock import Clock
from .db import Database, DatabaseUnavailable
from .http import HostPaused, RecipeConnectionError, ResponseReader
from .recipe_network import RecipeNetwork, RecipeResourceError, RobotsRules
from .recipe_sitemap_cache import SitemapCache
from .recipe_sitemaps import SITEMAP_URL_BYTES, SITEMAP_XML_REQUESTS, SitemapError, SitemapTarget, sitemap_priority
from .recipe_urls import RecipeURL, RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, validate_recipe_url

if TYPE_CHECKING:
    from .recipe_search import RecipeSearchSettings, RecipeSiteProfile


_INDEX_TTL = timedelta(days=1)


def _next_window(now: datetime, rules: RobotsRules) -> datetime | None:
    if not rules.visit_times:
        return None
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    minute = now.hour * 60 + now.minute
    upcoming = []
    for value in rules.visit_times:
        start = int(value[:2]) * 60 + int(value[2:4])
        end = int(value[5:7]) * 60 + int(value[7:])
        if start == end or start <= minute < end or (end < start and (minute >= start or minute < end)):
            return None
        upcoming.append(midnight + timedelta(minutes=start, days=int(start <= minute)))
    return min(upcoming, default=None)


def _declared(rules: RobotsRules, source: RecipeURLSource, policy: RecipeURLPolicy) -> dict[str, RecipeURL]:
    urls = {}
    for raw in rules.sitemaps:
        try:
            url = validate_recipe_url(raw, source, policy)
        except RecipeURLRejected:
            continue
        if len(key := str(url.url)) <= SITEMAP_URL_BYTES:
            urls[key] = url
    return urls


class _OutsideWindow(Exception):
    def __init__(self, until: datetime) -> None:
        self.until = until


class _Expired(SitemapError):
    def __init__(self) -> None:
        super().__init__("Оновлення карти скасовано: налаштування сайту змінилися")


@dataclass(frozen=True, slots=True)
class _Refresh:
    declarations: tuple[str, ...] | None = None
    message: str | None = None
    until: datetime | None = None
    paused: bool = False
    job_id: str | None = None


@dataclass(slots=True)
class _Job:
    profile: "RecipeSiteProfile"
    settings: "RecipeSearchSettings"
    outcome: asyncio.Future[_Refresh]
    task: asyncio.Task[_Refresh]


class SitemapJobs:
    def __init__(self, network: RecipeNetwork, clock: Clock, database: Database,
                 settings: Callable[[], "RecipeSearchSettings"]) -> None:
        self._network, self._clock, self._settings = network, clock, settings
        self._cache = SitemapCache(database, clock)
        self._jobs: dict[str, _Job] = {}
        self._running: set[asyncio.Task[_Refresh]] = set()

    def _active(self, profile: "RecipeSiteProfile", initial: "RecipeSearchSettings") -> bool:
        settings = self._settings()
        return (settings.enabled and profile in settings.profiles and settings.robots_ttl == initial.robots_ttl
                and settings.sitemap_refresh_days == initial.sitemap_refresh_days)

    def reconcile(self) -> None:
        """Викликати після зміни налаштувань: застарілі роботи не переїжджають у новий профіль."""
        for job in self._jobs.values():
            if not job.task.cancelling() and not self._active(job.profile, job.settings):
                job.task.cancel()

    async def cancel(self, host: str, job_id: str | None = None) -> bool:
        job = self._jobs.get(host)
        if job is None or job.task.done():
            return False
        if job_id is not None and (not job.outcome.done() or job.outcome.result().job_id != job_id):
            return False
        cancelled = not job.task.cancelling()
        if cancelled:
            job.task.cancel()
        await asyncio.gather(job.task, return_exceptions=True)
        return cancelled

    async def remove_source(self, host: str) -> None:
        """Після вилучення профілю прибрати його кеш правил і карт, не зачіпаючи бібліотеку."""
        await self.cancel(host)
        await self._network.forget_rules(host)
        await self._cache.remove_source(host)

    async def close(self) -> None:
        tasks = tuple(self._running)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _start(self, profile: "RecipeSiteProfile", settings: "RecipeSearchSettings") -> _Job:
        host = profile.source.host
        outcome: asyncio.Future[_Refresh] = asyncio.get_running_loop().create_future()
        task = asyncio.create_task(self._refresh(profile, settings, outcome), name=f"recipe-sitemap:{host}")
        self._running.add(task)
        job = self._jobs[host] = _Job(profile, settings, outcome, task)

        def done(task: asyncio.Task[_Refresh]) -> None:
            self._running.discard(task)
            if self._jobs.get(host) is job:
                del self._jobs[host]
            if task.cancelled():
                if not outcome.done():
                    outcome.set_result(_Refresh(message="Оновлення карти скасовано"))
            elif (error := task.exception()) is not None and not outcome.done():
                outcome.set_exception(error)
                outcome.exception()  # Ініціатор міг уже закрити панель.

        task.add_done_callback(done)
        return job

    async def search(self, profile: "RecipeSiteProfile", settings: "RecipeSearchSettings", query: str) -> dict:
        host = profile.source.host
        job = self._jobs.get(host)
        if job is None or job.task.done() or job.task.cancelling():
            job = self._start(profile, settings)
        refresh = await asyncio.shield(job.outcome)
        if refresh.until is not None and not refresh.paused and self._clock.now() >= refresh.until:
            await asyncio.wait((job.task,))
            if job.task.cancelled():
                refresh = _Refresh(refresh.declarations, "Оновлення карти скасовано")
            else:
                refresh = job.task.result()
        if not self._active(profile, settings):
            return {"status": "error", "results": [], "message": str(_Expired())}
        try:
            matches, coverage, read_at = await self._cache.search(
                profile.source, profile.recipe_policy, profile.revision, query, refresh.declarations,
            )
        except DatabaseUnavailable:
            return {"status": "error", "results": [], "message": "Кеш карт сайтів недоступний"}
        if not self._active(profile, settings):
            return {"status": "error", "results": [], "message": str(_Expired())}
        status = "ok" if matches else "empty"
        message = refresh.message
        if refresh.paused:
            status = "paused"
        elif refresh.until is not None:
            status = "deferred"
        elif message:
            status = "error"
        if message and coverage == "missing_sitemap":
            message += ". Попередніх даних карти немає. Вставте посилання на рецепт."
        if not message:
            if coverage == "missing_sitemap":
                message = "Немає доступної карти рецептів. Вставте посилання на рецепт."
            elif coverage == "no_searchable_entries":
                message = "У карті немає придатних назв. Вставте посилання на рецепт."
            else:
                message = "Карта сайту охоплює не всі рецепти"
        result = {"status": status, "results": matches, "coverage": coverage, "message": message,
                  "stale": read_at is not None and refresh.message is not None}
        if refresh.until is not None:
            result["until"] = refresh.until.isoformat()
        if refresh.job_id is not None:
            result["job_id"] = refresh.job_id
        if read_at is not None:
            result["read_at"] = read_at.isoformat()
        return result

    async def _refresh(self, profile: "RecipeSiteProfile", settings: "RecipeSearchSettings",
                       outcome: asyncio.Future[_Refresh]) -> _Refresh:
        source, policy = profile.source, profile.sitemap_policy
        attempted: set[str] = set()
        addresses: tuple[str, ...] | None = None
        waited = False
        message = None
        until = None
        paused = False

        def check_current():
            if not self._active(profile, settings):
                raise _Expired

        try:
            while len(attempted) < SITEMAP_XML_REQUESTS:
                check_current()
                rules = await self._network.rules(source, ttl=settings.robots_ttl, revision=profile.revision)
                check_current()
                declared = _declared(rules, source, policy)
                addresses = tuple(sorted(declared))
                digest = sha256("\n".join(addresses).encode()).hexdigest()
                target = await self._choose(profile, declared, digest, attempted,
                                            timedelta(days=settings.sitemap_refresh_days))
                if target is None:
                    break

                def check_window(active: RobotsRules):
                    check_current()
                    if (next_window := _next_window(self._clock.now(), active)) is not None:
                        raise _OutsideWindow(next_window)

                def before_start(active: RobotsRules):
                    check_window(active)
                    if active.sitemaps != rules.sitemaps and _declared(active, source, policy).keys() != declared.keys():
                        raise SitemapError("Перелік карт змінився до початку оновлення")
                    attempted.add(str(target.url.url))

                async def fetch(read: ResponseReader):
                    return await self._network.request("GET", target.url, source, read_body=read,
                                                       ttl=settings.robots_ttl, revision=profile.revision,
                                                       before_start=before_start)

                try:
                    check_window(rules)
                    await self._cache.replace(source, policy, profile.recipe_policy, profile.revision, target,
                                              addresses, digest, fetch, check_current)
                except _OutsideWindow as exc:
                    if waited:
                        message = "Вікно відвідування сайту змінилося"
                        break
                    waited = True
                    outcome.set_result(_Refresh(
                        addresses, "Оновлення відкладено до годин відвідування сайту", exc.until, job_id=uuid4().hex,
                    ))
                    await self._clock.sleep((exc.until - self._clock.now()).total_seconds())
        except HostPaused as exc:
            message, until, paused = "Сайт тимчасово призупинено", exc.until, True
        except (SitemapError, RecipeConnectionError, RecipeResourceError) as exc:
            message = str(exc)
        except DatabaseUnavailable:
            message = "Не вдалося оновити кеш карт сайтів"
        result = _Refresh(addresses, message, until, paused)
        if not outcome.done():
            outcome.set_result(result)
        return result

    async def _choose(
        self, profile: "RecipeSiteProfile", declared: dict[str, RecipeURL], digest: str, attempted: set[str],
        refresh: timedelta,
    ) -> SitemapTarget | None:
        metadata = await self._cache.metadata(profile.source.host, profile.revision, tuple(declared))
        now = self._clock.now()
        best = priority = None
        indexes = []
        excluded = list(attempted)

        def consider(candidate: SitemapTarget):
            nonlocal best, priority
            score = sitemap_priority(candidate)
            if priority is None or score > priority:
                best, priority = candidate, score

        for url, target in declared.items():
            row = metadata.get(url)
            if row is not None and row["kind"] == "sitemapindex":
                excluded.append(url)
                if row["declarations"] == digest and now - row["read_at"] < _INDEX_TTL:
                    indexes.append(row["id"])
                    continue
            elif row is not None and now - row["read_at"] < refresh:
                continue
            if url not in attempted:
                consider(SitemapTarget(target, None, 0))
        async for url, lastmod in self._cache.stale_sections(
            profile.source.host, profile.revision, indexes, excluded, now - refresh,
        ):
            if (direct := declared.get(url)) is not None:
                consider(SitemapTarget(direct, lastmod, 0))
            else:
                target = validate_recipe_url(url, profile.source, profile.sitemap_policy)
                consider(SitemapTarget(target, lastmod, 1))
        return best
