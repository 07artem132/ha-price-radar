"""Спільний запис довідки для збору, CSV, резервних копій і випусків."""

import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg

from ..package_history import checked_gtin

LOCAL_SOURCES = {"minfin": "index.minfin.com.ua", "pereplata": "pereplata.com.ua"}
_FILE_SOURCE = re.compile(r"file:[^\x00-\x1f\x7f:/\\]{1,128}")
_ID = re.compile(r"[a-z0-9][a-z0-9_-]*")
_KEY = "source, chain, gtin, source_scope, price_kind, day"
_FACT = "price, old_price, promo, promo_until, region, source_url"
_INPUT = "fetched_at, source_updated_at, input_sha256, row_id, rules_version"
_FIELDS = f"{_KEY}, {_FACT}, {_INPUT}"
_REVISION = "revision, release_id, fact_digest"
_KEY_FIELDS = _KEY.split(", ")
_ORD = ("text[]",) * 5 + ("date[]",)
_JOIN_KEYS = "USING (" + _KEY + ")"


type ReferenceKey = tuple[str, str, str, str, str, date]


@dataclass(frozen=True, slots=True)
class ReferencePoint:
    source: str
    chain: str
    gtin: str
    source_scope: str
    price_kind: str
    day: date
    price: Decimal
    old_price: Decimal | None = None
    promo: str = "unknown"
    promo_until: date | None = None
    region: str | None = None
    source_url: str | None = None
    fetched_at: datetime | None = None
    source_updated_at: datetime | None = None
    input_sha256: str | None = None
    row_id: str | None = None
    rules_version: str | None = None


@dataclass(frozen=True, slots=True)
class VerifiedFact:
    # Створюється тільки після звірки саме цього запису з перевіреним випуском.
    point: ReferencePoint
    revision: int
    release_id: str


@dataclass(frozen=True, slots=True)
class Tombstone:
    key: ReferenceKey
    revision: int
    release_id: str


@dataclass(frozen=True, slots=True)
class WriteResult:
    written: int
    withdrawn: int
    repeated: int
    stale: int
    conflicts: int
    errors: tuple[tuple[int, str], ...]

    @property
    def skipped(self) -> int:
        return self.repeated + self.stale


def normalize_key(raw: ReferenceKey) -> ReferenceKey:
    source, chain, raw_gtin, scope, kind, day = raw
    gtin = checked_gtin(raw_gtin)
    if not gtin or gtin == "0000000000000":
        raise ValueError("invalid_gtin")
    if source not in LOCAL_SOURCES and not _FILE_SOURCE.fullmatch(source):
        raise ValueError("unknown_source")
    if not _ID.fullmatch(chain) or not scope.strip() or not kind.strip() or type(day) is not date:
        raise ValueError("invalid_key")
    return source, chain, gtin, scope, kind, day


def reference_key(point: ReferencePoint) -> ReferenceKey:
    return normalize_key(tuple(getattr(point, field) for field in _KEY_FIELDS))


def fact_digest(point: ReferencePoint) -> str:
    return _digest(_point(point, reference_key(point))[:6])


def fact_rank(point: ReferencePoint) -> tuple:
    return _rank(_point(point, reference_key(point)))


def _money(value: Decimal | None) -> Decimal | None:
    if value is None:
        return None
    if not value.is_finite() or not (0 < value < 100_000_000):
        raise ValueError("invalid_price")
    money = value.quantize(Decimal("0.01"))
    if value != money:
        raise ValueError("invalid_price")
    return money


