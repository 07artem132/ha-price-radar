"""Внутрішній 8097: без довіреного власника навіть із заголовком HA."""

from aiohttp import web

from .catalog import query_http
from .catalog.query_reader import CatalogQueries
from .settings import InvalidSettings


def register(app: web.Application, reader: CatalogQueries) -> None:
    async def query(request: web.Request) -> web.Response:
        try:
            page = await query_http.read(request, reader)
        except InvalidSettings as exc:
            return query_http.error(exc)
        return web.json_response(page, headers=query_http.HEADERS)

    app.router.add_post('/api/catalog/query', query)
