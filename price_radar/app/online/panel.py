"""Локальний JSON-контракт онлайн-вибірки; запис не запускає мережевих запитів."""

import json
from functools import partial

from aiohttp import web

from ..catalog_access import CatalogAccess
from ..product_photos import ProductPhotos
from ..settings import InvalidSettings
from .history_http import online_history
from .service import OnlineService

PUBLIC_ONLINE_PATH = "/products/catalog/online"
SELECTION_PATH = PUBLIC_ONLINE_PATH + "/selection"
HISTORY_PATH = PUBLIC_ONLINE_PATH + "/history"


def _unique_fields(pairs: list[tuple[str, object]]) -> dict:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate_json_fields")
    return fields


_load = partial(json.loads, object_pairs_hook=_unique_fields)


def _json(value: dict, *, status: int = 200) -> web.Response:
    return web.json_response(value, status=status, headers={"Cache-Control": "no-store"})


def add_online_routes(app: web.Application, service: OnlineService, access: CatalogAccess | None,
                      photos: ProductPhotos | None) -> None:
    async def selection(request: web.Request) -> web.Response:
        if access is None:
            raise web.HTTPForbidden()
        await access.require(request, admin=True)
        if request.method in ("GET", "HEAD"):
            return _json(await service.selection())
        try:
            data = await request.json(loads=_load)
        except (ValueError, UnicodeError):
            return _json({"error": "invalid_json"}, status=400)
        if not isinstance(data, dict):
            return _json({"error": "invalid_online_selection"}, status=400)
        try:
            return _json(await service.save_selection(data))
        except InvalidSettings as exc:
            return _json({"error": str(exc)}, status=exc.status)

    async def offers(request: web.Request) -> web.Response:
        query = request.query
        if set(query) - {"source", "after", "limit"} or len(query) != len(set(query)):
            return _json({"error": "invalid_online_query"}, status=400)
        try:
            result = await service.read(source=query.get("source"), after=query.get("after", ""),
                                        limit=int(query.get("limit", "50")))
            if photos is not None:
                photos.decorate_online(result["offers"])
            else:
                for row in result["offers"]:
                    row.pop("image", None)
            return _json(result)
        except InvalidSettings as exc:
            return _json({"error": str(exc)}, status=exc.status)
        except ValueError:
            return _json({"error": "invalid_online_query"}, status=400)

    app.add_routes([web.get(PUBLIC_ONLINE_PATH, offers),
                    web.get(HISTORY_PATH, partial(online_history, service=service)),
                    web.get(SELECTION_PATH, selection), web.put(SELECTION_PATH, selection)])
