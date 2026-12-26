"""Публічне читання для HA та підтвердження дій через ingress."""

from aiohttp import web
from homeassistant.components.http import HomeAssistantView, KEY_HASS_USER
from homeassistant.components.http.const import DATA_SUPERVISOR_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .accounts import account_panel_url
from .client import AddonError, AddonResponseError
from .const import DOMAIN


class CatalogView(HomeAssistantView):
    url = "/api/price_radar/catalog"
    name = "api:price_radar:catalog"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request) -> web.Response:
        entry = next((entry for entry in self._hass.config_entries.async_entries(DOMAIN)
                      if entry.state is ConfigEntryState.LOADED), None)
        if entry is None:
            raise web.HTTPServiceUnavailable()
        headers = {"Cache-Control": "no-store"}
        panel_url = account_panel_url(entry)
        if request.query.get("projection") == "panel":
            return web.json_response({"panel_url": panel_url}, headers=headers)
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
        return web.json_response({"panel_url": panel_url, "catalog": catalog}, headers=headers)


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
