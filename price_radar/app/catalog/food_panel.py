"""Адаптер панелі ingress для уточнень D8. Сервісний порт не реєструє ці маршрути."""

import re
from collections.abc import Callable
from decimal import Decimal
from typing import TYPE_CHECKING

from aiohttp import web

from ..catalog_contracts import label
from .food_store import FoodError, _json, confirm_food_feature, read_food_state, revoke_food_feature

if TYPE_CHECKING:
    from ..catalog_access import CatalogAccess
    from ..clock import Clock
    from ..db import Database


FOOD_PATH = '/products/catalog/clarifications'
_REVOKE_PATH = FOOD_PATH + '/{id}/revoke'
_CARD_HASH = re.compile(r'[0-9a-f]{64}')
_FIELD = re.compile(r'[a-z][a-z0-9_]{0,63}')
_BASE_QUERY = {'product_key', 'card_hash'}
_CONFIRM = _BASE_QUERY | {'registry_version', 'revision', 'field', 'state', 'value', 'raw', 'locator', 'reason'}
_REVOKE = {'registry_version', 'revision', 'reason'}


def is_food_path(path: str) -> bool:
    if path == FOOD_PATH:
        return True
    rest = path.removeprefix(FOOD_PATH + '/')
    return rest != path and rest.count('/') == 1 and rest.endswith('/revoke')


def _counter(value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or not minimum <= value < 2**63 - 1:
        raise FoodError('invalid_food_request')
    return value


def _query_counter(raw: str, *, minimum: int = 0) -> int:
    if not (0 < len(raw) <= 19 and raw.isascii() and raw.isdigit()):
        raise FoodError('invalid_food_request')
    return _counter(int(raw), minimum=minimum)


def _card(data) -> tuple[str, str]:
    product_key, card_hash = data['product_key'], data['card_hash']
    if not label(product_key, 512) or not isinstance(card_hash, str) or _CARD_HASH.fullmatch(card_hash) is None:
        raise FoodError('invalid_food_request')
    return product_key, card_hash


def _response(data: dict, *, status: int = 200) -> web.Response:
    return web.json_response(data, dumps=_json, status=status, headers={'Cache-Control': 'no-store'})


def food_routes(database: 'Database', access: 'CatalogAccess | None', clock: 'Clock | None', *,
                loads: Callable, check_ingress: Callable[[web.Request], None]) -> tuple[web.RouteDef, ...]:
    """Підключати лише до застосунку з перевіркою ingress peer та CSRF (0.3)."""
    async def require_admin(request: web.Request) -> str:
        if access is None:
            raise web.HTTPForbidden()
        return await access.require(request, admin=True)

    async def get_state(request: web.Request) -> web.Response:
        check_ingress(request)
        data = request.query
        try:
            if (len(set(data)) != len(data) or not _BASE_QUERY.issubset(data)
                    or set(data) - (_BASE_QUERY | {'registry_version', 'revision', 'details'})
                    or data.get('details', '0') not in ('0', '1')):
                raise FoodError('invalid_food_request')
            product_key, card_hash = _card(data)
            details = data.get('details') == '1'
            if details:
                await require_admin(request)
            options = {'registry_version': _query_counter(data['registry_version'], minimum=1)} if 'registry_version' in data else {}
            if 'revision' in data:
                options['revision'] = _query_counter(data['revision'])
            async with database.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
                result = await read_food_state(conn, product_key, card_hash, include_evidence=details, **options)
            return _response(result)
        except FoodError as error:
            return _response({'code': error.code}, status=error.status)

    async def command(request: web.Request) -> web.Response:
        check_ingress(request)
        owner = await require_admin(request)
        if clock is None:
            raise web.HTTPServiceUnavailable()
        if request.content_type != 'application/json':
            raise web.HTTPUnsupportedMediaType()
        try:
            if request.query:
                raise FoodError('invalid_food_request')
            try:
                data = await request.json(loads=lambda raw: loads(raw, parse_float=Decimal))
            except (ValueError, RecursionError, LookupError):
                raise FoodError('invalid_food_request') from None
            revoke_id = request.match_info.get('id')
            if not isinstance(data, dict) or data.keys() != (_REVOKE if revoke_id is not None else _CONFIRM):
                raise FoodError('invalid_food_request')
            registry_version = _counter(data['registry_version'], minimum=1)
            revision = _counter(data['revision'])
            async with database.acquire() as conn, conn.transaction():
                if revoke_id is not None:
                    await revoke_food_feature(conn, _query_counter(revoke_id, minimum=1), registry_version=registry_version,
                                              revision=revision, reason=data['reason'], owner=owner, now=clock.now())
                    return _response({'revision': revision + 1})
                product_key, card_hash = _card(data)
                if not isinstance(data['field'], str) or _FIELD.fullmatch(data['field']) is None:
                    raise FoodError('invalid_food_request')
                clarification_id = await confirm_food_feature(
                    conn, product_key=product_key, card_hash=card_hash, registry_version=registry_version, revision=revision,
                    field=data['field'], state=data['state'], value=data['value'], raw=data['raw'], locator=data['locator'],
                    reason=data['reason'], owner=owner, now=clock.now(),
                )
                return _response({'clarification_id': clarification_id, 'revision': revision + 1}, status=201)
        except FoodError as error:
            return _response({'code': error.code}, status=error.status)

    return web.get(FOOD_PATH, get_state), web.post(FOOD_PATH, command), web.post(_REVOKE_PATH, command)
