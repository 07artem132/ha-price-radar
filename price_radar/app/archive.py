"""Файлові команди архіву. Читання й застосування оперують логічними точками."""

import asyncio
import gzip
import json
import logging
import os
import stat
import zlib
from collections.abc import AsyncIterator, Awaitable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import BinaryIO, Protocol
from uuid import uuid4

from aiohttp import web
from asyncpg import Connection

from .archive_format import (
    ROW_BYTES, ArchiveInputError, ArchiveRowError, check_header, dump_row, export_card, export_price,
    header, read_card, read_price, read_row,
)
from .clock import KYIV, Clock
from .db import Database
from .history.contract import DailyPoint, merge_daily
from .history.reader import iter_archive
from .history.storage import write_page
from .products import iter_archive_products, lock_products_for_history, restore_archive_products

LOGGER = logging.getLogger(__name__)
SHARE_DIR = Path("/share/price_radar")
_PAGE = 128
_ERROR_LIMIT = 20
_STAGE = "archive_import_stage"


class ReferenceArchive(Protocol):
    """Шов C.4: лише дозволені довідкові записи, та сама транзакція архіву."""

    def export(self, connection: Connection, *, today: date) -> AsyncIterator[dict]: ...

    def prepare(self, row: dict) -> dict | None: ...

    async def apply_page(self, connection: Connection, rows: list[tuple[int, dict]], *, today: date
                         ) -> tuple[int, int, list[tuple[int, str]]]: ...


class ReferenceCsv(Protocol):
    def __call__(self, connection: Connection, source: BinaryIO, *, today: date) -> Awaitable[dict]: ...


@dataclass(slots=True)
class _ImportResult:
    products: int = 0
    prices: int = 0
    reference: int = 0
    skipped: int = 0
    errors: list[dict] = field(default_factory=list)

    def reject(self, line: int, reason: str) -> None:
        # Застосування сортує записи за ключем; повертаємо перші помилки саме у порядку файла.
        if len(self.errors) == _ERROR_LIMIT and self.errors[-1]["line"] <= line:
            return
        self.errors.append({"line": line, "reason": reason})
        self.errors.sort(key=lambda value: value["line"])
        if len(self.errors) > _ERROR_LIMIT:
            self.errors.pop()

    def response(self) -> dict:
        return {"kind": "archive", "products": self.products, "prices": self.prices, "reference": self.reference,
                "skipped": self.skipped, "errors": self.errors}


def _basename(name: object) -> str:
    if not isinstance(name, str) or not name.endswith((".jsonl.gz", ".csv")):
        raise ArchiveInputError("Потрібне базове ім’я файлу .jsonl.gz або .csv.")
    if any(c in "/\\:" or ord(c) < 32 or ord(c) == 127 for c in name):
        raise ArchiveInputError("Потрібне базове ім’я файлу .jsonl.gz або .csv.")
    try:
        if len(name.encode("utf-8")) <= 255:
            return name
    except UnicodeError:
        pass
    raise ArchiveInputError("Невалідне ім’я файлу архіву.")


@contextmanager
def _directory(path: Path, *, create: bool = False):
    if create:
        path.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _source(path: Path, name: str):
    try:
        with _directory(path) as directory:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ArchiveInputError("Небезпечний або недоступний шлях файлу.") from exc
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ArchiveInputError("Файл архіву має бути звичайним файлом без посилань.")
        yield source


async def _in_thread(func, *args):
    # Не закриваємо gzip/файл, поки незавершена операція з ним виконується в потоці.
    job = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise


def _write_chunk(stream: gzip.GzipFile, rows: list[bytes]) -> None:
    for row in rows:
        stream.write(row)


def _export_line(row: dict) -> bytes:
    line = (dump_row(row) + "\n").encode("utf-8")
    if len(line) > ROW_BYTES:
        raise ArchiveInputError("Рядок власних даних перевищує межу формату архіву.")
    return line


