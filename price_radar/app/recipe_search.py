"""Пошук через штатну GET-форму, без відкриття знайдених сторінок."""

import asyncio
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from html.parser import HTMLParser
from urllib.parse import urlencode

from .http import HostPaused, RecipeConnectionError
from .recipe_network import PAGE_BYTES, ROBOTS_TTL, RecipeNetwork, RecipeResourceError, recipe_body_reader
from .recipe_sitemap_jobs import SitemapJobs
from .recipe_urls import RecipeURL, RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, validate_recipe_url

_QUERY_POLICY = re.compile(r"[^\x00-\x1f\x7f-\x9f\ud800-\udfff]{1,150}")
_HTML_READER = recipe_body_reader(frozenset({"text/html", "application/xhtml+xml"}), PAGE_BYTES)
_SITEMAP_POLICY = RecipeURLPolicy(re.compile(r"/(?:[\w.-]+/)*[\w.-]+\.xml(?:\.gz)?"))


@dataclass(frozen=True, slots=True)
class RecipeGetForm:
    path: str
    query_field: str


@dataclass(frozen=True, slots=True)
class RecipeSiteProfile:
    name: str
    source: RecipeURLSource
    recipe_policy: RecipeURLPolicy
    search_form: RecipeGetForm | None = None
    enabled: bool = True
    revision: int = 0
    sitemap_policy: RecipeURLPolicy = _SITEMAP_POLICY


@dataclass(frozen=True, slots=True)
class RecipeSearchSettings:
    enabled: bool = True
    profiles: tuple[RecipeSiteProfile, ...] = ()
    robots_ttl: timedelta = ROBOTS_TTL
    sitemap_refresh_days: int = 7


SHUBA = RecipeSiteProfile(
    "SHUBA", RecipeURLSource("shuba.life"),
    RecipeURLPolicy(re.compile(r"/recipes/[0-9]+-[a-z0-9-]+/?")), RecipeGetForm("/search", "term"),
)


class RecipeSearchInputError(ValueError):
    pass


class RecipeSearchDisabled(Exception):
    pass


class _Results(HTMLParser):
    def __init__(self, profile: RecipeSiteProfile, base: RecipeURL) -> None:
        super().__init__(convert_charrefs=True)
        self._profile, self._base = profile, base
        self._link: str | None = None
        self._text: list[str] = []
        self._seen: set[str] = set()
        self.rows: list[dict[str, str]] = []

    def handle_starttag(self, tag, attrs):
        if tag != "a" or len(self.rows) == 10:
            return
        self._text.clear()
        self._link = None
        href = next((value for key, value in attrs if key == "href"), None)
        if not href:
            return
        try:
            link = validate_recipe_url(href, self._profile.source, self._profile.recipe_policy, base=self._base)
        except RecipeURLRejected:
            return
        self._link = str(link.url)

    def handle_data(self, data):
        if self._link is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag != "a" or self._link is None:
            return
        title = " ".join("".join(self._text).split())
        if 0 < len(title) <= 200 and self._link not in self._seen:
            self._seen.add(self._link)
            self.rows.append({"title": title, "url": self._link})
        self._link = None


class RecipeSearch:
    def __init__(self, network: RecipeNetwork, settings: Callable[[], RecipeSearchSettings],
                 sitemaps: SitemapJobs) -> None:
        self._network, self._settings, self._sitemaps = network, settings, sitemaps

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
        return await asyncio.gather(*(self._search_site(profiles[host], query, settings) for host in sources))

    async def cancel_sitemap(self, host: str) -> bool:
        return await self._sitemaps.cancel(host)

    async def _search_site(self, profile: RecipeSiteProfile, query: str, settings: RecipeSearchSettings) -> dict:
        site = {"source": profile.source.host, "name": profile.name}
        form = profile.search_form
        if form is None:
            return {**site, **await self._sitemaps.search(profile, settings, query)}
        policy = RecipeURLPolicy(re.compile(re.escape(form.path)), {form.query_field: _QUERY_POLICY},
                                 frozenset({form.query_field}))
        url = f"https://{profile.source.host}{form.path}?" + urlencode({form.query_field: query})
        try:
            target = validate_recipe_url(url, profile.source, policy)
            response = await self._network.request("GET", target, profile.source, ttl=settings.robots_ttl, revision=profile.revision,
                                                   read_body=_HTML_READER)
            parser = _Results(profile, target)
            try:
                parser.feed(response.body.decode("utf-8-sig"))
                parser.close()
            except UnicodeError:
                raise RecipeResourceError("Не вдалося прочитати кодування сторінки пошуку") from None
        except HostPaused as exc:
            return {**site, "status": "paused", "results": [], "message": "Сайт тимчасово призупинено",
                    "until": exc.until.isoformat()}
        except (RecipeConnectionError, RecipeResourceError, RecipeURLRejected) as exc:
            return {**site, "status": "error", "results": [], "message": str(exc)}
        if not parser.rows:
            return {**site, "status": "empty", "results": [], "message": "Змініть запит"}
        return {**site, "status": "ok", "results": parser.rows}
