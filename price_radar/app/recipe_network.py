"""Спільні правила та обмежене отримання ресурсів вибраного сайту."""

import asyncio
import re
import zlib
from collections.abc import AsyncIterable, AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from io import StringIO
from math import isfinite

from .clock import Clock
from .db import Database
from .http import HttpClient, HttpResponse, RecipeChallenge, ResponseReader, ResponseStream, has_challenge_header
from .recipe_urls import RecipeURL, RecipeURLPolicy, RecipeURLSource, validate_recipe_url

ROBOTS_BYTES = 512 * 1024
PAGE_BYTES = 2 * 1024 * 1024
XML_BYTES = 8 * 1024 * 1024
CHUNK_BYTES = 64 * 1024
ROBOTS_TTL = timedelta(hours=24)
_ROBOTS_POLICY = RecipeURLPolicy(re.compile(r"/robots\.txt"))
_CHALLENGE = re.compile(
    rb"<title\s*>\s{0,32}(?:just a moment|attention required|verify (?:you are|that you are)|captcha)"
    rb"|/cdn-cgi/challenge-platform/"
    rb"|\b(?:id|class)\s{0,16}=\s{0,16}['\"][^'\"]{0,96}\b(?:challenge-form|cf-challenge|captcha-form|g-recaptcha|h-captcha)\b",
    re.IGNORECASE,
)
_DECIMAL = re.compile(r"[0-9]+(?:\.[0-9]+)?")
_RATE = re.compile(r"([0-9]+)\s*/\s*([0-9]+(?:\.[0-9]+)?)\s*s?", re.IGNORECASE)
_VISIT = re.compile(r"(?:[01][0-9]|2[0-3])[0-5][0-9]-(?:[01][0-9]|2[0-3])[0-5][0-9]")


class RecipeResourceError(ValueError):
    """Причина відмови, що не розкриває адресу, запит або відповідь."""


async def _wire_chunks(response: ResponseStream, limit: int, *, truncate: bool) -> AsyncIterator[bytes]:
    while not truncate or limit:
        chunk = await response.content.read(min(CHUNK_BYTES, limit if truncate else limit + 1))
        if not chunk:
            break
        limit -= len(chunk)
        if limit < 0:
            raise RecipeResourceError("Відповідь сайту перевищує дозволений розмір")
        yield chunk


async def decompress_recipe_chunks(
    chunks: AsyncIterable[bytes], limit: int, *, gzip: bool = True, prefix_only: bool = False,
) -> AsyncIterator[bytes]:
    """Обмежує кожну видачу zlib; перевіряє завершення й контрольну суму кожного gzip-члена."""
    window = 16 + zlib.MAX_WBITS if gzip else zlib.MAX_WBITS
    decoder = zlib.decompressobj(window)
    try:
        async for data in chunks:
            while data:
                if decoder.eof:
                    if not gzip:
                        raise RecipeResourceError("Зайві дані після стисненої відповіді сайту")
                    decoder = zlib.decompressobj(window)
                block = decoder.decompress(data, min(CHUNK_BYTES, limit if prefix_only else limit + 1))
                data = decoder.unused_data if decoder.eof else decoder.unconsumed_tail
                limit -= len(block)
                if limit < 0:
                    raise RecipeResourceError("Розпакована відповідь сайту перевищує дозволений розмір")
                if block:
                    yield block
                if prefix_only and not limit:
                    return
    except zlib.error:
        raise RecipeResourceError("Пошкоджена стиснена відповідь сайту") from None
    if not prefix_only and not decoder.eof:
        raise RecipeResourceError("Неповна стиснена відповідь сайту")


async def challenge_checked_chunks(chunks: AsyncIterable[bytes]) -> AsyncIterator[bytes]:
    overlap = b""
    async for chunk in chunks:
        if _CHALLENGE.search(chunk) or (overlap and _CHALLENGE.search(overlap + chunk[:256])):
            raise RecipeChallenge
        overlap = chunk[-256:] if len(chunk) >= 256 else (overlap + chunk)[-256:]
        yield chunk