def _publish(directory: int, temporary: str, stem: str) -> str:
    suffix = 1
    while True:
        name = f"{stem}{'' if suffix == 1 else f'-{suffix}'}.jsonl.gz"
        try:
            os.link(temporary, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
        except FileExistsError:
            suffix += 1
        else:
            return name


def _read_page(stream: gzip.GzipFile, first_line: int, result: _ImportResult, reference: ReferenceArchive | None):
    records = []
    lines = 0
    for line in range(first_line, first_line + _PAGE):
        raw = stream.readline(ROW_BYTES + 1)
        if not raw:
            break
        lines += 1
        row = read_row(raw)
        try:
            match row.get("type"):
                case "product":
                    card = read_card(row)
                    records.append(("product", line, card["product_key"], None, None, card["last_seen"], dump_row(card)))
                case "price":
                    point = read_price(row)
                    records.append(("price", line, *point.key, None, dump_row(export_price(point))))
                case "reference":
                    entry = reference.prepare(row) if reference is not None else None
                    if entry is None:
                        result.skipped += 1
                    else:
                        records.append(("reference", line, None, None, None, None, dump_row(entry)))
                case _:
                    result.reject(line, "unknown_record_type")
        except ArchiveRowError as exc:
            result.reject(line, str(exc))
        except OverflowError:
            result.reject(line, "invalid_timestamp")
    return lines, records


async def _stage(connection: Connection, source: BinaryIO, schema_version: int, result: _ImportResult,
                 reference: ReferenceArchive | None, operation: str) -> int:
    try:
        with gzip.GzipFile(fileobj=source, mode="rb") as stream:
            raw = await _in_thread(stream.readline, ROW_BYTES + 1)
            check_header(read_row(raw), schema_version)
            line = 2
            while True:
                lines, records = await _in_thread(_read_page, stream, line, result, reference)
                if records:
                    await connection.copy_records_to_table(_STAGE, schema_name="pg_temp", records=records)
                line += lines
                if lines < _PAGE:
                    return line - 2
                if (line - 2) % (_PAGE * 64) == 0:
                    LOGGER.info("Імпорт власного архіву %s: перевірено %d рядків.", operation, line - 2)
    except (OSError, EOFError, zlib.error) as exc:
        raise ArchiveInputError("Пошкоджений або недоступний gzip-файл архіву.") from exc


async def _lock_and_restore_products(connection: Connection, result: _ImportResult) -> None:
    # Скани, каталог і архів беруть продуктові замки у тому ж порядку перед записом історії.
    batch = []
    cards: bool | None = None

    async def flush() -> None:
        if cards:
            written = await restore_archive_products(connection, batch)
            result.products += written
            result.skipped += len(batch) - written
        else:
            await lock_products_for_history(connection, batch)
        batch.clear()

    query = f"""
        WITH latest_card AS (
            SELECT DISTINCT ON (product_key) product_key, payload
            FROM pg_temp.{_STAGE} WHERE kind = 'product' ORDER BY product_key, last_seen DESC, line
        ), keys AS (
            SELECT product_key FROM pg_temp.{_STAGE} WHERE kind IN ('product', 'price') GROUP BY product_key
        )
        SELECT keys.product_key, latest_card.payload FROM keys LEFT JOIN latest_card USING (product_key)
        ORDER BY keys.product_key COLLATE "C"
        """
    total_cards = await connection.fetchval(f"SELECT count(*) FROM pg_temp.{_STAGE} WHERE kind = 'product'")
    distinct_cards = 0
    async for row in connection.cursor(query, prefetch=_PAGE):
        payload = row["payload"]
        if batch and (cards != (payload is not None) or len(batch) == _PAGE):
            await flush()
        cards = payload is not None
        if cards:
            distinct_cards += 1
            batch.append(payload)
        else:
            batch.append(row["product_key"])
    if batch:
        await flush()
    result.skipped += total_cards - distinct_cards


async def _apply_prices(connection: Connection, *, today: date, result: _ImportResult) -> None:
    batch: list[DailyPoint] = []
    lines = {}

    async def flush() -> None:
        written = await write_page(connection, batch, retention_day=today)
        result.prices += len(batch) - len(set(written.expired).union(written.conflicts))
        result.skipped += len(written.expired)
        for key in written.conflicts:
            result.reject(lines[key], "conflicting_daily_point")
        lines.clear()
        batch.clear()

    query = f"""
        SELECT a.line, a.payload, p.product_key IS NOT NULL AS product_found
        FROM pg_temp.{_STAGE} AS a LEFT JOIN products AS p USING (product_key)
        WHERE a.kind = 'price' ORDER BY a.product_key, a.scope_id, a.day, a.line
        """
    current = None
    first_line = 0
    async for row in connection.cursor(query, prefetch=_PAGE):
        if not row["product_found"]:
            result.reject(row["line"], "product_missing")
            continue
        point = read_price(json.loads(row["payload"]))
        if current is not None and current.key == point.key:
            merged = merge_daily(current, point)
            if merged.conflict:
                result.reject(row["line"], "conflicting_daily_point")
            if merged.point.facts is point.facts:
                first_line = row["line"]
            current = merged.point
            continue
        if current is not None:
            batch.append(current)
            lines[current.key] = first_line
            if len(batch) == _PAGE:
                await flush()
        current = point
        first_line = row["line"]
    if current is not None:
        batch.append(current)
        lines[current.key] = first_line
        await flush()


async def _apply_reference(connection: Connection, reference: ReferenceArchive, *, today: date,
                           result: _ImportResult) -> None:
    batch = []

    async def flush() -> None:
        written, skipped, errors = await reference.apply_page(connection, batch, today=today)
        result.reference += written
        result.skipped += skipped
        for line, reason in errors:
            result.reject(line, reason)
        batch.clear()

    query = f"SELECT line, payload FROM pg_temp.{_STAGE} WHERE kind = 'reference' ORDER BY line"
    async for row in connection.cursor(query, prefetch=_PAGE):
        batch.append((row["line"], json.loads(row["payload"])))
        if len(batch) == _PAGE:
            await flush()
    if batch:
        await flush()


class ArchiveApi:
    def __init__(self, database: Database, clock: Clock, directory: Path = SHARE_DIR, *,
                 reference: ReferenceArchive | None = None, reference_csv: ReferenceCsv | None = None) -> None:
        self._database = database
        self._clock = clock
        self._directory = directory
        self._reference = reference
        self._reference_csv = reference_csv
        self._importing = asyncio.Lock()

    async def export(self, request: web.Request) -> web.Response:
        operation = uuid4().hex
        now = self._clock.now()
        today = self._clock.today()
        stem = now.astimezone(KYIV).strftime("price-radar-%Y%m%d-%H%M%S")
        counts = {"products": 0, "prices": 0, "reference": 0}
        try:
            with _directory(self._directory, create=True) as directory:
                temporary = f".archive-{operation}.part"
                fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
                try:
                    with os.fdopen(fd, "wb") as file, gzip.GzipFile(filename="", fileobj=file, mode="wb", mtime=0) as stream:
                        rows = [_export_line(header(self._database.schema_version, now))]

                        async def append(row: dict, kind: str) -> None:
                            rows.append(_export_line(row))
                            counts[kind] += 1
                            if len(rows) == _PAGE:
                                await _in_thread(_write_chunk, stream, rows)
                                rows.clear()
                                count = sum(counts.values()) + 1
                                if count % (_PAGE * 64) == 0:
                                    LOGGER.info("Експорт власного архіву %s: записано %d рядків.", operation, count)

                        async with self._database.acquire() as connection, connection.transaction(
                            isolation="repeatable_read", readonly=True,
                        ):
                            async for card in iter_archive_products(connection):
                                await append(export_card(card), "products")
                            async for point in iter_archive(connection, today=today):
                                await append(export_price(point), "prices")
                            if self._reference is not None:
                                async for row in self._reference.export(connection, today=today):
                                    if row.get("type") != "reference":
                                        raise ArchiveInputError("Некоректний довідковий запис.")
                                    await append(row, "reference")
                        if rows:
                            await _in_thread(_write_chunk, stream, rows)
                    name = _publish(directory, temporary, stem)
                finally:
                    os.unlink(temporary, dir_fd=directory)
        except (OSError, ArchiveInputError):
            return web.json_response({"error": "Не вдалося записати власний архів."}, status=500)
        LOGGER.info("Експорт власного архіву %s: карток %d, цін %d, довідкових %d.", operation,
                    counts["products"], counts["prices"], counts["reference"])
        return web.json_response({"file": name, **counts})

    async def import_(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            name = _basename(body.get("file") if isinstance(body, dict) else None)
        except (ValueError, RecursionError):
            return web.json_response({"error": "Потрібне базове ім’я файлу .jsonl.gz або .csv."}, status=400)
        if self._importing.locked():
            return web.json_response({"error": "Імпорт уже триває."}, status=409)
        async with self._importing:
            try:
                with _source(self._directory, name) as source:
                    today = self._clock.today()
                    async with self._database.acquire() as connection:
                        if name.endswith(".csv"):
                            if self._reference_csv is None:
                                raise ArchiveInputError("Імпорт довідкового CSV недоступний.")
                            response = await self._reference_csv(connection, source, today=today)
                        else:
                            response = await self._restore(connection, source, today=today)
            except FileNotFoundError:
                return web.json_response({"error": "Файл архіву не знайдено."}, status=404)
            except ArchiveInputError as exc:
                return web.json_response({"error": str(exc)}, status=400)
        return web.json_response(response)

    async def _restore(self, connection: Connection, source: BinaryIO, *, today: date) -> dict:
        result = _ImportResult()
        operation = uuid4().hex
        LOGGER.info("Імпорт власного архіву %s: перевірка файлу.", operation)
        try:
            async with connection.transaction():
                await connection.execute(f"""
                    CREATE TEMP TABLE {_STAGE} (
                        kind text NOT NULL, line bigint NOT NULL, product_key text, scope_id text, day date,
                        last_seen timestamptz, payload text NOT NULL
                    ) ON COMMIT PRESERVE ROWS
                    """)
                lines = await _stage(connection, source, self._database.schema_version, result, self._reference, operation)
                await connection.execute(f"ANALYZE pg_temp.{_STAGE}")
            LOGGER.info("Імпорт власного архіву %s: застосування %d рядків.", operation, lines)
            async with connection.transaction():
                await self._database.prepare_price_write(connection)
                await _lock_and_restore_products(connection, result)
                await _apply_prices(connection, today=today, result=result)
                if self._reference is not None:
                    await _apply_reference(connection, self._reference, today=today, result=result)
        finally:
            await connection.execute(f"DROP TABLE IF EXISTS pg_temp.{_STAGE}")
        LOGGER.info("Імпорт власного архіву %s: карток %d, цін %d, довідкових %d, пропущено %d.",
                    operation, result.products, result.prices, result.reference, result.skipped)
        return result.response()
