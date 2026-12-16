"""Обмежене читання та атомарна публікація одного розділу карти."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from uuid import UUID, uuid4

from .clock import Clock
from .db import Database
from .http import HttpResponse, ResponseReader, ResponseStream
from .recipe_network import challenge_checked_chunks, decompress_recipe_chunks, recipe_chunks
from .recipe_sitemaps import (
    SITEMAP_CHUNK_BYTES, SITEMAP_DOCUMENT_BYTES, SITEMAP_PROFILE_ADDRESSES, SITEMAP_PUBLISHED_BYTES,
    SITEMAP_SEARCH_RESULTS, SITEMAP_STAGING_BYTES, SitemapCoverage, SitemapError, SitemapMatcher, SitemapParser,
    SitemapRecipe, SitemapSection, SitemapTarget,
)
from .recipe_urls import RecipeURLPolicy, RecipeURLRejected, RecipeURLSource, validate_recipe_url

_MEDIA_TYPES = frozenset({"application/xml", "text/xml", "application/gzip", "application/x-gzip",
                          "application/octet-stream"})
_GZIP = b"\x1f\x8b"


async def _xml_chunks(response: ResponseStream) -> AsyncIterator[bytes]:
    chunks = recipe_chunks(response, media_types=_MEDIA_TYPES, limit=SITEMAP_DOCUMENT_BYTES + SITEMAP_CHUNK_BYTES)
    first = await anext(chunks, b"")
    if len(first) == 1:
        second = await anext(chunks, b"")
        prefix = first + second[:1]
    else:
        second = b""
        prefix = first[:2]

    async def body():
        if first:
            yield first
        if second:
            yield second
        async for chunk in chunks:
            yield chunk

    if prefix == _GZIP:
        async for chunk in challenge_checked_chunks(decompress_recipe_chunks(body(), SITEMAP_DOCUMENT_BYTES)):
            yield chunk
    else:
        async for chunk in body():
            yield chunk


class SitemapCache:
    def __init__(self, database: Database, clock: Clock) -> None:
        self._database = database
        self._clock = clock
        self._writer = asyncio.Lock()

    async def remove_source(self, host: str) -> None:
        async with self._writer, self._database.acquire() as conn:
            await conn.execute("DELETE FROM recipe_sitemaps WHERE host = $1", host)

    async def metadata(self, host: str, revision: int, declared: tuple[str, ...]) -> dict:
        async with self._database.acquire() as conn:
            return {row["url"]: row for row in await conn.fetch("""
                SELECT id, url, kind, read_at, declarations FROM recipe_sitemaps
                WHERE host = $1 AND revision = $2 AND url = ANY($3::text[])
            """, host, revision, declared)}

    async def stale_sections(
        self, host: str, revision: int, indexes: list[UUID], excluded: list[str], not_before: datetime,
    ) -> AsyncIterator[tuple[str, str | None]]:
        if not indexes:
            return
        async with self._database.acquire() as conn, conn.transaction(readonly=True):
            async for row in conn.cursor("""
                SELECT e.url, e.lastmod FROM (
                    SELECT DISTINCT ON (url) url, lastmod FROM recipe_sitemap_entries
                    WHERE section = ANY($3::uuid[]) AND NOT (url = ANY($4::text[]))
                    ORDER BY url, CASE WHEN length(lastmod) = 10 THEN lastmod::timestamp AT TIME ZONE 'UTC'
                                       ELSE lastmod::timestamptz END DESC NULLS LAST, lastmod
                ) AS e
                LEFT JOIN recipe_sitemaps AS s ON s.host = $1 AND s.revision = $2 AND s.url = e.url
                WHERE s.kind IS DISTINCT FROM 'urlset' OR s.lastmod IS DISTINCT FROM e.lastmod OR s.read_at <= $5
            """, host, revision, indexes, excluded, not_before, prefetch=128):
                yield row["url"], row["lastmod"]

    async def search(
        self, source: RecipeURLSource, recipe_policy: RecipeURLPolicy, revision: int, query: str,
        declared: tuple[str, ...] | None,
    ) -> tuple[list[dict[str, str]], SitemapCoverage, datetime | None]:
        matcher = SitemapMatcher(query)
        matches: dict[str, dict[str, str]] = {}
        async with self._database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            sections = await conn.fetch("""
                SELECT s.id, s.read_at FROM recipe_sitemaps AS s
                WHERE s.host = $1 AND s.revision = $2 AND s.kind = 'urlset'
                  AND ($3::text[] IS NULL OR s.url = ANY($3) OR EXISTS (
                      SELECT 1 FROM recipe_sitemaps AS i
                      JOIN recipe_sitemap_entries AS e ON e.section = i.id
                      WHERE i.host = s.host AND i.revision = s.revision AND i.kind = 'sitemapindex'
                        AND i.url = ANY($3) AND e.url = s.url
                  ))
            """, source.host, revision, declared)
            if not sections:
                return [], "missing_sitemap", None
            read_at = min(row["read_at"] for row in sections)
            coverage: SitemapCoverage = "no_searchable_entries"
            async for row in conn.cursor("""
                SELECT url, title, search_key FROM recipe_sitemap_entries
                WHERE section = ANY($1::uuid[]) AND search_key <> ''
            """, [row["id"] for row in sections], prefetch=128):
                coverage = "limited"
                url = row["url"]
                if url in matches or not matcher.matches(row["search_key"]):
                    continue
                try:
                    recipe = validate_recipe_url(url, source, recipe_policy)
                except RecipeURLRejected:
                    continue
                link = str(recipe.url)
                matches[link] = {"title": row["title"] or link, "url": link}
                if len(matches) == SITEMAP_SEARCH_RESULTS:
                    break
        return list(matches.values()), coverage, read_at

    async def replace(
        self, source: RecipeURLSource, map_policy: RecipeURLPolicy, recipe_policy: RecipeURLPolicy,
        revision: int, target: SitemapTarget, declared: tuple[str, ...], declarations: str,
        fetch: Callable[[ResponseReader], Awaitable[HttpResponse]], validate_active: Callable[[], None],
    ) -> None:
        host, url = source.host, str(target.url.url)
        generation = uuid4()
        async with self._writer, self._database.acquire() as conn, conn.transaction():
            # Той самий резерв ділиться між профілями (і процесами з цією схемою БД).
            await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(current_schema() || ':recipe-sitemaps', 0))")
            prior = await conn.fetchrow("SELECT id, kind FROM recipe_sitemaps WHERE host = $1 AND url = $2", host, url)
            previous = prior["id"] if prior else None
            replacing_index = prior is not None and prior["kind"] == "sitemapindex"
            published, profile_count = await self._usage(conn, host, previous)
            stamp = self._clock.now().isoformat(timespec="microseconds")
            metadata_bytes = sum(len(value.encode()) for value in
                                 (host, url, str(revision), target.lastmod or "", stamp, declarations))
            # Тип і лічильники обліковуються за максимальними довжинами UTF-8.
            overhead = metadata_bytes + len("sitemapindex") + len(str(SITEMAP_PROFILE_ADDRESSES)) + len(str(SITEMAP_STAGING_BYTES))
            parser = SitemapParser(source, map_policy, recipe_policy, allow_index=target.depth == 0,
                                   payload_limit=SITEMAP_STAGING_BYTES - overhead)
            finished = read_at = None
            budgets_bytes = SITEMAP_PUBLISHED_BYTES - published - overhead
            budgets_count = SITEMAP_PROFILE_ADDRESSES - profile_count

            async def stage(rows: list[SitemapSection | SitemapRecipe]) -> None:
                if rows and (not replacing_index or isinstance(rows[0], SitemapRecipe)):
                    # Для індексу вільне місце може з'явитися лише після повної перевірки й очищення.
                    self._check(parser.payload_bytes, parser.address_count, budgets_bytes, budgets_count)
                if rows:
                    await conn.executemany("""
                        INSERT INTO recipe_sitemap_entries (section, url, title, search_key, lastmod)
                        VALUES ($1, $2, $3, $4, $5)
                    """, ((generation, str(row.url.url), row.title if isinstance(row, SitemapRecipe) else None,
                           row.key if isinstance(row, SitemapRecipe) else None, row.lastmod) for row in rows))

            async def read(response: ResponseStream) -> bytes:
                nonlocal finished, read_at
                if response.status in (403, 418, 429):
                    # Генератор перевіряє заголовки навіть для відповідей, які зупинять хост.
                    async for _ in _xml_chunks(response):
                        pass
                    return b""
                async for chunk in _xml_chunks(response):
                    await stage(parser.feed(chunk))
                finished, rows = parser.finish()
                await stage(rows)
                read_at = self._clock.now()
                return b""

            await fetch(read)
            validate_active()
            assert finished is not None  # Інші HTTP-статуси вже відхилили читач або транспорт.
            if finished == "sitemapindex" and replacing_index:
                await self._prune(conn, host, revision, previous, generation, declared)
                published, profile_count = await self._usage(conn, host, previous)
            payload = parser.payload_bytes + overhead
            self._check(payload, parser.address_count, SITEMAP_PUBLISHED_BYTES - published,
                        SITEMAP_PROFILE_ADDRESSES - profile_count)
            if previous is not None:
                await conn.execute("DELETE FROM recipe_sitemaps WHERE id = $1", previous)
            await conn.execute("""
                INSERT INTO recipe_sitemaps (id, host, url, revision, kind, lastmod, read_at, declarations,
                                             address_count, payload_bytes)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            """, generation, host, url, revision, finished, target.lastmod, read_at, declarations,
                 parser.address_count, payload)
            validate_active()

    @staticmethod
    async def _usage(conn, host, previous):
        return await conn.fetchrow("""
            SELECT coalesce(sum(payload_bytes), 0), coalesce(sum(address_count) FILTER (WHERE host = $1), 0)
            FROM recipe_sitemaps WHERE id IS DISTINCT FROM $2
        """, host, previous)

    @staticmethod
    def _check(payload, addresses, payload_limit, address_limit):
        if addresses > address_limit:
            raise SitemapError("Перевищено межу адрес у кеші сайту")
        if payload > payload_limit:
            raise SitemapError("Вичерпано місце для опублікованих карт сайтів")

    @staticmethod
    async def _prune(conn, host, revision, previous, generation, declared):
        await conn.execute("""
            DELETE FROM recipe_sitemaps AS removed
            WHERE removed.host = $1 AND removed.kind = 'urlset'
              AND NOT (removed.url = ANY($5::text[]))
              AND EXISTS (
                  SELECT 1 FROM recipe_sitemap_entries WHERE section = $3 AND url = removed.url
              )
              AND NOT EXISTS (
                  SELECT 1 FROM recipe_sitemap_entries AS e
                  LEFT JOIN recipe_sitemaps AS s ON s.id = e.section
                  WHERE e.url = removed.url AND (e.section = $4 OR (
                      s.host = $1 AND s.revision = $2 AND s.kind = 'sitemapindex'
                      AND s.url = ANY($5::text[]) AND s.id <> $3
                  ))
              )
        """, host, revision, previous, generation, declared)
