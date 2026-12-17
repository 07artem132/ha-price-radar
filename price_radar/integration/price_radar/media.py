"""Шляхи до медіа й підписи для сповіщень та асистента."""

from datetime import timedelta
from typing import Literal
from urllib.parse import quote, urlencode

from homeassistant.components.http.auth import SIGN_QUERY_PARAM, async_sign_path
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.network import get_url

MEDIA_ROOT = "/api/price_radar/media"
ADDON_MEDIA = {
    "image": ("/api/image/{}", "image/jpeg"),
    "chart": ("/api/chart/{}.png", "image/png"),
    "card": ("/api/deals/{}/card.png", "image/png"),
}


def addon_media_request(kind: str, ref: str) -> tuple[str, str]:
    template, content_type = ADDON_MEDIA[kind]
    return template.format(quote(ref, safe="")), content_type


def chart_path(product_key: str, store_id: str | None = None, *, days: int | Literal["all"] | None = None) -> str:
    path = f"{MEDIA_ROOT}/chart/{quote(product_key, safe='')}"
    query = {}
    if store_id is not None:
        query["store_id"] = store_id
    if days is not None:
        query["days"] = days
    return f"{path}?{urlencode(query)}" if query else path


def card_path(deal_id: str) -> str:
    return f"{MEDIA_ROOT}/card/{quote(deal_id, safe='')}"


@callback
def async_sign_media_path(hass: HomeAssistant, path: str, lifetime: timedelta) -> str:
    # HA повертає декодовані шлях і запит. Беремо лише підпис, зберігаючи екранування для URL і Markdown.
    signed = async_sign_path(hass, path, lifetime)
    signature = signed.rsplit(f"{SIGN_QUERY_PARAM}=", 1)[1]
    separator = "&" if "?" in path else "?"
    return f"{path}{separator}{SIGN_QUERY_PARAM}={signature}"


@callback
def async_assistant_media_url(hass: HomeAssistant, path: str) -> str:
    """Підписати шлях до медіа на 24 години, віддаючи перевагу зовнішній адресі HA."""
    return get_url(hass, prefer_external=True) + async_sign_media_path(hass, path, timedelta(hours=24))
