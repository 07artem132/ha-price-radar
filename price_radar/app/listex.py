"""Явний пошук публічної оцінки Listex за точним GTIN-13."""

import asyncio
import json
import re
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from fnmatch import fnmatchcase
from html.parser import HTMLParser
from urllib.parse import unquote, urlsplit

from aiohttp import ClientError

from .clock import Clock
from .http import (
    HostPaused, HttpClient, HttpResponse, RecipeChallenge, ResponseReader, ResponseStream, has_challenge_header,
)
from .package_history import checked_gtin
from .providers.base import ReviewAggregate
from .recipe_network import RecipeResourceError, parse_robots

_HOST = "listex.info"
_ORIGIN = "https://" + _HOST
_PRODUCT = re.compile(r"/uk/product/[a-z0-9-]+")
_ROBOTS_TTL = timedelta(hours=24)
_ROBOTS_BYTES = 64 * 1024
_PAGE_BYTES = 2 * 1024 * 1024
_MAX_CANDIDATES = 3


class ListexUnavailable(Exception):
    """Не вдалося безпечно отримати або прочитати дані Listex."""


def _access_rules(text: str) -> tuple[tuple[str, bool], ...]:
    groups: dict[str, list[tuple[str, bool]]] = {}
    agents: list[str] = []
    started_rules = False
    for line in text.splitlines():
        key, _, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "user-agent" and value:
            if started_rules:
                agents.clear()
                started_rules = False
            agents.append(value.lower())
            groups.setdefault(value.lower(), [])
        elif agents and key in {"allow", "disallow", "crawl-delay", "request-rate"}:
            started_rules = True
            if value.startswith("/") and key in {"allow", "disallow"}:
                for agent in agents:
                    groups[agent].append((value, key == "allow"))
    return tuple(groups.get("priceradar", groups.get("*", ())))


def _allowed(rules: tuple[tuple[str, bool], ...], target: str) -> bool:
    winner = (0, True)
    for rule, allowed in rules:
        parts = [unquote(part) for part in rule.removesuffix("$").split("*")]
        glob = "*".join(part.replace("[", "[[]").replace("?", "[?]").replace("*", "[*]") for part in parts)
        if not rule.endswith("$"):
            glob += "*"
        if fnmatchcase(target, glob):
            winner = max(winner, (sum(map(len, parts)), allowed))
    return winner[1]


def _product_path(href: str) -> str | None:
    try:
        target = urlsplit(href)
    except ValueError:
        return None
    if ((target.scheme, target.netloc) in {("", ""), ("https", _HOST)}
            and not target.query and not target.fragment and _PRODUCT.fullmatch(target.path)):
        return target.path
    return None


class _SearchPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.grid_seen = False
        self._grid_depth = 0
        self.products: dict[str, None] = {}

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            if self._grid_depth:
                self._grid_depth += 1
            elif "catalog__grid-view" in (dict(attrs).get("class") or "").split():
                self.grid_seen = True
                self._grid_depth = 1
        elif tag == "a" and self._grid_depth and len(self.products) < _MAX_CANDIDATES:
            if path := _product_path(dict(attrs).get("href") or ""):
                self.products[path] = None

    def handle_endtag(self, tag):
        if tag == "div" and self._grid_depth:
            self._grid_depth -= 1


