"""Керування цілями, налаштування й джерело чернетки за ingress."""

import json
from uuid import UUID

from aiohttp import web

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .price_targets import PRICE_TARGETS_KEY, PriceTargetsApi, _reply, _unique_object
from .settings import SCHEMA_VERSION, InvalidSettings


def add_target_routes(app: web.Application, database: Database, discovery: Discovery, clock: Clock) -> None:
    api = PriceTargetsApi(database)
    path = "/api/price-targets"

    async def targets(request: web.Request) -> web.Response:
        if request.query:
            return _reply({"error": "invalid_projection"}, 400)
        return await api.get(request)

    async def mutate(request: web.Request) -> web.Response:
        if request.method != "DELETE" and request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType()
        return await api.mutate(request)

    async def choices(_: web.Request) -> web.Response:
        return _reply(await database.price_target_choices())

    async def settings(request: web.Request) -> web.Response:
        if request.method == "POST":
            if request.content_type != "application/json":
                raise web.HTTPUnsupportedMediaType()
            try:
                body = await request.json(loads=lambda data: json.loads(data, object_pairs_hook=_unique_object))
            except (ValueError, RecursionError, LookupError):
                return _reply({"error": "invalid_json"}, 400)
            if (not isinstance(body, dict) or body.keys() != {"enabled", "revision"}
                    or type(body["enabled"]) is not bool or type(body["revision"]) is not int):
                return _reply({"error": "invalid_settings"}, 400)
            try:
                await discovery.update({"policy": {"schema_version": SCHEMA_VERSION, "revision": body["revision"],
                                                   "values": {PRICE_TARGETS_KEY: body["enabled"]}}})
            except InvalidSettings as exc:
                return _reply({"error": str(exc)}, exc.status)
        current = await discovery.effective_settings()
        return _reply({"enabled": current["global"][PRICE_TARGETS_KEY]["value"], "revision": current["revision"]})

    async def draft(request: web.Request) -> web.Response:
        try:
            plan_id = UUID(request.match_info["plan_id"])
        except ValueError:
            draft_items = None
        else:
            draft_items = await database.target_plan_draft(plan_id, clock.now())
        if draft_items is None:
            return _reply({"error": "plan_unavailable"}, 404)
        if not draft_items:
            return _reply({"error": "plan_has_no_draft"}, 404)
        return _reply({"items": draft_items})

    app.add_routes([
        web.get(path, targets), web.post(path, mutate),
        web.get(f"{path}/context", choices), web.get(f"{path}/settings", settings),
        web.post(f"{path}/settings", settings), web.get(f"{path}/draft/{{plan_id}}", draft),
        web.put(f"{path}/{{id}}", mutate), web.delete(f"{path}/{{id}}", mutate),
    ])
