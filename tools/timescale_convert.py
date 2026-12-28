"""Явне перенесення історії з уже зафіксованого plain PostgreSQL."""

import argparse
import asyncio
import os
import sys

import asyncpg

from price_radar.app import history_timescale
from price_radar.app.db import postgres_version_error


class ConversionUnavailable(Exception):
    pass


async def convert_plain(dsn: str, schema: str) -> None:
    quoted_schema = '"' + schema.replace('"', '""') + '"'
    connection = await asyncpg.connect(dsn, server_settings={"search_path": quoted_schema})
    try:
        if error := postgres_version_error(connection):
            raise ConversionUnavailable(error)
        async with connection.transaction():
            await history_timescale.lock(connection, schema)
            if not await connection.fetchval("SELECT to_regclass('history_storage') IS NOT NULL"):
                raise ConversionUnavailable("Запустіть штатні міграції до 0046 або новішої перед перенесенням.")
            if await connection.fetchval("SELECT mode FROM history_storage WHERE singleton") != "postgresql":
                raise ConversionUnavailable("Схема не зафіксована в режимі PostgreSQL.")
            api, reason = await history_timescale.eligibility(connection)
            if api is None:
                raise ConversionUnavailable(f"TimescaleDB недоступна: {reason}.")
            await history_timescale.convert(connection, api)
            await connection.execute("UPDATE history_storage SET mode = 'timescaledb', reason = NULL WHERE singleton")
    finally:
        await connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schema", required=True, help="Схема Цінового радара")
    parser.add_argument("--apply", action="store_true", help="Add-on зупинений, резервну копію перевірено")
    args = parser.parse_args()
    if not args.apply:
        parser.error("Підтвердьте перенесення параметром --apply.")
    if not (dsn := os.environ.get("PRICE_RADAR_DATABASE_URL")):
        parser.error("Задайте PRICE_RADAR_DATABASE_URL (роль-власник схеми).")
    try:
        asyncio.run(convert_plain(dsn, args.schema))
    except ConversionUnavailable as exc:
        print(exc, file=sys.stderr)
        return 1
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, ValueError) as exc:
        state = getattr(exc, "sqlstate", None) or "connection_error"
        print(f"Перенесення не завершено ({state}).", file=sys.stderr)
        return 1
    print("Схема зафіксована в режимі TimescaleDB.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
