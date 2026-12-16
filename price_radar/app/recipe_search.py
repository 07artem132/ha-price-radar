"""Пошук через штатну форму або публічний API без відкриття знайдених сторінок."""

import asyncio
import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import urlencode

from .clock import Clock
from .db import Database
from .http import HostPaused, RecipeConnectionError
from .recipe_library import RecipeLibrary
from .recipe_network import PAGE_BYTES, ROBOTS_TTL, RecipeNetwork, RecipeResourceError, recipe_body_reader
from .recipe_sitemap_jobs import SitemapJobs
from .recipe_urls import RecipeURL, RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, validate_recipe_url

_QUERY_POLICY = re.compile(r"[^\x00-\x1f\x7f-\x9f\ud800-\udfff]{1,150}")
_HTML_READER = recipe_body_reader(frozenset({"text/html", "application/xhtml+xml"}), PAGE_BYTES)
_SITEMAP_POLICY = RecipeURLPolicy(re.compile(r"/(?:[\w.-]+/)*[\w.-]+\.xml(?:\.gz)?"))
_JSON_READER = recipe_body_reader(frozenset({"application/json"}), PAGE_BYTES)
_TITLE_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")
_LIMIT = 10


@dataclass(frozen=True, slots=True)
class RecipeGetForm:
    path: str
    query_field: str
    recipe_class: str | None = None


@dataclass(frozen=True, slots=True)
class RecipePostForm:
    path: str
    query_field: str
    fixed_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class RecipeJsonApi:
    """Один GET; кореневий список або список в одному названому полі JSON."""

    path: str
    query_field: str
    results_field: str | None = None
    title_field: str = "title"
    url_field: str = "url"


@dataclass(frozen=True, slots=True)
class RecipeSiteProfile:
    name: str
    source: RecipeURLSource
    recipe_policy: RecipeURLPolicy
    search_form: RecipeGetForm | RecipePostForm | RecipeJsonApi | None = None
    enabled: bool = True
    revision: int = 0
    sitemap_policy: RecipeURLPolicy = _SITEMAP_POLICY
    photo_hosts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecipeSearchSettings:
    enabled: bool = True
    profiles: tuple[RecipeSiteProfile, ...] = ()
    robots_ttl: timedelta = ROBOTS_TTL
    sitemap_refresh_days: int = 7


KLOPOTENKO = RecipeSiteProfile(
    "Klopotenko", RecipeURLSource("klopotenko.com"),
    RecipeURLPolicy(re.compile(r"/[a-z0-9]+(?:-[a-z0-9]+)*/?")), RecipeGetForm("/", "s", "type-ranna_recipe"),
)
SHUBA = RecipeSiteProfile(
    "SHUBA", RecipeURLSource("shuba.life"),
    RecipeURLPolicy(re.compile(r"/recipes/[0-9]+-[a-z0-9-]+/?")), RecipeGetForm("/search", "term"),
)
PICANTE = RecipeSiteProfile(
    "Picante Cooking", RecipeURLSource("picantecooking.com"),
    RecipeURLPolicy(re.compile(r"/uk/recipe/[a-z0-9-]+/?")), RecipeGetForm("/uk/poshuk", "q"),
)
SMACHNO = RecipeSiteProfile(
    "Smachno.in.ua", RecipeURLSource("www.smachno.in.ua", ("smachno.in.ua",)),
    RecipeURLPolicy(re.compile(r"/prygotuvannya\.php"), {"id": re.compile(r"[0-9]+")}, frozenset({"id"})),
    RecipePostForm("/view_search.php", "search", (("submit", "Знайти"),)),
)
BUILTIN_RECIPE_PROFILES = (KLOPOTENKO, SHUBA, PICANTE, SMACHNO)


class RecipeSearchInputError(ValueError):
    pass


class RecipeSearchDisabled(Exception):
    pass


class _Matches:
    def __init__(self, profile: RecipeSiteProfile, base: RecipeURL) -> None:
        self._profile, self._base = profile, base
        self._seen: set[tuple[str, str]] = set()
        self.rows: list[dict[str, str]] = []

    def add(self, title: object, href: object) -> None:
        if not isinstance(title, str) or not isinstance(href, str) or not href:
            return
        title = " ".join(title.split())
        if not 0 < len(title) <= 200 or _TITLE_CONTROL.search(title):
            return
        try:
            url = validate_recipe_url(href, self._profile.source, self._profile.recipe_policy, base=self._base).url
        except RecipeURLRejected:
            return
        key = (url.raw_path.rstrip("/"), url.raw_query_string)
        if key not in self._seen:
            self._seen.add(key)
            self.rows.append({"title": title, "url": str(url)})


