"""Адміністративні маршрути ingress. Не передаємо номери, назви акаунтів і сирі рядки чеків."""

from collections.abc import Awaitable, Callable

from aiohttp import web

from .accounts.sync import AccountSync
from .clock import Clock
from .db import Database
from .http import HttpClient
from .receipt_history import receipt_history
from .receipt_import import ReceiptImportError, import_receipt


def add_receipt_routes(app: web.Application, database: Database, clock: Clock, http: HttpClient,
                       sync: AccountSync, *, check_ingress: Callable[[web.Request], None],
                       read_body: Callable[[web.Request], Awaitable[dict]]) -> None:
    async def history(request: web.Request) -> web.Response:
        check_ingress(request)
        offset = request.query.get("offset", "0")
        if ((request.query and list(request.query.items()) != [("offset", offset)]) or len(offset) > 18
                or not offset.isascii() or not offset.isdecimal()):
            raise web.HTTPBadRequest()
        accounts = await sync.receipt_accounts()
        result = await receipt_history(database, clock.today(), offset=int(offset))
        result["accounts"] = accounts
        return web.json_response(result)

    async def ingest(request: web.Request) -> web.Response:
        check_ingress(request)
        data = await read_body(request)
        try:
            result = await import_receipt(database, http, data)
        except ReceiptImportError as exc:
            return web.json_response({"error": str(exc), "unparsed": len(exc.unparsed)}, status=exc.status)
        return web.json_response({"duplicate": result.duplicate, "item_count": len(result.items),
                                  "unparsed": len(result.unparsed)})

    async def start(request: web.Request) -> web.Response:
        check_ingress(request)
        if await read_body(request):
            raise web.HTTPBadRequest()
        code, status = await sync.start_manual(request.match_info["chain"])
        return web.json_response({"status" if status == 202 else "error": code}, status=status)

    async def progress(request: web.Request) -> web.Response:
        check_ingress(request)
        return web.json_response({"accounts": await sync.receipt_accounts()})

    app.add_routes([
        web.get("/api/receipts", history),
        web.post("/api/receipts", ingest),
        web.get("/api/receipts/sync-status", progress),
        web.post("/api/accounts/{chain}/sync", start),
    ])
