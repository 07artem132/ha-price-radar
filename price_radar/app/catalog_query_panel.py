"""Панельний v1: тільки ingress middleware може допустити довірений ID."""

from collections.abc import Callable

from aiohttp import web

from .catalog import query_http
from .catalog.query_reader import CatalogQueries
from .catalog_access import CatalogAccess
from .product_photos import ProductPhotos
from .settings import InvalidSettings


def register(app: web.Application, reader: CatalogQueries, access: CatalogAccess | None, *,
             check_ingress: Callable[[web.Request], None], photos: ProductPhotos | None = None) -> None:
    async def query(request: web.Request) -> web.Response:
        check_ingress(request)
        owner = None
        try:
            if 'X-Remote-User-Id' in request.headers or 'X-Price-Radar-Personal' in request.headers:
                if access is None:
                    raise web.HTTPForbidden()
                owner = await access.require(request)
            page = await query_http.read(request, reader, owner=owner)
        except web.HTTPForbidden:
            return web.json_response({'error': 'catalog_access_denied'}, status=403, headers=query_http.HEADERS)
        except InvalidSettings as exc:
            return query_http.error(exc)
        if photos is not None:
            photos.decorate_catalog(page['items'])
        return web.json_response(page, headers=query_http.HEADERS)

    app.router.add_post('/products/catalog/query', query)
