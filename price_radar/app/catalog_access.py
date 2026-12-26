"""Ідентичність лише за ingress; роль адміністратора підтверджує Core для кожної дії."""

import json
import re

from aiohttp import ClientError, web

from .http import Transport

_ACCESS = "http://supervisor/core/api/price_radar/catalog/access"


def _ingress_owner(request: web.Request) -> str:
    # Викликати лише за middleware, що перевірив адресу Supervisor на сокеті.
    owners = request.headers.getall("X-Remote-User-Id", [])
    if len(owners) != 1 or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", owners[0]):
        raise web.HTTPForbidden()
    return owners[0]


class CatalogAccess:
    def __init__(self, transport: Transport, supervisor_token: str) -> None:
        self._transport = transport
        self._token = supervisor_token

    async def require(self, request: web.Request, *, admin: bool = False) -> str:
        owner = _ingress_owner(request)
        if not self._token:
            raise web.HTTPForbidden()
        try:
            response = await self._transport.request(
                "POST", _ACCESS, data=json.dumps({"user_id": owner, "scope": "admin" if admin else "profile"}),
                headers={"Authorization": f"Bearer {self._token}", "Content-Type": "application/json"},
            )
        except (ClientError, OSError, TimeoutError):
            raise web.HTTPForbidden() from None
        if response.status != 204:
            raise web.HTTPForbidden()
        return owner
