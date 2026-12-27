"""Довідковий розділ власного архіву D7; файл не є джерелом довіри D11."""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import date
from uuid import UUID

from asyncpg import Connection

from ..archive_format import ArchiveRowError, _INDEX_TEXT_BYTES, _decimal
from ..bootstrap_records import day, digest, instant, integer, maybe, text, web_url
from ..clock import KYIV
from .storage import (
    LOCAL_SOURCES, ReferencePoint, Tombstone, VerifiedFact, _lock_sources, iter_archive, normalize_key, write_page,
)

_KEY = ("source", "chain", "gtin", "source_scope", "price_kind", "day")
_FACT = ("price", "old_price", "promo", "promo_until", "region", "source_url",
         "fetched_at", "source_updated_at", "input_sha256", "row_id", "rules_version")
_FIELDS = (*_KEY, *_FACT)
_QUERY_KEYS = {"minfin": ("k",), "pereplata": ("city",)}

type VerifyReferences = Callable[[Connection, Sequence[VerifiedFact | Tombstone]], Awaitable[set[int]]]


def _attribution(source: str, url: object) -> str | None:
    if source in LOCAL_SOURCES:
        return web_url(url, origin=LOCAL_SOURCES[source], query_keys=_QUERY_KEYS[source])
    if url is not None:
        raise ArchiveRowError("invalid_attribution")
    return None


def _decode(row: dict) -> ReferencePoint | VerifiedFact | Tombstone:
    key = normalize_key((text(row.get("source")), text(row.get("chain")), text(row.get("gtin")),
                         text(row.get("source_scope", "unknown")), text(row.get("price_kind", "unknown")),
                         day(row.get("day"))))
    if sum(len(value.encode("utf-8")) for value in key[:-1]) > _INDEX_TEXT_BYTES:
        raise ArchiveRowError("invalid_key")
    source = key[0]
    tombstone = row.get("tombstone", False)
    revision, release = row.get("revision"), row.get("release_id")
    if type(tombstone) is not bool:
        raise ArchiveRowError("invalid_tombstone")
    if tombstone or revision is not None or release is not None:
        if source not in LOCAL_SOURCES:
            raise ArchiveRowError("invalid_revision")
        revision, release = integer(revision), text(release)
    if tombstone:
        if any(row.get(field) is not None for field in _FACT):
            raise ArchiveRowError("invalid_tombstone")
        return Tombstone(key, revision, release)
    price = _decimal(row.get("price"), scale=2)
    old_price = _decimal(row.get("old_price"), optional=True, scale=2)
    promo = row.get("promo", "unknown")
    if promo not in ("yes", "no", "unknown"):
        raise ArchiveRowError("invalid_fact")
    updated = maybe(instant, row.get("source_updated_at"))
    fetched = maybe(instant, row.get("fetched_at"))
    if updated is not None and (updated.astimezone(KYIV).date() != key[-1] or (fetched is not None and updated > fetched)):
        raise ArchiveRowError("invalid_source_update")
    point = ReferencePoint(*key, price, old_price, promo, maybe(day, row.get("promo_until")),
                           maybe(text, row.get("region")), _attribution(source, row.get("source_url")), fetched, updated,
                           maybe(digest, row.get("input_sha256")), maybe(text, row.get("row_id")),
                           maybe(text, row.get("rules_version")))
    return point if revision is None else VerifiedFact(point, revision, release)


def _wire(entry: ReferencePoint | VerifiedFact | Tombstone) -> dict:
    if isinstance(entry, Tombstone):
        return dict(zip(_KEY, entry.key, strict=True), type="reference", tombstone=True,
                    revision=entry.revision, release_id=entry.release_id)
    point = entry.point if isinstance(entry, VerifiedFact) else entry
    row = {field: getattr(point, field) for field in _FIELDS}
    row["type"] = "reference"
    if isinstance(entry, VerifiedFact):
        row.update(revision=entry.revision, release_id=entry.release_id)
    return row


class ReferenceArchive:
    """Адаптер D7; verify звіряє конкретні записи з чинним підписаним випуском."""

    def __init__(self, *, session_id: UUID, verify: VerifyReferences | None = None) -> None:
        self._session_id = session_id
        self._verify = verify

    async def export(self, connection: Connection, *, today: date) -> AsyncIterator[dict]:
        # Ручні CSV окремі від реєстру зовнішніх джерел і не мають керованих ревізій.
        files = await connection.fetch("SELECT source FROM reference_checkpoints WHERE source LIKE 'file:%'")
        sources = [*LOCAL_SOURCES, *(row["source"] for row in files)]
        async for stored in iter_archive(connection, sources=sources, session_id=self._session_id):
            if stored["day"] > today:
                continue
            row = {key: stored[key] for key in _KEY}
            if stored["tombstone"]:
                if stored["source"] not in LOCAL_SOURCES:
                    continue
                row["tombstone"] = True
            else:
                try:
                    _attribution(stored["source"], stored["source_url"])
                except ValueError:
                    continue  # Не переносимо URL з невідомими параметрами.
                row.update((field, stored[field]) for field in _FACT)
            if stored["revision"] is not None:
                row.update(revision=stored["revision"], release_id=stored["release_id"])
            yield dict(row, type="reference")

    def prepare(self, row: dict) -> dict | None:
        try:
            return _wire(_decode(row))
        except ValueError as exc:
            if str(exc) == "unknown_source":
                return None
            raise ArchiveRowError(str(exc)) from None

    async def apply_page(self, connection: Connection, rows: list[tuple[int, dict]], *, today: date
                         ) -> tuple[int, int, list[tuple[int, str]]]:
        errors = []
        candidates = []
        managed = []
        local = False
        for line, row in rows:
            entry = _decode(row)
            point = entry.point if isinstance(entry, VerifiedFact) else entry
            source, fact_day = (point.key[0], point.key[-1]) if isinstance(point, Tombstone) else (point.source, point.day)
            if fact_day > today:
                errors.append((line, "future_day"))
                continue
            local |= source in LOCAL_SOURCES
            index = None
            if isinstance(entry, (Tombstone, VerifiedFact)):
                index = len(managed)
                managed.append(entry)
            candidates.append((line, entry, index))
        # Прямий рядок у першій сторінці не має брати замок Pereplata раніше Minfin:
        # наступна сторінка може містити керовану довідку, а I.3 звіряє обидва джерела.
        if local:
            await _lock_sources(connection, LOCAL_SOURCES)
        allowed = await self._verify(connection, managed) if self._verify is not None and managed else set()
        points, lines = [], []
        for line, entry, index in candidates:
            if index is not None and index not in allowed:
                errors.append((line, "unverified_reference_revision"))
            else:
                points.append(entry)
                lines.append(line)
        if not points:
            return 0, 0, sorted(errors)
        result = await write_page(connection, points)
        errors.extend((lines[index - 1], reason) for index, reason in result.errors)
        return result.written + result.withdrawn, result.skipped, sorted(errors)
