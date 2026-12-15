"""Проксі медіа add-on'а через автентифікацію та підписи HA."""

from urllib.parse import quote

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .client import AddonError
from .const import DOMAIN

MEDIA = {
    "image": ("/api/image/{}", "image/jpeg"),
    "chart": ("/api/chart/{}.png", "image/png"),
    "card": ("/api/deals/{}/card.png", "image/png"),
}


class MediaView(HomeAssistantView):
    url = "/api/price_radar/media/{kind}/{ref}"
    name = "api:price_radar:media"
    requires_auth = True

    def __init__(self, hass: HomeAssistant) -> None:
        self._hass = hass

    async def get(self, request: web.Request, kind: str, ref: str) -> web.Response:
        if kind not in MEDIA or ref in {".", ".."} or "/" in ref or "\\" in ref:
            raise web.HTTPNotFound
        entries = self._hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise web.HTTPNotFound
        template, content_type = MEDIA[kind]
        params = None
        if kind == "chart":
            params = {key: request.query[key] for key in ("store_id", "days") if key in request.query}
        try:
            status, body = await entries[0].runtime_data.client.async_media(
                template.format(quote(ref, safe=":")), content_type, params=params,
            )
        except AddonError as error:
            raise web.HTTPBadGateway from error
        if status != 200:
            return web.Response(status=status)
        return web.Response(body=body, content_type=content_type, headers={"Cache-Control": "private, max-age=3600"})
