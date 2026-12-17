"""Перегляд і рішення щодо фасувань через чинний ingress."""

import re

from aiohttp import web

from .db import Database
from .package_history import checked_gtin

_PATH = "/api/packages"
_HEADERS = {"Cache-Control": "no-store"}


def add_package_routes(app: web.Application, database: Database) -> None:
    async def watches(_: web.Request) -> web.Response:
        enabled = await database.package_history_enabled()
        return web.json_response({"enabled": enabled, "watches": await database.package_watches() if enabled else []},
                                 headers=_HEADERS)

    async def selected(key: str, scope: str) -> bool:
        return any(s["id"] == scope for row in await database.package_watches(key) for s in row["scopes"])

    async def details(request: web.Request) -> web.Response:
        if not await database.package_history_enabled():
            return web.json_response({"enabled": False}, status=403, headers=_HEADERS)
        key, scope = request.query.get("product_key", ""), request.query.get("scope_id", "")
        if not await selected(key, scope):
            return web.json_response({"error": "package_scope_not_found"}, status=404, headers=_HEADERS)
        result = await database.package_details(key, scope)
        if result is None:
            return web.json_response({"enabled": False}, status=403, headers=_HEADERS)
        return web.json_response(result, headers=_HEADERS)

    async def decide(request: web.Request) -> web.Response:
        if not await database.package_history_enabled():
            return web.json_response({"enabled": False}, status=403, headers=_HEADERS)
        if request.content_type != "application/json":
            return web.json_response({"error": "invalid_package_decision"}, status=415, headers=_HEADERS)
        fields = ("product_key", "scope_id", "before_gtin", "after_gtin", "evidence", "decision")
        try:
            data = await request.json()
            if not isinstance(data, dict) or data.keys() != set(fields) or any(type(data[k]) is not str for k in fields):
                raise ValueError
            key, scope, before, after, evidence, choice = (data[k] for k in fields)
            if (not before or not after or before == after or checked_gtin(before) != before or checked_gtin(after) != after
                    or re.fullmatch(r"[0-9a-f]{64}", evidence) is None or choice not in ("confirmed", "rejected")):
                raise ValueError
        except (ValueError, RecursionError, LookupError):
            return web.json_response({"error": "invalid_package_decision"}, status=400, headers=_HEADERS)
        if not await selected(key, scope):
            return web.json_response({"error": "package_scope_not_found"}, status=404, headers=_HEADERS)
        if not await database.decide_package_pair(key, scope, before, after, evidence, choice):
            return web.json_response({"error": "package_evidence_changed"}, status=409, headers=_HEADERS)
        return web.Response(status=204, headers=_HEADERS)

    app.add_routes([web.get(_PATH, watches), web.get(f"{_PATH}/history", details), web.post(f"{_PATH}/decision", decide)])