class _ProductPage(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._json_ld = False
        self.products: list[dict] = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self._json_ld = (dict(attrs).get("type") or "").lower() == "application/ld+json"

    def handle_endtag(self, tag):
        if tag == "script":
            self._json_ld = False

    def handle_data(self, data):
        if not self._json_ld:
            return
        try:
            pending = [json.loads(data, parse_float=Decimal)]
        except (ValueError, InvalidOperation, RecursionError):
            return
        while pending:
            entry = pending.pop()
            if isinstance(entry, list):
                pending.extend(entry)
            elif isinstance(entry, dict):
                kind = entry.get("@type")
                if kind == "Product" or isinstance(kind, list) and "Product" in kind:
                    self.products.append(entry)
                if "@graph" in entry:
                    pending.append(entry["@graph"])


def _aggregate(value: object) -> ReviewAggregate | None:
    if not isinstance(value, dict):
        raise ListexUnavailable
    try:
        raw_count = str(value["ratingCount"])
        if not re.fullmatch(r"[0-9]{1,16}", raw_count):
            raise ListexUnavailable
        count = int(raw_count)
        if count > 2**53 - 1:
            raise ListexUnavailable
        if count == 0:
            return None
        mean = Decimal(str(value["ratingValue"]))
        best = Decimal(str(value.get("bestRating", 5)))
        worst = Decimal(str(value.get("worstRating", 1)))
        if not (mean.is_finite() and 1 <= mean <= 5 and best == 5 and worst in (0, 1)):
            raise ListexUnavailable
    except (KeyError, InvalidOperation):
        raise ListexUnavailable from None
    return ReviewAggregate(mean, count)


def _text(body: bytes) -> str:
    try:
        return body.decode("utf-8-sig")
    except UnicodeError:
        raise ListexUnavailable from None


def _reader(media_type: str, limit: int) -> ResponseReader:
    async def read(response: ResponseStream) -> bytes:
        if has_challenge_header(response.headers):
            raise RecipeChallenge
        challenge_prefix = response.status == 503
        if response.status != 200 and not challenge_prefix:
            return b""
        if not challenge_prefix and response.content_type != media_type:
            raise ListexUnavailable
        # D4 перевіряє ознаку браузерної перевірки в перших 4096 байтах HTTP 503.
        cap = 4096 if challenge_prefix else limit + 1
        body = bytearray()
        while len(body) < cap and (chunk := await response.content.read(min(64 * 1024, cap - len(body)))):
            body.extend(chunk)
        if not challenge_prefix and len(body) > limit:
            raise ListexUnavailable
        return bytes(body)

    return read


_READ_ROBOTS = _reader("text/plain", _ROBOTS_BYTES)
_READ_PAGE = _reader("text/html", _PAGE_BYTES)


class Listex:
    def __init__(self, client: HttpClient, clock: Clock) -> None:
        self._client = client
        self._clock = clock
        self._robots_lock = asyncio.Lock()
        self._robots: tuple[datetime, tuple[tuple[str, bool], ...]] | None = None

    async def _request(self, path: str, reader: ResponseReader) -> HttpResponse:
        try:
            response = await self._client.request(
                "GET", _ORIGIN + path, headers={"Accept-Encoding": "identity"},
                browser_fallback=False, read_body=reader,
            )
        except (ClientError, HostPaused, TimeoutError):
            raise ListexUnavailable from None
        if response.status != 200:
            # Прямі локалізовані маршрути не потребують перенаправлень.
            raise ListexUnavailable
        return response

    async def _check_access(self, path: str) -> None:
        async with self._robots_lock:
            previous = self._robots
            if previous is None or self._clock.now() - previous[0] >= _ROBOTS_TTL:
                if previous is None:
                    await self._client.set_recipe_interval(_HOST, 2)
                response = await self._request("/robots.txt", _READ_ROBOTS)
                try:
                    interval = parse_robots(response.body).interval
                except RecipeResourceError:
                    raise ListexUnavailable from None
                rules = _access_rules(_text(response.body))
                await self._client.set_recipe_interval(_HOST, max(2, interval))
                self._robots = self._clock.now(), rules
            else:
                rules = previous[1]
        if not _allowed(rules, path):
            raise ListexUnavailable

    async def lookup(self, gtin: str) -> ReviewAggregate | None:
        if not re.fullmatch(r"[0-9]{13}", gtin) or checked_gtin(gtin) is None:
            return None
        search_path = f"/uk/search/?q={gtin}&type=goods"
        await self._check_access(search_path)
        search = _SearchPage()
        search.feed(_text((await self._request(search_path, _READ_PAGE)).body))
        search.close()
        if not search.grid_seen:
            raise ListexUnavailable
        for path in search.products:
            await self._check_access(path)
            product = _ProductPage()
            product.feed(_text((await self._request(path, _READ_PAGE)).body))
            product.close()
            if not product.products:
                raise ListexUnavailable
            for entry in product.products:
                if entry.get("gtin13") == gtin:
                    rating = entry.get("aggregateRating")
                    return _aggregate(rating) if rating is not None else None
        return None