class _HTMLResults(HTMLParser):
    def __init__(self, matches: _Matches, recipe_class: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self._matches = matches
        self._recipe_class = recipe_class
        self._container: str | None = None
        self._depth = 0
        self._link: str | None = None
        self._text: list[str] = []
        self._raw = False

    def handle_starttag(self, tag, attrs):
        if len(self._matches.rows) == _LIMIT:
            return
        if tag in ("script", "style"):
            self._raw = True
        if tag == self._container:
            self._depth += 1
        elif self._recipe_class and self._container is None and tag in ("article", "div", "li", "a"):
            classes = next((value for key, value in attrs if key == "class"), None)
            if self._recipe_class in (classes or "").split():
                self._container = tag
                self._depth = 1
        if tag == "a":
            self._text.clear()
            self._link = None
            if self._recipe_class is None or self._container is not None:
                link = dict(attrs)
                if {"next", "prev"}.isdisjoint((link.get("rel") or "").lower().split()):
                    self._link = link.get("href")

    def handle_data(self, data):
        if self._link is not None and not self._raw:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._raw = False
        if tag == self._container:
            self._depth -= 1
            if self._depth == 0:
                self._container = None
        if tag == "a" and self._link is not None:
            self._matches.add("".join(self._text), self._link)
            self._link = None


def _json_results(body: bytes, api: RecipeJsonApi, matches: _Matches) -> None:
    try:
        rows = json.loads(body)
    except (ValueError, RecursionError):
        raise RecipeResourceError("Не вдалося прочитати відповідь API пошуку") from None
    if api.results_field is not None:
        rows = rows.get(api.results_field) if isinstance(rows, dict) else None
    if not isinstance(rows, list):
        raise RecipeResourceError("API повернув невідомий формат результатів")
    for row in rows:
        if isinstance(row, dict):
            matches.add(row.get(api.title_field), row.get(api.url_field))
            if len(matches.rows) == _LIMIT:
                break


class RecipeSearch:
    def __init__(self, network: RecipeNetwork, settings: Callable[[], RecipeSearchSettings], clock: Clock,
                 sitemaps: SitemapJobs, database: Database) -> None:
        self._network, self._settings, self._clock, self._sitemaps = network, settings, clock, sitemaps
        self.library = RecipeLibrary(network, settings, clock, database)
        self._running: dict[asyncio.Task, tuple[RecipeSiteProfile, set[str]]] = {}
        self._recipe_operations: set[asyncio.Task] = set()
        self._disabled_generation = 0

    def catalog(self) -> dict:
        settings = self._settings()
        return {"enabled": settings.enabled, "sources": [
            {"source": profile.source.host, "name": profile.name, "enabled": profile.enabled, "revision": profile.revision}
            for profile in settings.profiles
        ] if settings.enabled else []}

    def require_enabled(self, generation: int | None = None) -> int:
        if not self._settings().enabled or (generation is not None and generation != self._disabled_generation):
            raise RecipeSearchDisabled
        return self._disabled_generation

    async def while_enabled[T](self, operation: Callable[[], Awaitable[T]], generation: int) -> T:
        self.require_enabled(generation)
        task = asyncio.current_task()
        self._recipe_operations.add(task)
        try:
            result = await operation()
            self.require_enabled(generation)
            return result
        except asyncio.CancelledError:
            self.require_enabled(generation)
            raise
        finally:
            self._recipe_operations.remove(task)

    def settings_changed(self) -> None:
        """Викликати синхронно після застосування нової політики."""
        self._sitemaps.reconcile()
        self.library.settings_changed()
        settings = self._settings()
        if not settings.enabled:
            self._disabled_generation += 1
            for task in self._recipe_operations:
                if not task.cancelling():
                    task.cancel()
        enabled = {profile.source.host: profile for profile in settings.profiles if profile.enabled}
        for task, (profile, invalidated) in self._running.items():
            host = profile.source.host
            if host not in invalidated and (not settings.enabled or enabled.get(host) != profile):
                invalidated.add(host)
                task.cancel()

    async def _watch_settings(self) -> None:
        while True:
            await self._clock.sleep(0.25)
            self.settings_changed()

    async def search(self, query: object, sources: object) -> list[dict]:
        self._sitemaps.reconcile()
        settings = self._settings()
        if not settings.enabled:
            raise RecipeSearchDisabled
        if not isinstance(query, str) or not _QUERY_POLICY.fullmatch(query := query.strip()):
            raise RecipeSearchInputError("Уведіть пошукову фразу (до 150 символів)")
        if (not isinstance(sources, list) or not 1 <= len(sources) <= 16
                or any(not isinstance(host, str) for host in sources) or len(set(sources)) != len(sources)):
            raise RecipeSearchInputError("Виберіть сайти для пошуку")
        profiles = {profile.source.host: profile for profile in settings.profiles if profile.enabled}
        if not profiles.keys() >= set(sources):
            raise RecipeSearchInputError("Виберіть лише ввімкнені сайти")
        generation = self._disabled_generation
        invalidated: set[str] = set()
        tasks = [asyncio.create_task(self._search_site(profiles[host], query, settings)) for host in sources]
        self._running.update((task, (profiles[host], invalidated)) for host, task in zip(sources, tasks, strict=True))
        watcher = asyncio.create_task(self._watch_settings())
        try:
            # Окреме вимкнення джерела не скасовує пошук на решті сайтів.
            await asyncio.wait(tasks)
            self.settings_changed()
            if generation != self._disabled_generation:
                raise RecipeSearchDisabled
            return [
                {"source": host, "name": profiles[host].name, "status": "error", "results": [],
                 "message": "Налаштування джерела змінилися"}
                if host in invalidated else task.result()
                for host, task in zip(sources, tasks, strict=True)
            ]
        finally:
            watcher.cancel()
            for task in tasks:
                del self._running[task]
                if not task.done():
                    task.cancel()
            await asyncio.gather(watcher, *tasks, return_exceptions=True)

    async def cancel_sitemap(self, host: str, job_id: str) -> bool:
        generation = self.require_enabled()
        cancelled = await self._sitemaps.cancel(host, job_id)
        self.require_enabled(generation)
        return cancelled

    async def _search_site(self, profile: RecipeSiteProfile, query: str, settings: RecipeSearchSettings) -> dict:
        site = {"source": profile.source.host, "name": profile.name}
        form = profile.search_form
        if form is None:
            return {**site, **await self._sitemaps.search(profile, settings, query)}
        path = re.compile(re.escape(form.path))
        url = f"https://{profile.source.host}{form.path}"
        fields = {form.query_field: query}
        method, data = "GET", None
        if isinstance(form, RecipePostForm):
            method, data = "POST", {**dict(form.fixed_fields), **fields}
            policy = RecipeURLPolicy(path)
        else:
            policy = RecipeURLPolicy(path, {form.query_field: _QUERY_POLICY}, frozenset(fields))
            url += "?" + urlencode(fields)
        try:
            target = validate_recipe_url(url, profile.source, policy)
            is_json = isinstance(form, RecipeJsonApi)
            response = await self._network.request(
                method, target, profile.source, ttl=settings.robots_ttl, revision=profile.revision,
                data=data, read_body=_JSON_READER if is_json else _HTML_READER,
            )
            matches = _Matches(profile, target)
            if isinstance(form, RecipeJsonApi):
                _json_results(response.body, form, matches)
            else:
                parser = _HTMLResults(matches, form.recipe_class if isinstance(form, RecipeGetForm) else None)
                try:
                    parser.feed(response.body.decode("utf-8-sig"))
                    parser.close()
                except (UnicodeError, AssertionError):
                    raise RecipeResourceError("Не вдалося прочитати сторінку пошуку") from None
        except HostPaused as exc:
            return {**site, "status": "paused", "results": [], "message": "Сайт тимчасово призупинено",
                    "until": exc.until.isoformat()}
        except (RecipeConnectionError, RecipeResourceError, RecipeURLRejected) as exc:
            return {**site, "status": "error", "results": [], "message": str(exc)}
        if not matches.rows:
            return {**site, "status": "empty", "results": [], "message": "Змініть запит"}
        return {**site, "status": "ok", "results": matches.rows}
