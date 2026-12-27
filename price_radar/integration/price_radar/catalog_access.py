"""Публічне читання та приватний профіль HA через Supervisor ingress."""

import json
import re

from aiohttp import ClientError, ClientTimeout, web
from homeassistant.components.http import HomeAssistantView, KEY_HASS_USER
from homeassistant.components.http.const import DATA_SUPERVISOR_USER
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant

from .accounts import account_panel_url
from .client import AddonError, AddonResponseError
from .const import DOMAIN


_PRIVATE = {"Cache-Control": "no-store"}
_ADDON_PATH = re.compile(r"/app/([A-Za-z0-9_-]+)")
_INGRESS_PATH = re.compile(r"/api/hassio_ingress/([A-Za-z0-9_-]+)/?")
_QUERY_PATH = "/products/catalog/query"
_PROFILE_PATH = "/products/priorities"


def _entry(hass: HomeAssistant) -> ConfigEntry:
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            return entry
    raise web.HTTPServiceUnavailable(headers=_PRIVATE)


def _error(status: int, reason: str, panel_url: str, *, field: str | None = None) -> web.Response:
    data = {"error": reason, "panel_url": panel_url}
    if field:
        data["field"] = field
    return web.json_response(data, status=status, headers=_PRIVATE)


def _unique_object(pairs):
    output = {}
    for key, value in pairs:
        if key in output:
            raise ValueError("duplicate JSON key")
        output[key] = value
    return output


async def _body(request: web.Request) -> dict:
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(headers=_PRIVATE)
    try:
        data = await request.json(loads=lambda raw: json.loads(raw, object_pairs_hook=_unique_object))
    except (ValueError, LookupError, RecursionError):
        raise web.HTTPBadRequest(headers=_PRIVATE) from None
    if not isinstance(data, dict) or data.keys() & {"user_id", "owner", "is_admin"}:
        raise web.HTTPBadRequest(headers=_PRIVATE)
    return data


async def _personal(
    hass: HomeAssistant, request: web.Request, panel_url: str, path: str, payload: dict | None = None,
) -> web.Response:
    user = request[KEY_HASS_USER]
    if not user.is_active or user.system_generated:
        return _error(403, "personal_ingress_required", panel_url)
    addon = _ADDON_PATH.fullmatch(panel_url)
    if addon is None or "hassio" not in hass.config.top_level_components:
        return _error(503, "personal_ingress_required", panel_url)

    from homeassistant.components.hassio.const import DATA_COMPONENT
    from homeassistant.components.hassio.handler import HassioAPIError

    supervisor = hass.data.get(DATA_COMPONENT)
    if supervisor is None:
        return _error(503, "personal_ingress_required", panel_url)
    try:
        info = await supervisor.send_command(f"/addons/{addon[1]}/info", method="get")
        data = info.get("data")
        ingress_url = data.get("ingress_url") if isinstance(data, dict) else None
        ingress = _INGRESS_PATH.fullmatch(ingress_url) if isinstance(ingress_url, str) else None
        if ingress is None:
            return _error(503, "personal_ingress_required", panel_url)
        result = await supervisor.send_command("/ingress/session", payload={"user_id": user.id})
        data = result.get("data")
        session = data.get("session") if isinstance(data, dict) else None
        if not isinstance(session, str) or not session:
            return _error(503, "personal_ingress_required", panel_url)
        # Власника встановлює Supervisor, а не cookie чи заголовки клієнта.
        token = ingress[1]
        url = supervisor.base_url.with_path(f"/ingress/{token}{path}")
        async with supervisor.websession.request(
            request.method, url, json=payload, cookies={"ingress_session": session},
            headers={"X-Ingress-Path": f"/api/hassio_ingress/{token}", "X-Price-Radar-Personal": "1"},
            allow_redirects=False, timeout=ClientTimeout(total=10),
        ) as response:
            status = response.status
            if status == 204 and path == _PROFILE_PATH and request.method == "POST":
                return web.Response(status=204, headers=_PRIVATE)
            if status in (401, 403):
                return _error(403, "personal_ingress_required", panel_url)
            if status in (400, 409):
                details = await response.json() if response.content_type == "application/json" else {}
                reason, field = ((details.get("error"), details.get("field"))
                                 if isinstance(details, dict) else (None, None))
                return _error(status, reason if isinstance(reason, str) else "invalid_catalog_request", panel_url,
                              field=field if isinstance(field, str) else None)
            if status == 200:
                data = await response.json()
                if isinstance(data, dict):
                    if path == _PROFILE_PATH and request.method == "GET":
                        return web.json_response({"panel_url": panel_url, "priorities": data}, headers=_PRIVATE)
                    if path == _QUERY_PATH and type(data.get("version")) is int and data["version"] == 1:
                        return web.json_response({"panel_url": panel_url, "catalog": data}, headers=_PRIVATE)
    except (HassioAPIError, ClientError, TimeoutError, ValueError):
        pass
    return _error(503, "personal_ingress_required", panel_url)