async def recipe_chunks(
    response: ResponseStream, *, media_types: frozenset[str], limit: int, allow_missing: bool = False,
) -> AsyncIterator[bytes]:
    """Перевіряє заголовки й розпаковані порції до передачі даних читачеві."""
    if has_challenge_header(response.headers):
        raise RecipeChallenge
    if response.status in (403, 418, 429) or (allow_missing and response.status == 404):
        return  # Спільний HttpClient обробить паузу, а кеш правил — відсутність файла.
    if response.status != 200:
        raise RecipeResourceError(f"Сайт повернув HTTP {response.status}")

    wrong_type = response.content_type not in media_types
    if wrong_type and response.content_type not in ("text/html", "application/xhtml+xml"):
        raise RecipeResourceError("Сайт повернув непідтримуваний тип даних")
    # HTML може бути сторінкою WAF замість robots.txt або іншого не-HTML ресурсу.
    encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
    if encoding not in {"identity", "gzip", "deflate"}:
        raise RecipeResourceError("Сайт повернув непідтримуване стиснення")
    compressed = encoding != "identity"
    if wrong_type:
        limit = min(limit, 4096)
    wire_limit = limit + CHUNK_BYTES if compressed and not wrong_type else limit
    chunks = _wire_chunks(response, wire_limit, truncate=wrong_type)
    if compressed:
        chunks = decompress_recipe_chunks(chunks, limit, gzip=encoding == "gzip", prefix_only=wrong_type)
    async for chunk in challenge_checked_chunks(chunks):
        if not wrong_type:
            yield chunk
    if wrong_type:
        raise RecipeResourceError("Сайт повернув непідтримуваний тип даних")


def recipe_body_reader(
    media_types: frozenset[str], limit: int, *, allow_missing: bool = False,
) -> ResponseReader:
    async def read(response: ResponseStream) -> bytes:
        chunks = recipe_chunks(response, media_types=media_types, limit=limit, allow_missing=allow_missing)
        return b"".join([part async for part in chunks])

    return read


@dataclass(frozen=True, slots=True)
class RobotsRules:
    interval: float = 1
    sitemaps: tuple[str, ...] = ()
    host_hint: str | None = None
    visit_times: tuple[str, ...] = ()  # Вікна UTC HHMM-HHMM; не обмежують короткі дії.


def parse_robots(body: bytes) -> RobotsRules:
    try:
        text = body.decode("utf-8-sig")
    except UnicodeError:
        raise RecipeResourceError("Не вдалося прочитати кодування правил сайту") from None
    agents: set[str] = set()
    started_rules = False
    groups: list[tuple[set[str], float, tuple[str, ...]]] = []
    interval = 1.0
    visits: list[str] = []
    sitemaps: dict[str, None] = {}
    host_hint = None
    for line in StringIO(text, newline=None):
        key, separator, value = line.partition("#")[0].partition(":")
        key, value = key.strip().lower(), value.strip()
        if not separator:
            continue
        if key == "sitemap" and value:
            sitemaps[value] = None
        elif key == "host" and value and host_hint is None:
            host_hint = value
        elif key == "user-agent" and value:
            if started_rules:
                groups.append((agents, interval, tuple(visits)))
                agents, interval, visits, started_rules = set(), 1.0, [], False
            agents.add(value.lower())
        elif agents:
            started_rules = True
            delay = 0.0
            if key == "crawl-delay" and _DECIMAL.fullmatch(value):
                delay = float(value)
            elif key == "request-rate" and (rate := _RATE.fullmatch(value)):
                count, period = map(float, rate.groups())
                if 0 < count < float("inf"):
                    delay = period / count
            elif key == "visit-time" and _VISIT.fullmatch(value):
                visits.append(value)
            if isfinite(delay):
                interval = max(interval, delay)
    if agents:
        groups.append((agents, interval, tuple(visits)))
    agent = "priceradar" if any("priceradar" in group for group, _, _ in groups) else "*"
    return RobotsRules(
        max((delay for group, delay, _ in groups if agent in group), default=1),
        tuple(sitemaps), host_hint,
        tuple(dict.fromkeys(visit for group, _, windows in groups if agent in group for visit in windows)),
    )


_ROBOTS_READER = recipe_body_reader(frozenset({"text/plain"}), ROBOTS_BYTES, allow_missing=True)


@dataclass(frozen=True, slots=True)
class _RulesSnapshot:
    rules: RobotsRules
    read_at: datetime


@dataclass(slots=True)
class _RobotsLoad:
    revision: int
    task: asyncio.Task[_RulesSnapshot]
    waiters: int = 0


