"""Внутрішній HTTP API Цінового радара."""

import asyncio
import logging
import os
from contextlib import suppress
from dataclasses import fields
from datetime import date
from decimal import Decimal
from pathlib import Path

from aiohttp import ClientSession, ClientTimeout, web

from .browser import BrowserEngine, BrowserTransport
from .clock import Clock
from .db import HISTORY_DAYS, MIGRATIONS, Database, DatabaseUnavailable, PostgresPauseStore
from .discovery import Discovery, InvalidSettings
from .http import AiohttpTransport, HttpClient, Transport
from .providers import create_registry
from .providers.base import Offer, ProviderError, Store
from .scheduler import Scheduler

API_VERSION = 1
PORT = 8097
DATABASE = web.AppKey("database", Database)
DISCOVERY = web.AppKey("discovery", Discovery)
SCHEDULER = web.AppKey("scheduler", Scheduler)
CLOCK = web.AppKey("clock", Clock)
BROWSER = web.AppKey("browser", BrowserTransport)


async def _database_context(app: web.Application):
    task = asyncio.create_task(app[DATABASE].run())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def _scheduler_context(app: web.Application):
    scheduler = app[SCHEDULER]
    task = asyncio.create_task(scheduler.run())
    try:
        yield
    finally:
        task.cancel()
        try:
            with suppress(asyncio.CancelledError):
                await task
        finally:
            await scheduler.close()


def _json_value(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, date):
        return value.isoformat()
    return value


def _json_fields(payload: dict) -> dict:
    return {key: _json_value(value) for key, value in payload.items()}


def _offer_payload(offer: Offer) -> dict:
    payload = {field.name: _json_value(getattr(offer, field.name)) for field in fields(offer)}
    payload.update(product_key=offer.product_key, last_seen=payload["seen_at"])
    return payload