class CatalogView(HomeAssistantView):
    url = "/api/price_radar/catalog"
    name = "api:price_radar:catalog"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = _entry(self._hass)
        panel_url = account_panel_url(entry)
        if request.query.get("projection") == "panel":
            return web.json_response({"panel_url": panel_url}, headers=_PRIVATE)
        if request.query.get("projection") == "personal":
            return _error(400, "invalid_projection", panel_url)
        # 8097 отримує лише фільтри, без облікового запису, ролі або токена браузера.
        filters = {key: request.query[key] for key in ("chain", "category", "cursor", "deal")
                   if key in request.query}
        try:
            catalog = await entry.runtime_data.client.async_catalog(filters)
        except AddonError as error:
            status = error.status if isinstance(error, AddonResponseError) else None
            if status == 400:
                raise web.HTTPBadRequest() from None
            if status == 409:
                raise web.HTTPConflict() from None
            raise web.HTTPServiceUnavailable() from None
        return web.json_response({"panel_url": panel_url, "catalog": catalog}, headers=_PRIVATE)

    async def post(self, request: web.Request) -> web.Response:
        entry = _entry(self._hass)
        panel_url = account_panel_url(entry)
        projection = request.query.getall("projection", ["public"])
        if request.query.keys() - {"projection"} or projection not in (["public"], ["personal"]):
            return _error(400, "invalid_projection", panel_url)
        data = await _body(request)
        if projection == ["personal"]:
            return await _personal(self._hass, request, panel_url, _QUERY_PATH, data)
        try:
            catalog = await entry.runtime_data.client.async_catalog_query(data)
        except AddonResponseError as error:
            if error.status in (400, 409):
                return _error(error.status, error.reason or "invalid_catalog_request", panel_url, field=error.field)
            return _error(503, "catalog_unavailable", panel_url)
        except AddonError:
            return _error(503, "catalog_unavailable", panel_url)
        return web.json_response({"panel_url": panel_url, "catalog": catalog}, headers=_PRIVATE)


class CatalogProfileView(HomeAssistantView):
    url = "/api/price_radar/catalog/profile"
    name = "api:price_radar:catalog:profile"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        if request.query:
            raise web.HTTPBadRequest(headers=_PRIVATE)
        return await _personal(self._hass, request, account_panel_url(_entry(self._hass)), _PROFILE_PATH)

    async def post(self, request: web.Request) -> web.Response:
        if request.query:
            raise web.HTTPBadRequest(headers=_PRIVATE)
        data = await _body(request)
        return await _personal(self._hass, request, account_panel_url(_entry(self._hass)), _PROFILE_PATH, data)


class CatalogAccessView(HomeAssistantView):
    url = '/api/price_radar/catalog/access'
    name = 'api:price_radar:catalog:access'
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def post(self, request: web.Request) -> web.Response:
        # Лише Core API через Supervisor: звичайні клієнти не запитують чужі ролі.
        supervisor = self._hass.data.get(DATA_SUPERVISOR_USER)
        if supervisor is None or request[KEY_HASS_USER].id != supervisor.id or not supervisor.is_active:
            raise web.HTTPForbidden()
        try:
            data = await request.json()
        except (ValueError, LookupError, RecursionError):
            raise web.HTTPBadRequest() from None
        if (not isinstance(data, dict) or data.keys() != {"user_id", "scope"}
                or not isinstance(data["user_id"], str) or not data["user_id"]
                or data["scope"] not in ("profile", "admin")):
            raise web.HTTPBadRequest()
        user = await self._hass.auth.async_get_user(data["user_id"])
        if not user or not user.is_active or user.system_generated or (data["scope"] == "admin" and not user.is_admin):
            raise web.HTTPForbidden()
        return web.Response(status=204, headers={'Cache-Control': 'no-store'})
