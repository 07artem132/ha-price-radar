"""Проксі медіа add-on'а через автентифікацію та підписи HA."""

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .client import AddonError
from .const import DOMAIN, LEGACY_HISTORY_DAYS, LEGACY_MAX_HISTORY_DAYS
from .media import ADDON_MEDIA, MEDIA_ROOT, addon_media_request


class MediaView(HomeAssistantView):
    url = MEDIA_ROOT + "/{kind}/{ref}"
    name = "api:price_radar:media"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request, kind: str, ref: str) -> web.Response:
        if kind not in ADDON_MEDIA or ref in {".", ".."}:
            raise web.HTTPNotFound
        entries = self._hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise web.HTTPNotFound
        path, content_type = addon_media_request(kind, ref)
        params = None
        if kind == "chart":
            params = {key: request.query[key] for key in ("store_id", "days") if key in request.query}
        client = entries[0].runtime_data.client
        try:
            status, body = await client.async_media(path, content_type, params=params)
            if status == 400 and params is not None:
                days = params.get("days", "")
                if (len(days) == 3 and days.isdecimal()
                        and LEGACY_HISTORY_DAYS < int(days) <= LEGACY_MAX_HISTORY_DAYS):
                    params["days"] = str(LEGACY_HISTORY_DAYS)
                    status, body = await client.async_media(path, content_type, params=params)
        except AddonError as error:
            raise web.HTTPBadGateway from error
        headers = {"Cache-Control": "private, no-store"} if kind == "chart" else {}
        if status != 200:
            return web.Response(status=status, headers=headers)
        if kind != "chart":
            headers["Cache-Control"] = "private, max-age=3600"
        return web.Response(body=body, content_type=content_type, headers=headers)
