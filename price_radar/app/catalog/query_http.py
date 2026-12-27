"""Єдина JSON межа для query v1; власника надає лише панельний адаптер."""

import json

from aiohttp import web

from ..settings import InvalidSettings
from .query import CatalogPage, parse_query
from .query_reader import CatalogQueries

HEADERS = {'Cache-Control': 'private, no-store'}


def _object(pairs: list[tuple[str, object]]) -> dict:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError('Duplicate JSON keys')
    return value


def _constant(_: str):
    raise ValueError('Non-finite JSON number')


async def read(request: web.Request, reader: CatalogQueries, *, owner: str | None = None) -> CatalogPage:
    if request.query:
        raise InvalidSettings('unknown_catalog_parameter')
    if request.content_type != 'application/json':
        raise InvalidSettings('invalid_content_type', status=415)
    try:
        payload = await request.json(loads=lambda text: json.loads(text, object_pairs_hook=_object, parse_constant=_constant))
    except (ValueError, RecursionError, LookupError):
        raise InvalidSettings('invalid_json') from None
    if not isinstance(payload, dict):
        raise InvalidSettings('invalid_catalog_query')
    return await reader.query(parse_query(payload), owner=owner)


def error(exc: InvalidSettings) -> web.Response:
    payload = {'error': str(exc)}
    if exc.field is not None:
        payload['field'] = exc.field
    return web.json_response(payload, status=exc.status, headers=HEADERS)
