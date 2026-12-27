"""Ручний CSV: обмежені пакети в одній транзакції, без підвищення довіри."""

import asyncio
import csv
import re
import unicodedata
from collections.abc import Collection
from datetime import date
from decimal import Decimal
from typing import BinaryIO

from asyncpg import Connection

from ..archive_format import ArchiveInputError
from .storage import ReferencePoint, reference_key, write_page

_HEADER = ("source_name", "chain", "gtin", "day", "price", "old_price", "promo", "region")
_COLUMNS = ("line", "source", "chain", "gtin", "source_scope", "price_kind", "day", "price", "old_price", "promo", "region")
_PAGE = 128
_LINE_BYTES = 4096
_ERROR_LIMIT = 20
_MONEY = re.compile(r"[0-9]{1,8}(?:\.[0-9]{1,2})?")


def _read_line(source: BinaryIO) -> bytes | None:
    line = source.readline(_LINE_BYTES + 1)
    if len(line) <= _LINE_BYTES:
        return line
    while line and not line.endswith(b"\n"):
        line = source.readline(_LINE_BYTES + 1)
    return None


def _parse(line: bytes, *, header: bool = False) -> list[str]:
    try:
        return next(csv.reader([line.decode("utf-8-sig" if header else "utf-8")], strict=True))
    except UnicodeError as exc:
        raise ValueError("invalid_encoding") from exc
    except csv.Error as exc:
        raise ValueError("invalid_csv") from exc


def _money(value: str) -> Decimal:
    if not _MONEY.fullmatch(value) or not (amount := Decimal(value)):
        raise ValueError("invalid_price")
    return amount


def _record(line_no: int, line: bytes | None, chains: Collection[str], today: date) -> tuple:
    if line is None:
        raise ValueError("line_too_long")
    fields = _parse(line)
    if len(fields) != len(_HEADER):
        raise ValueError("invalid_columns")
    source, chain, gtin, stamp, price, old, promo, region = (field.strip() for field in fields)
    if not source or not source.isprintable():
        raise ValueError("invalid_source_name")
    if chain not in chains:
        raise ValueError("unknown_chain")
    try:
        day = date.fromisoformat(stamp)
    except ValueError as exc:
        raise ValueError("invalid_day") from exc
    if day.isoformat() != stamp or day > today:
        raise ValueError("invalid_day")
    if promo not in {"yes", "no", "unknown"}:
        raise ValueError("invalid_promo")
    if region and (not region.isprintable() or len(region.encode()) > 256):
        raise ValueError("invalid_region")
    region = unicodedata.normalize("NFC", region)
    scope = f"city:{region.casefold()}" if region else "unknown"
    point = ReferencePoint(f"file:{source}", chain, gtin, scope, "unknown", day,
                           _money(price), _money(old) if old else None, promo, region=region or None)
    return line_no, *reference_key(point), point.price, point.old_price, point.promo, point.region


def _read_page(source: BinaryIO, chains: Collection[str], today: date, first_line: int) -> tuple[int, list, list]:
    records, errors = [], []
    for line_no in range(first_line, first_line + _PAGE):
        line = _read_line(source)
        if line == b"":
            return 0, records, errors
        try:
            records.append(_record(line_no, line, chains, today))
        except ValueError as exc:
            errors.append((line_no, str(exc)))
    return first_line + _PAGE, records, errors


async def _read(operation, *args):
    # Імпортер архіву володіє дескриптором: не закриваємо його посеред читання.
    job = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        await asyncio.gather(job, return_exceptions=True)
        raise


async def import_csv(connection: Connection, source: BinaryIO, *, today: date, chains: Collection[str]) -> dict:
    errors: list[tuple[int, str]] = []
    written = skipped = 0

    def reject(line: int, reason: str) -> None:
        nonlocal skipped
        skipped += 1
        if len(errors) < _ERROR_LIMIT or (line, reason) < errors[-1]:
            errors.append((line, reason))
            errors.sort()
            del errors[_ERROR_LIMIT:]

    try:
        first = await _read(_read_line, source)
        if first is None or tuple(_parse(first, header=True)) != _HEADER:
            raise ArchiveInputError("Невалідний заголовок довідкового CSV.")
        async with connection.transaction():
            await connection.execute("""
                CREATE TEMP TABLE reference_csv_stage (
                    line bigint NOT NULL, source text NOT NULL, chain text NOT NULL, gtin text NOT NULL,
                    source_scope text NOT NULL, price_kind text NOT NULL, day date NOT NULL,
                    price numeric NOT NULL, old_price numeric, promo text NOT NULL, region text
                ) ON COMMIT DROP
                """)
            line_no = 2
            while line_no:
                line_no, records, failures = await _read(_read_page, source, chains, today, line_no)
                for line, reason in failures:
                    reject(line, reason)
                if records:
                    await connection.copy_records_to_table("reference_csv_stage", schema_name="pg_temp",
                                                           records=records, columns=_COLUMNS)

            batch = []

            async def flush() -> None:
                nonlocal written, skipped
                result = await write_page(connection, (point for _, point in batch))
                written += result.written
                skipped += result.skipped
                for index, reason in result.errors:
                    reject(batch[index - 1][0], reason)
                batch.clear()

            # Виявляємо суперечливі факти з одного файла навіть на різних сторінках.
            # Порядок джерел узгоджений із замками спільного запису.
            async for row in connection.cursor("""
                WITH conflicts AS (
                    SELECT source, chain, gtin, source_scope, price_kind, day
                    FROM pg_temp.reference_csv_stage
                    GROUP BY source, chain, gtin, source_scope, price_kind, day
                    HAVING COUNT(DISTINCT (price, old_price, promo, region)) > 1
                )
                SELECT s.*, c.source IS NOT NULL AS conflict
                FROM pg_temp.reference_csv_stage s
                LEFT JOIN conflicts c USING (source, chain, gtin, source_scope, price_kind, day)
                ORDER BY s.source COLLATE "C", s.line
                """, prefetch=_PAGE):
                if row["conflict"]:
                    reject(row["line"], "conflict")
                    continue
                batch.append((row["line"], ReferencePoint(*row[1:10], region=row["region"])))
                if len(batch) == _PAGE:
                    await flush()
            if batch:
                await flush()
    except (OSError, ValueError) as exc:
        if isinstance(exc, ArchiveInputError):
            raise
        raise ArchiveInputError("Пошкоджений або недоступний довідковий CSV.") from exc

    return {"kind": "reference", "products": 0, "prices": 0, "reference": written,
            "skipped": skipped, "errors": [{"line": line, "reason": reason} for line, reason in errors]}
