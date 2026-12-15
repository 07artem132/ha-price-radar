"""Внутрішній HTTP API Цінового радара."""

import asyncio
import logging
import os
from contextlib import suppress
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

from .browser import BrowserEngine, BrowserTransport
from .clock import Clock
from .db import MIGRATIONS, Database, DatabaseUnavailable, PostgresPauseStore
from .discovery import Discovery, InvalidSettings
from .http import AiohttpTransport, HttpClient, Transport
from .providers import create_registry

API_VERSION = 1
PORT = 8097
DATABASE = web.AppKey("database", Database)
DISCOVERY = web.AppKey("discovery", Discovery)
BROWSER = web.AppKey("browser", BrowserTransport)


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
    pauses, browser_hosts = {}, {}
    if await database.check_ready():
        with suppress(DatabaseUnavailable):
            pauses = await database.active_host_pauses()
            browser_hosts = await database.browser_hosts()
    browser = request.app.get(BROWSER)
    return web.json_response({
        "api_version": API_VERSION,
        "database": database.state,
        "schema_version": database.schema_version,
        "providers": request.app[DISCOVERY].errors,
        "host_pauses": {host: {"until": pause.until.isoformat(), "step": pause.step}
                        for host, pause in pauses.items()},
        "hosts": {host: {"transport": "browser", "until": until.isoformat()}
                  for host, until in browser_hosts.items()},
        "browser": browser.engine.as_dict() if browser is not None else {"state": "disabled"},
    })


async def _chains(request: web.Request) -> web.Response:
    return web.json_response([{"id": chain.id, "name": chain.name}
                              for chain in request.app[DISCOVERY].registry.values()])


async def _settings(request: web.Request) -> web.Response:
    try:
        update = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    try:
        return web.json_response(await request.app[DISCOVERY].update(update))
    except InvalidSettings as exc:
        return web.json_response({"error": str(exc)}, status=400)


async def _stores(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    chain = request.query.get("chain") or None
    if chain is not None and chain not in discovery.registry:
        return web.json_response({"error": "invalid_chain"}, status=400)
    return web.json_response(await discovery.stores(chain, all_stores=request.query.get("all") == "true"))


async def _watchlist(request: web.Request) -> web.Response:
    # Поки немає операції додавання стеження, список завжди порожній.
    return web.json_response([])


@web.middleware
async def _require_database(request: web.Request, handler):
    if request.path not in {"/health", "/api/chains"} and not await request.app[DATABASE].check_ready():
        return web.json_response({"error": "database_unavailable"}, status=503)
    try:
        return await handler(request)
    except DatabaseUnavailable:
        return web.json_response({"error": "database_unavailable"}, status=503)


def create_app(
    database_url: str, *, schema: str = "price_radar", clock: Clock | None = None,
    migrations: Path = MIGRATIONS, transport: Transport | None = None, browser: BrowserTransport | None = None,
    browser_fallback: bool = True, data_dir: Path = Path("/data"), abkit_host: Path | None = None,
) -> web.Application:
    app = web.Application(middlewares=[_require_database])
    clock = clock or Clock()
    database = app[DATABASE] = Database(database_url, clock, schema=schema, migrations=migrations)

    def configure(app: web.Application, transport: Transport, browser: BrowserTransport | None) -> None:
        if browser is not None:
            app[BROWSER] = browser
        http = HttpClient(transport, clock, PostgresPauseStore(database), browser=browser)
        app[DISCOVERY] = Discovery(database, clock, create_registry(http, clock))

    if transport is not None:
        configure(app, transport, browser)
    else:
        async def _transport_context(app: web.Application):
            async with ClientSession(timeout=ClientTimeout(total=10)) as session:
                engine_browser = browser
                if engine_browser is None and browser_fallback:
                    engine = BrowserEngine(data_dir / "abkit", session, host=abkit_host)
                    engine_browser = BrowserTransport(engine, data_dir / "abkit-profile")
                configure(app, AiohttpTransport(session), engine_browser)
                try:
                    yield
                finally:
                    if engine_browser is not None:
                        await engine_browser.aclose()

        app.cleanup_ctx.append(_transport_context)
    app.cleanup_ctx.append(_database_context)
    app.add_routes([
        web.get("/health", _health),
        web.get("/api/chains", _chains),
        web.post("/api/settings", _settings),
        web.get("/api/stores", _stores),
        web.get("/api/watchlist", _watchlist),
    ])
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("PRICE_RADAR_LOG_LEVEL", "info").upper())
    host = os.environ.get("PRICE_RADAR_ABKIT_HOST")
    app = create_app(
        os.environ.get("PRICE_RADAR_DATABASE_URL", ""),
        browser_fallback=os.environ.get("PRICE_RADAR_BROWSER_FALLBACK", "true") != "false",
        abkit_host=Path(host) if host else None,
    )
    # Порт не опублікований Supervisor; access log не зберігає запити з даними користувача.
    web.run_app(app, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