def _point(point, key: ReferenceKey) -> tuple:
    source = key[0]
    price, old_price = _money(point.price), _money(point.old_price)
    if price is None or point.promo not in ("yes", "no", "unknown"):
        raise ValueError("invalid_fact")
    for stamp in (point.fetched_at, point.source_updated_at):
        if stamp is not None and stamp.utcoffset() is None:
            raise ValueError("naive_timestamp")
    if source in LOCAL_SOURCES:
        link = urlsplit(point.source_url or "")
        if link.scheme != "https" or link.netloc != LOCAL_SOURCES[source] or link.fragment:
            raise ValueError("invalid_attribution")
    elif point.source_url is not None:
        raise ValueError("invalid_attribution")
    fact = price, old_price, point.promo, point.promo_until, point.region, point.source_url
    row_id = getattr(point, "row_id", None)
    if row_id is None and point.fetched_at is None and point.source_updated_at is None:
        row_id = _digest((*key, *fact))
    return (*fact, point.fetched_at, point.source_updated_at, getattr(point, "input_sha256", None), row_id,
            getattr(point, "rules_version", None))


def _digest(fields: tuple) -> str:
    return sha256(json.dumps(fields, default=str, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _rank(fact: tuple) -> tuple:
    fetched_at, updated_at = fact[6:8]
    if updated_at is not None:
        return 2, updated_at
    if fetched_at is not None:
        return 1, fetched_at
    return 0, None


def _upsert(table: str, extras: str) -> str:
    fields = f"{_KEY}, {extras}"
    insert = ", ".join(f"${pos}" for pos in range(1, len(fields.split(", ")) + 1))
    assign = ", ".join(f"{field} = EXCLUDED.{field}" for field in extras.split(", "))
    return f"INSERT INTO {table} ({fields}) VALUES ({insert}) ON CONFLICT ({_KEY}) DO UPDATE SET {assign}"


async def _lock_sources(conn: asyncpg.Connection, sources: Iterable[str]) -> dict[str, int]:
    sources = sorted(set(sources))
    await conn.execute("""
        INSERT INTO reference_checkpoints (source) SELECT unnest($1::text[])
        ON CONFLICT DO NOTHING
        """, sources)
    return dict(await conn.fetch("""
        SELECT source, revision FROM reference_checkpoints WHERE source = ANY($1::text[])
        ORDER BY source FOR UPDATE
        """, sources))


def _prepare(points: Iterable) -> tuple[list, list]:
    rows, errors = [], []
    for index, entry in enumerate(points, 1):
        try:
            managed = isinstance(entry, (VerifiedFact, Tombstone))
            if isinstance(entry, Tombstone):
                key, fact = normalize_key(entry.key), None
            else:
                point = entry.point if managed else entry
                key = reference_key(point)
                fact = _point(point, key)
            state = None
            if managed:
                if (key[0] not in LOCAL_SOURCES or type(entry.revision) is not int
                        or not 0 < entry.revision < 2**63 or not entry.release_id):
                    raise ValueError("invalid_revision")
                state = entry.revision, entry.release_id, _digest(fact[:6]) if fact is not None else None
            rows.append((index, key, fact, state))
        except ValueError as exc:
            errors.append((index, str(exc)))
    return rows, errors


def _page_rows(rows: list, stored: dict, revisions: dict, counts: Counter, errors: list):
    # Факти одного рангу без попереднього переможця теж не обираємо за порядком у пакеті.
    by_rank = {}
    for _, key, fact, state in rows:
        rank = (3, state[0]) if state is not None else _rank(fact)
        by_rank.setdefault((key, rank), set()).add(fact[:6] if fact is not None else None)
    for entry in rows:
        index, key, fact, state = entry
        rank = (3, state[0]) if state is not None else _rank(fact)
        variants = by_rank[key, rank]
        if fact is not None and None in variants:
            counts["stale"] += 1
        elif len(variants) > 1 and None not in variants:
            current, old = revisions.get(key), stored.get(key)
            current_rank = (3, current[0]) if current is not None else _rank(old) if old is not None else None
            if current_rank is None or rank > current_rank:
                counts["conflicts"] += 1
                errors.append((index, "conflict"))
            else:
                yield entry
        else:
            yield entry


async def _apply(conn: asyncpg.Connection, rows: list, errors: list) -> WriteResult:
    counts = Counter()
    if rows:
        keys = dict.fromkeys(key for _, key, _, _ in rows)
        args = ", ".join(f"${i}::{kind}" for i, kind in enumerate(_ORD, 1))
        selected = f"unnest({args}) AS keys ({_KEY})"
        columns = tuple(zip(*keys, strict=True))
        stored = {tuple(row[:6]): tuple(row[6:]) for row in await conn.fetch(
            f"SELECT {_FIELDS} FROM {selected} JOIN reference_prices {_JOIN_KEYS}", *columns)}
        revisions = {tuple(row[:6]): tuple(row[6:]) for row in await conn.fetch(
            f"SELECT {_KEY}, {_REVISION} FROM {selected} JOIN reference_revisions {_JOIN_KEYS}", *columns)}
        price_changes, revision_changes = {}, {}
        candidates = _page_rows(rows, stored, revisions, counts, errors) if len(rows) > len(keys) else rows
        for index, key, fact, state in candidates:
            old = stored.get(key)
            current = revisions.get(key)
            if current is not None and (state is None or state[0] < current[0]):
                counts["stale"] += 1
                continue
            if current is not None and state[0] == current[0]:
                if state[2] == current[2]:
                    counts["repeated"] += 1
                    continue
                if current[2] is None:
                    counts["stale"] += 1
                    continue
                if fact is not None:
                    counts["conflicts"] += 1
                    errors.append((index, "conflict"))
                    continue
            if state is None and old is not None:
                rank, old_rank = _rank(fact), _rank(old)
                if rank < old_rank:
                    counts["stale"] += 1
                    continue
                if rank == old_rank:
                    if fact[:6] == old[:6]:
                        counts["repeated"] += 1
                    else:
                        counts["conflicts"] += 1
                        errors.append((index, "conflict"))
                    continue
            if state is not None:
                revisions[key] = revision_changes[key] = state
            stored[key] = price_changes[key] = fact
            counts["withdrawn" if fact is None else "written"] += 1
        if revision_changes:
            await conn.executemany(_upsert("reference_revisions", _REVISION),
                                   ((*key, *state) for key, state in revision_changes.items()))
        if facts := [(*key, *fact) for key, fact in price_changes.items() if fact is not None]:
            await conn.executemany(_upsert("reference_prices", f"{_FACT}, {_INPUT}"), facts)
        if deleted := [key for key, fact in price_changes.items() if fact is None]:
            key_match = " AND ".join(f"p.{field} = keys.{field}" for field in _KEY_FIELDS)
            await conn.execute(f"DELETE FROM reference_prices p USING {selected} WHERE {key_match}",
                               *zip(*deleted, strict=True))
    return WriteResult(counts["written"], counts["withdrawn"], counts["repeated"], counts["stale"],
                       counts["conflicts"], tuple(sorted(errors)))


async def write_page(conn: asyncpg.Connection, points: Iterable) -> WriteResult:
    """Одна сторінка Minfin/Pereplata, CSV або відновлення вже перевірених фактів/маркерів.

    Викликач архіву відкриває транзакцію файлу; цей запис не підтверджує актуальність випуску.
    """
    rows, errors = _prepare(points)
    async with conn.transaction():
        if rows:
            await _lock_sources(conn, (row[1][0] for row in rows))
        return await _apply(conn, rows, errors)


async def apply_release(
    conn: asyncpg.Connection, source: str, revision: int, entries: Iterable[VerifiedFact | Tombstone], *,
    base_revision: int | None = None, current_session: UUID | None = None,
) -> WriteResult:
    """Застосувати перевірений знімок/дельту. current_session тільки від звірки з чинним підписаним станом.

    Незмінні записи знімка можуть нести нижчі ревізії ключів. Коли базу дельти пропущено,
    потрібен повний знімок. Не передавати current_session при імпорті резервної копії.
    """
    rows, errors = _prepare(entries)
    if (source not in LOCAL_SOURCES or not 0 < revision < 2**63
            or errors or any(key[0] != source or state is None or state[0] > revision for _, key, _, state in rows)):
        raise ValueError("invalid_release")
    async with conn.transaction():
        previous = (await _lock_sources(conn, (source,)))[source]
        if revision < previous:
            return WriteResult(0, 0, 0, len(rows), 0, ())
        if base_revision is not None and revision > previous and not 0 <= base_revision == previous < revision:
            raise ValueError("missing_base_revision")
        result = await _apply(conn, rows, errors)
        if result.conflicts:
            raise ValueError("release_conflict")
        await conn.execute("""
            UPDATE reference_checkpoints SET revision = $2,
                session_id = COALESCE($3, CASE WHEN revision = $2 THEN session_id END)
            WHERE source = $1
            """, source, revision, current_session)
        return result


async def cleanup(conn: asyncpg.Connection, cutoff_by_source: Mapping[str, date]) -> int:
    """Видаляє лише ціни раніше явної межі джерела; ключі ревізій лишаються."""
    if not cutoff_by_source:
        return 0
    async with conn.transaction():
        await _lock_sources(conn, cutoff_by_source)
        result = await conn.execute("""
            DELETE FROM reference_prices p
            USING unnest($1::text[], $2::date[]) AS limits(source, cutoff)
            WHERE p.source = limits.source AND p.day < limits.cutoff
            """, list(cutoff_by_source), list(cutoff_by_source.values()))
    return int(result.split()[-1])


async def iter_archive(
    conn: asyncpg.Connection, *, sources: Sequence[str], session_id: UUID | None = None,
) -> AsyncIterator[asyncpg.Record]:
    """Дозволені викликачем джерела; курсор у транзакції того самого знімка архіву.

    Рядки revision != NULL потребують перевірки членства у випуску release_id при імпорті.
    tombstone відрізняє відкликання від факту, очищеного за строком (останній не експортується).
    """
    async for row in conn.cursor(f"""
        SELECT q.* FROM (
            SELECT {_FIELDS}, revision, release_id, revision IS NOT NULL AND fact_digest IS NULL AS tombstone
            FROM reference_prices FULL JOIN reference_revisions {_JOIN_KEYS}
        ) q
        LEFT JOIN reference_checkpoints c USING (source)
        WHERE q.source = ANY($1::text[]) AND (
            q.tombstone OR (q.price IS NOT NULL AND
                (q.revision IS NULL OR (q.revision <= c.revision AND c.session_id = $2)))
        )
        ORDER BY {_KEY}
        """, sources, session_id):
        yield row


@dataclass(frozen=True, slots=True)
class IndexEntry:
    key: str
    ref: dict
    checked_at: datetime
    backfilled_at: datetime | None = None


async def write_index(
    conn: asyncpg.Connection, source: str, entries: Sequence[IndexEntry], *, replace: bool = False,
) -> None:
    async with conn.transaction():
        await _lock_sources(conn, (source,))
        if entries:
            await conn.executemany("""
                INSERT INTO reference_index (source, key, ref, checked_at, backfilled_at) VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (source, key) DO UPDATE SET ref = EXCLUDED.ref, checked_at = EXCLUDED.checked_at,
                    backfilled_at = COALESCE(EXCLUDED.backfilled_at, CASE WHEN reference_index.ref = EXCLUDED.ref
                        THEN reference_index.backfilled_at END)
                WHERE reference_index.checked_at <= EXCLUDED.checked_at
                """, ((source, row.key, row.ref, row.checked_at, row.backfilled_at) for row in entries))
        if replace:
            await conn.execute("DELETE FROM reference_index WHERE source = $1 AND NOT (key = ANY($2::text[]))",
                               source, [row.key for row in entries])


async def read_index(conn: asyncpg.Connection, source: str, keys: Sequence[str] | None = None) -> dict[str, IndexEntry]:
    rows = await conn.fetch("""
        SELECT key, ref, checked_at, backfilled_at FROM reference_index
        WHERE source = $1 AND ($2::text[] IS NULL OR key = ANY($2)) ORDER BY key
        """, source, keys)
    return {row[0]: IndexEntry(*row) for row in rows}