async def _health(request: web.Request) -> web.Response:
    database = request.app[DATABASE]
    pauses, browser_hosts = {}, {}
    last_scan = None
    if await database.check_ready():
        with suppress(DatabaseUnavailable):
            pauses = await database.active_host_pauses()
            browser_hosts = await database.browser_hosts()
            last_scan = await database.last_scan()
    browser = request.app.get(BROWSER)
    return web.json_response({
        "api_version": API_VERSION,
        "database": database.state,
        "schema_version": database.schema_version,
        "last_scan": last_scan,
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
        result, first = await request.app[DISCOVERY].update(update)
    except InvalidSettings as exc:
        return web.json_response({"error": str(exc)}, status=400)
    if first:
        await request.app[SCHEDULER].start()
    return web.json_response(result)


async def _stores(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    chain = request.query.get("chain") or None
    if chain is not None and chain not in discovery.registry:
        return web.json_response({"error": "invalid_chain"}, status=400)
    return web.json_response(await discovery.stores(chain, all_stores=request.query.get("all") == "true"))


async def _search(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    query = request.query.get("q", "").strip()
    if not query:
        return web.json_response({"error": "invalid_query"}, status=400)
    chain = request.query.get("chain")
    if chain is not None and chain not in discovery.registry:
        return web.json_response({"error": "invalid_chain"}, status=400)

    errors = {}

    async def search_store(store: Store) -> list[Offer]:
        try:
            found = await discovery.registry[store.chain].provider.search(store, query, 20)
        except ProviderError as exc:
            discovery.record_provider_result(store.chain, exc)
            errors[store.chain] = exc.as_dict()
            return []
        discovery.record_provider_result(store.chain, None)
        return found

    stores = await discovery.selected_stores()
    groups = await asyncio.gather(*(search_store(store) for store in stores if chain is None or store.chain == chain))
    offers = [offer for group in groups for offer in group]
    await request.app[DATABASE].remember_products(offers)
    return web.json_response({"offers": [_offer_payload(offer) for offer in offers], "errors": errors})


async def _watchlist(request: web.Request) -> web.Response:
    discovery = request.app[DISCOVERY]
    rows = await request.app[DATABASE].watchlist(await discovery.enabled_chains())
    result = []
    for watch, best in rows:
        if best is not None:
            best = _json_fields(best)
            best["price_scope"] = discovery.registry[best["chain"]].price_scope
            best["last_seen"] = best["seen_at"]
        result.append({**watch, "best": best})
    return web.json_response(result)


async def _add_watch(request: web.Request) -> web.Response:
    try:
        data = await request.json()
    except ValueError:
        return web.json_response({"error": "invalid_json"}, status=400)
    if (not isinstance(data, dict) or data.get("kind", "product") != "product"
            or not isinstance(data.get("product_key"), str) or not data["product_key"]):
        return web.json_response({"error": "invalid_watch"}, status=400)
    watch = await request.app[DATABASE].add_product_watch(data["product_key"], request.app[CLOCK].now())
    if watch is None:
        return web.json_response({"error": "product_not_found"}, status=404)
    return web.json_response(watch)


async def _delete_watch(request: web.Request) -> web.Response:
    try:
        watch_id = int(request.match_info["id"])
    except ValueError:
        return web.json_response({"error": "invalid_watch_id"}, status=400)
    if not 0 < watch_id < 2**63:
        return web.json_response({"error": "invalid_watch_id"}, status=400)
    if not await request.app[DATABASE].dismiss_watch(watch_id):
        return web.json_response({"error": "watch_not_found"}, status=404)
    return web.Response(status=204)


async def _history(request: web.Request) -> web.Response:
    product_key = request.query.get("product_key", "")
    chain, _, ref = product_key.partition(":")
    discovery = request.app[DISCOVERY]
    if not ref or chain not in discovery.registry:
        return web.json_response({"error": "invalid_product_key"}, status=400)
    try:
        days = int(request.query.get("days", HISTORY_DAYS))
    except ValueError:
        days = 0
    if not 1 <= days <= HISTORY_DAYS:
        return web.json_response({"error": "invalid_days"}, status=400)
    database = request.app[DATABASE]
    price_scope = discovery.registry[chain].price_scope
    scope_id = "*" if price_scope == "chain" else request.query.get("store_id")
    if scope_id is None:
        selection = (await database.store_selections()).get(chain)
        if selection is None:
            return web.json_response({"error": "store_not_selected"}, status=404)
        scope_id = selection.store_id
    points = await database.history(product_key, scope_id, request.app[CLOCK].today(), days)
    return web.json_response({"product_key": product_key, "price_scope": price_scope, "scope_id": scope_id,
                              "points": [_json_fields(point) for point in points]})


async def _scan(request: web.Request) -> web.Response:
    return web.json_response({"started": await request.app[SCHEDULER].start()})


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
    scan_times: tuple[str, ...] = (),
) -> web.Application:
    app = web.Application(middlewares=[_require_database])
    clock = app[CLOCK] = clock or Clock()
    database = app[DATABASE] = Database(database_url, clock, schema=schema, migrations=migrations)

    def configure(app: web.Application, transport: Transport, browser: BrowserTransport | None) -> None:
        if browser is not None:
            app[BROWSER] = browser
        http = HttpClient(transport, clock, PostgresPauseStore(database), browser=browser)
        discovery = app[DISCOVERY] = Discovery(database, clock, create_registry(http, clock))
        app[SCHEDULER] = Scheduler(database, discovery, clock, scan_times)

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
    app.cleanup_ctx.append(_scheduler_context)
    app.add_routes([
        web.get("/health", _health),
        web.get("/api/chains", _chains),
        web.post("/api/settings", _settings),
        web.get("/api/stores", _stores),
        web.get("/api/search", _search),
        web.get("/api/watchlist", _watchlist),
        web.post("/api/watchlist", _add_watch),
        web.delete("/api/watchlist/{id}", _delete_watch),
        web.get("/api/history", _history),
        web.post("/api/scan", _scan),
    ])
    return app


def main() -> None:
    logging.basicConfig(level=os.environ.get("PRICE_RADAR_LOG_LEVEL", "info").upper())
    host = os.environ.get("PRICE_RADAR_ABKIT_HOST")
    app = create_app(
        os.environ.get("PRICE_RADAR_DATABASE_URL", ""),
        browser_fallback=os.environ.get("PRICE_RADAR_BROWSER_FALLBACK", "true") != "false",
        abkit_host=Path(host) if host else None,
        scan_times=tuple(os.environ.get("PRICE_RADAR_SCAN_TIMES", "").split()),
    )
    # Порт не опублікований Supervisor; access log не зберігає запити з даними користувача.
    web.run_app(app, port=PORT, access_log=None)


if __name__ == "__main__":
    main()