class RecipeNetwork:
    def __init__(self, http: HttpClient, clock: Clock, database: Database) -> None:
        self._http, self._clock, self._database = http, clock, database
        self._loading: dict[str, _RobotsLoad] = {}

    async def rules(
        self, source: RecipeURLSource, *, ttl: timedelta = ROBOTS_TTL, revision: int = 0,
    ) -> RobotsRules:
        return (await self._snapshot(source, ttl, revision)).rules

    async def _snapshot(self, source: RecipeURLSource, ttl: timedelta, revision: int) -> _RulesSnapshot:
        host = source.host
        while (active := self._loading.get(host)) is not None:
            if active.revision == revision:
                return await self._wait_rules(host, active)
            # Дія після зміни профілю не використовує результат старого оновлення.
            await asyncio.gather(asyncio.shield(active.task), return_exceptions=True)
        task = asyncio.create_task(self._load(source, ttl, revision))
        active = self._loading[host] = _RobotsLoad(revision, task)
        task.add_done_callback(lambda _: self._finish_load(host, active))
        return await self._wait_rules(host, active)

    async def _wait_rules(self, host: str, active: _RobotsLoad) -> _RulesSnapshot:
        active.waiters += 1
        try:
            return await asyncio.shield(active.task)
        finally:
            active.waiters -= 1
            if not active.waiters and not active.task.done():
                if self._loading.get(host) is active:
                    del self._loading[host]
                active.task.cancel()
                await asyncio.gather(active.task, return_exceptions=True)

    def _finish_load(self, host: str, active: _RobotsLoad) -> None:
        if self._loading.get(host) is active:
            del self._loading[host]
        if not active.task.cancelled():
            active.task.exception()

    async def _load(self, source: RecipeURLSource, ttl: timedelta, revision: int) -> _RulesSnapshot:
        host = source.host
        async with self._database.acquire() as conn:
            row = await conn.fetchrow("SELECT * FROM recipe_robots WHERE host = $1", host)
        if row is not None:
            await self._http.set_recipe_interval(host, row["interval_seconds"])
            if row["revision"] == revision and self._clock.now() - row["read_at"] < ttl:
                rules = RobotsRules(row["interval_seconds"], tuple(row["sitemaps"]), row["host_hint"],
                                    tuple(row["visit_times"]))
                return _RulesSnapshot(rules, row["read_at"])

        target = validate_recipe_url(f"https://{host}/robots.txt", source, _ROBOTS_POLICY)
        rules = RobotsRules()

        def publish(response: HttpResponse) -> float:
            nonlocal rules
            if response.status == 200:
                rules = parse_robots(response.body)
            return rules.interval

        await self._http.request_recipe("GET", target, read_body=_ROBOTS_READER, interval_from_response=publish)
        read_at = self._clock.now()
        async with self._database.acquire() as conn:
            await conn.execute("""
                INSERT INTO recipe_robots (host, revision, read_at, interval_seconds, sitemaps, host_hint, visit_times)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
                ON CONFLICT (host) DO UPDATE SET
                    revision = EXCLUDED.revision, read_at = EXCLUDED.read_at,
                    interval_seconds = EXCLUDED.interval_seconds, sitemaps = EXCLUDED.sitemaps,
                    host_hint = EXCLUDED.host_hint, visit_times = EXCLUDED.visit_times
            """, host, revision, read_at, rules.interval, rules.sitemaps, rules.host_hint, rules.visit_times)
        return _RulesSnapshot(rules, read_at)

    async def request(
        self, method: str, target: RecipeURL, source: RecipeURLSource, *, read_body: ResponseReader,
        ttl: timedelta = ROBOTS_TTL, revision: int = 0, data=None,
        before_start: Callable[[RobotsRules], None] | None = None,
    ) -> HttpResponse:
        if target.url.host != source.host:
            raise RecipeResourceError("Адреса не належить до профілю сайту")
        snapshot = await self._snapshot(source, ttl, revision)

        def check() -> None:
            if self._clock.now() - snapshot.read_at >= ttl:
                raise RecipeResourceError("Правила сайту спливли до початку запиту")
            assert before_start is not None
            before_start(snapshot.rules)

        return await self._http.request_recipe(
            method, target, data=data, read_body=read_body, before_start=check if before_start is not None else None,
        )

    async def forget_rules(self, host: str) -> None:
        if (active := self._loading.get(host)) is not None:
            active.task.cancel()
            await asyncio.gather(active.task, return_exceptions=True)
        async with self._database.acquire() as conn:
            await conn.execute("DELETE FROM recipe_robots WHERE host = $1", host)

    async def close(self) -> None:
        tasks = [active.task for active in self._loading.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self._loading.clear()
