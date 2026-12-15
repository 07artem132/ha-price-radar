"""Внутрішній HTTP API Цінового радара."""

import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

from aiohttp import web

from .clock import Clock
from .db import MIGRATIONS, Database

API_VERSION = 1
PORT = 8097
DATABASE = web.AppKey("database", Database)


async def _database_context(app: web.Application):
    task = asyncio.create_task(app[DATABASE].run())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _health(request: web.Request) -> web.Response:
    database = request.app[DATABASE]
    await database.check_ready()
    return web.json_response({
        "api_version": API_VERSION,
        "database": database.state,
        "schema_version": database.schema_version,
    })


async def _chains(request: web.Request) -> web.Response:
    # Підтримуваних мереж ще немає: реєстр додається разом з провайдерами.
    return web.json_response([])


async def _watchlist(request: web.Request) -> web.Response:
    # Поки немає операції додавання стеження, список завжди порожній.
    return web.json_response([])


@web.middleware
async def _require_database(request: web.Request, handler):
    if request.path not in {"/health", "/api/chains"} and not await request.app[DATABASE].check_ready():
        return web.json_response({"error": "database_unavailable"}, status=503)
    return await handler(request)


def create_app(
    database_url: str, *, schema: str = "price_radar", clock: Clock | None = None,
    migrations: Path = MIGRATIONS,
) -> web.Application:
    app = web.Application(middlewares=[_require_database])
    app[DATABASE] = Database(database_url, clock or Clock(), schema=schema, migrations=migrations)
    app.cleanup_ctx.append(_database_context)
    app.add_routes([
        web.get("/health", _health),
        web.get("/api/chains", _chains),
        web.get("/api/watchlist", _watchlist),
    ])
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("PRICE_RADAR_LOG_LEVEL", "info").upper())
    app = create_app(os.environ.get("PRICE_RADAR_DATABASE_URL", ""))
    # Порт не опублікований Supervisor; access log не зберігає запити з даними користувача.
    web.run_app(app, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
