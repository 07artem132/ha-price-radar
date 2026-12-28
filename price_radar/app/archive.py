"""Файлові команди архіву. Читання й застосування оперують логічними точками."""

import asyncio
import gzip
import json
import os
import stat
import zlib
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol

from aiohttp import web
from asyncpg import Connection

from .archive_format import (
    ROW_BYTES, ArchiveInputError, ArchivePackageError, ArchiveRowError, check_header, dump_row,
    export_card, export_price, header, read_card, read_price, read_row,
)
from .archive_jobs import ArchiveJob, ArchiveJobs
from .clock import KYIV, Clock
from .db import Database
from .history.contract import DailyPoint, merge_daily
from .history.reader import iter_archive
from .history.storage import write_page
from .products import iter_archive_products, lock_products_for_history, restore_archive_products

if TYPE_CHECKING:
    from .scheduler import Scheduler

SHARE_DIR = Path("/share/price_radar")
_PAGE = 32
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
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ArchiveInputError("Файл архіву має бути звичайним файлом без посилань.")
        with os.fdopen(fd, "rb", closefd=False) as source:
            yield source
    finally:
        os.close(fd)


async def _in_thread(func, *args):
    # Не закриваємо gzip/файл, поки незавершена операція з ним виконується в потоці.
    job = asyncio.create_task(asyncio.to_thread(func, *args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise


@asynccontextmanager
async def _thread_context(manager):
    # ExitStack забирає ресурс навіть якщо запит скасовано в момент його відкриття.
    stack = ExitStack()
    try:
        yield await _in_thread(stack.enter_context, manager)
    finally:
        await _in_thread(stack.close)


def _write_chunk(stream: gzip.GzipFile, rows: list[dict]) -> None:
    for row in rows:
        stream.write(_export_line(row))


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


@contextmanager
def _export_file(directory: int, temporary: str):
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb", closefd=False) as file:
            yield file
    finally:
        os.close(fd)
        with suppress(FileNotFoundError):
            os.unlink(temporary, dir_fd=directory)


@contextmanager
def _compress(file: BinaryIO):
    with gzip.GzipFile(filename="", fileobj=file, mode="wb", mtime=0) as stream:
        yield stream
    file.flush()
    os.fsync(file.fileno())


def _remove_partial(path: Path, job_ids: list[str]) -> None:
    with suppress(FileNotFoundError), _directory(path) as directory:
        for job_id in job_ids:
            with suppress(FileNotFoundError):
                os.unlink(f".archive-{job_id}.part", dir_fd=directory)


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
                    try:
                        point = read_price(row)
                    except ArchivePackageError as exc:
                        del row["package"]
                        point = read_price(row)
                        result.reject(line, str(exc))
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


async def _yield_to_scan(scheduler: "Scheduler", job: ArchiveJob) -> None:
    while scheduler.running:
        phase = job.phase
        job.phase = "paused_for_scan"
        await scheduler.wait_scan_idle()
        job.phase = phase


async def _stage(connection: Connection, source: BinaryIO, schema_version: int, result: _ImportResult,
                 reference: ReferenceArchive | None, job: ArchiveJob, scheduler: "Scheduler") -> None:
    try:
        with gzip.GzipFile(fileobj=source, mode="rb") as stream:
            raw = await _in_thread(stream.readline, ROW_BYTES + 1)
            check_header(read_row(raw), schema_version)
            line = 2
            while True:
                await _yield_to_scan(scheduler, job)
                lines, records = await _in_thread(_read_page, stream, line, result, reference)
                if records:
                    await connection.copy_records_to_table(_STAGE, schema_name="pg_temp", records=records)
                line += lines
                job.progress("validating", line - 2)
                if lines < _PAGE:
                    return
    except (OSError, EOFError, zlib.error) as exc:
        raise ArchiveInputError("Пошкоджений або недоступний gzip-файл архіву.") from exc


async def _lock_and_restore_products(connection: Connection, result: _ImportResult, job: ArchiveJob) -> None:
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
        job.processed += len(batch)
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


async def _apply_prices(connection: Connection, *, today: date, result: _ImportResult, job: ArchiveJob) -> None:
    batch: list[DailyPoint] = []
    lines = {}

    async def flush() -> None:
        written = await write_page(connection, batch, retention_day=today)
        result.prices += len(batch) - len(set(written.expired).union(written.conflicts))
        result.skipped += len(written.expired)
        for key in written.conflicts:
            result.reject(lines[key], "conflicting_daily_point")
        job.processed += len(batch)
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
                           result: _ImportResult, job: ArchiveJob) -> None:
    batch = []

    async def flush() -> None:
        written, skipped, errors = await reference.apply_page(connection, batch, today=today)
        result.reference += written
        result.skipped += skipped
        for line, reason in errors:
            result.reject(line, reason)
        job.processed += len(batch)
        batch.clear()

    query = f"SELECT line, payload FROM pg_temp.{_STAGE} WHERE kind = 'reference' ORDER BY line"
    async for row in connection.cursor(query, prefetch=_PAGE):
        batch.append((row["line"], json.loads(row["payload"])))
        if len(batch) == _PAGE:
            await flush()
    if batch:
        await flush()


class _ScanStarted(Exception):
    pass


class ArchiveApi:
    def __init__(self, database: Database, clock: Clock, directory: Path, *,
                 scheduler: Callable[[], "Scheduler"], reference: ReferenceArchive | None = None,
                 reference_csv: ReferenceCsv | None = None) -> None:
        self._database = database
        self._clock = clock
        self._directory = directory
        self._scheduler = scheduler
        self._reference = reference
        self._reference_csv = reference_csv
        self._jobs = ArchiveJobs(database, self._cleanup_partials)
        self._export_slot = asyncio.Lock()

    async def _cleanup_partials(self, interrupted: list[str]) -> None:
        # Недоступний /share не має блокувати старт радара.
        with suppress(OSError):
            await _in_thread(_remove_partial, self._directory, interrupted)

    async def open(self) -> None:
        await self._jobs.open()

    async def context(self, _: web.Application):
        try:
            yield
        finally:
            await self._jobs.close()

    async def status(self, request: web.Request) -> web.Response:
        status, payload = await self._jobs.status(request.match_info["id"])
        return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})

    async def cancel(self, request: web.Request) -> web.Response:
        status, payload = await self._jobs.cancel(request.match_info["id"])
        return web.json_response(payload, status=status, headers={"Cache-Control": "no-store"})

    async def _respond(self, request: web.Request, action: str,
                       run: Callable[[ArchiveJob, Connection], Awaitable[dict]]) -> web.Response:
        status, job = self._jobs.start(action, run)
        if status != 202:
            return web.json_response(job, status=status)
        if await asyncio.shield(job.ready) and request.query.get("background") == "1":
            return web.json_response(job.status(), status=202, headers={"Cache-Control": "no-store"})
        terminal = await asyncio.shield(job.task)
        return web.json_response(terminal["result"] if "result" in terminal else {"error": terminal["error"]},
                                 status=terminal["http_status"])

    async def export(self, request: web.Request) -> web.Response:
        return await self._respond(request, "export", self._export)

    async def _export(self, job: ArchiveJob, connection: Connection) -> dict:
        async with self._export_slot:
            return await self._export_snapshot(job, connection)

    async def _export_snapshot(self, job: ArchiveJob, connection: Connection) -> dict:
        now = self._clock.now()
        today = self._clock.today()
        stem = now.astimezone(KYIV).strftime("price-radar-%Y%m%d-%H%M%S")
        counts = {"products": 0, "prices": 0, "reference": 0}
        scheduler = self._scheduler()
        job.progress("writing")
        await _yield_to_scan(scheduler, job)
        async with _thread_context(_directory(self._directory, create=True)) as directory:
            temporary = f".archive-{job.id}.part"
            async with _thread_context(_export_file(directory, temporary)) as file:
                async with _thread_context(_compress(file)) as stream:
                    rows = [header(self._database.schema_version, now)]

                    async def flush() -> None:
                        await _yield_to_scan(scheduler, job)
                        await _in_thread(_write_chunk, stream, rows)
                        rows.clear()
                        job.processed = sum(counts.values())

                    async def append(row: dict, kind: str) -> None:
                        rows.append(row)
                        counts[kind] += 1
                        if len(rows) == _PAGE:
                            await flush()

                    async with connection.transaction(isolation="repeatable_read", readonly=True):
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
                        await flush()
                await _yield_to_scan(scheduler, job)
                job.progress("publishing", job.processed, job.processed)
                job.finishing = True
                name = await _in_thread(_publish, directory, temporary, stem)
        return {"file": name, **counts}

    async def import_(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            name = _basename(body.get("file") if isinstance(body, dict) else None)
        except (ValueError, RecursionError):
            return web.json_response({"error": "Потрібне базове ім’я файлу .jsonl.gz або .csv."}, status=400)
        return await self._respond(request, "import", lambda job, connection: self._import(name, job, connection))

    async def _import(self, name: str, job: ArchiveJob, connection: Connection) -> dict:
        async with _thread_context(_source(self._directory, name)) as source:
            today = self._clock.today()
            if name.endswith(".csv"):
                if self._reference_csv is None:
                    raise ArchiveInputError("Імпорт довідкового CSV недоступний.")

                async def apply_csv() -> dict:
                    job.progress("reference")
                    await _in_thread(source.seek, 0)
                    return await self._reference_csv(connection, source, today=today)

                return await self._apply_with_scan_priority(connection, job, apply_csv)
            return await self._restore(connection, source, today=today, job=job)

    async def _apply_with_scan_priority(
        self, connection: Connection, job: ArchiveJob, apply: Callable[[], Awaitable[dict]],
    ) -> dict:
        scheduler = self._scheduler()

        async def write() -> dict:
            result = await apply()
            await self._jobs.complete_import(connection, job, result)
            return result

        while True:
            if scheduler.running:
                job.progress("paused_for_scan")
                await scheduler.wait_scan_idle()
            try:
                # Лише тіло транзакції скасовується сканом. Rollback та commit не перериваємо,
                # а курсор/запит asyncpg обов'язково завершуються перед повторним використанням з'єднання.
                async with connection.transaction():
                    scan = asyncio.create_task(scheduler.wait_scan_started())
                    work = asyncio.create_task(write())
                    try:
                        await asyncio.wait((work, scan), return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        for task in (work, scan):
                            if not task.done():
                                task.cancel()
                        await asyncio.gather(work, scan, return_exceptions=True)
                    if not scan.cancelled() or scheduler.running:
                        raise _ScanStarted
                    result = work.result()
                    job.finishing = True
                    return result
            except _ScanStarted:
                job.progress("paused_for_scan")
                await scheduler.wait_scan_idle()

    async def _restore(self, connection: Connection, source: BinaryIO, *, today: date, job: ArchiveJob) -> dict:
        validation = _ImportResult()
        scheduler = self._scheduler()
        job.progress("validating")
        async with connection.transaction():
            await connection.execute(f"""
                CREATE TEMP TABLE {_STAGE} (
                    kind text NOT NULL, line bigint NOT NULL, product_key text, scope_id text, day date,
                    last_seen timestamptz, payload text NOT NULL
                ) ON COMMIT PRESERVE ROWS
                """)
            await _stage(connection, source, self._database.schema_version, validation, self._reference,
                         job, scheduler)
            await _yield_to_scan(scheduler, job)
            await connection.execute(f"ANALYZE pg_temp.{_STAGE}")

        async def apply() -> dict:
            result = _ImportResult(skipped=validation.skipped, errors=validation.errors.copy())
            job.progress("products")
            await self._database.prepare_price_write(connection)
            await _lock_and_restore_products(connection, result, job)
            job.progress("prices")
            await _apply_prices(connection, today=today, result=result, job=job)
            if self._reference is not None:
                job.progress("reference")
                await _apply_reference(connection, self._reference, today=today, result=result, job=job)
            return result.response()

        return await self._apply_with_scan_priority(connection, job, apply)
