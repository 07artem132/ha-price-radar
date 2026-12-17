"""Текстове подання пропозиції й доставка через дії HA."""

import logging
import re
from base64 import b64encode
from hashlib import sha256
from urllib.parse import quote, urlsplit

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.components.notify.legacy import NOTIFY_SERVICES
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.hass_dict import HassKey

from .client import AddonClient, AddonError
from .const import DOMAIN, PRICE_LABEL
from .media import addon_media_request

_LOGGER = logging.getLogger(__name__)
_STYLED = re.compile(r"([\\*~\[\]|`])")
_MARKDOWN = re.compile(r"([\\*~\[\]|`_<>#!])")
_SIGNAL = "signal_wsrpc"
_SIGNAL_SERVICE = "send_message"
_SIGNAL_TEXT_ONLY: HassKey[bool] = HassKey(f"{DOMAIN}.signal_text_only")


def _safe_link(value: str) -> str:
    try:
        url = urlsplit(value)
        if url.scheme in {"https", "http"} and url.hostname:
            return quote(value, safe="/:?&=#%;+@,$'!-._~")
    except ValueError:
        pass
    return ""


def render(deal: dict, *, markdown: bool = False, styled: bool = False) -> str:
    escape = _MARKDOWN if markdown else _STYLED
    fragments = []
    for index, part in enumerate(deal["message_parts"]):
        style = part["style"]
        text = part["text"]
        if style == "link":
            if href := _safe_link(part["href"]):
                if markdown:
                    chain = deal.get("chain_name") or deal["offer"]["chain"]
                    label = escape.sub(r"\\\1", chain)
                    fragments.append(f"[Відкрити на сайті {label}]({href})")
                else:
                    fragments.append(href)
            continue
        if index == 0 and style == "bold" and PRICE_LABEL not in text:
            # Знімок міг лишитися від попередньої версії add-on'а.
            amount = f"{deal['offer']['price']:.2f} ₴"
            if text.endswith(f" — {amount}"):
                text = f"{text.removesuffix(amount)}{PRICE_LABEL} {amount}"
        if markdown or styled:
            text = escape.sub(r"\\\1", text)
            if style == "bold" and (content := text.strip()):
                left, right = len(text) - len(text.lstrip()), len(text.rstrip())
                text = f"{text[:left]}**{content}**{text[right:]}"
        fragments.append(text)
    return "".join(fragments).strip()


async def _async_signal(hass: HomeAssistant, client: AddonClient, target: str, deals: list[dict]) -> bool:
    if (
        hass.data.get(_SIGNAL_TEXT_ONLY)
        or not hass.services.has_service(_SIGNAL, _SIGNAL_SERVICE)
        or (entry := er.async_get(hass).async_get(target)) is None
        or entry.platform != _SIGNAL
    ):
        return False

    attachments = []
    try:
        for index, deal in enumerate(deals[:6], start=1):
            path, content_type = addon_media_request("card", deal["id"])
            status, body = await client.async_media(path, content_type, params=None)
            if status == 404:
                continue
            if status != 200:
                raise AddonError(f"HTTP {status}")
            attachments.append({
                "filename": f"deal-{index}.png",
                "content_type": content_type,
                "data": b64encode(body).decode("ascii"),
            })

    except AddonError as error:
        _LOGGER.warning("Не вдалося отримати картки для %s: %s; надсилаємо текст", target, type(error).__name__)
        return False

    data = {
        "entity_id": target,
        "message": "\n\n".join(render(deal, styled=True) for deal in deals),
        "text_mode": "styled",
        "message_id": sha256("\n".join(sorted(deal["id"] for deal in deals)).encode()).hexdigest(),
        "attachments": attachments,
    }
    try:
        await hass.services.async_call(_SIGNAL, _SIGNAL_SERVICE, data, blocking=True)
    except Exception as error:
        # ServiceNotFound є підтипом ServiceValidationError.
        if isinstance(error, (vol.Invalid, ServiceValidationError)) or (
            isinstance(error, HomeAssistantError) and error.translation_key == "attachments_unsupported"
        ):
            hass.data[_SIGNAL_TEXT_ONLY] = True
        _LOGGER.warning("Не вдалося надіслати картки до %s: %s; надсилаємо текст", target, type(error).__name__)
        return False
    return True


async def async_notify(hass: HomeAssistant, client: AddonClient, target: str, deals: list[dict]) -> None:
    entity = hass.states.get(target) is not None
    if entity and await _async_signal(hass, client, target, deals):
        return
    styled = False
    if not entity:
        service = target.removeprefix("notify.")
        registered = hass.services.async_services_for_domain("notify").get(service)
        signal = hass.data.get(NOTIFY_SERVICES, {}).get("signal_messenger", ())
        styled = bool(registered and getattr(registered.job.target, "__self__", None) in signal)
    message = "\n\n".join(render(deal, styled=styled) for deal in deals)
    await async_notify_text(hass, target, message, styled=styled)


async def async_notify_text(hass: HomeAssistant, target: str, message: str, *, styled: bool = False) -> None:
    entity_target = {"entity_id": target} if hass.states.get(target) else None
    service = "send_message" if entity_target else target.removeprefix("notify.")
    data = {"message": message}
    if styled:
        data["data"] = {"text_mode": "styled"}
    try:
        await hass.services.async_call("notify", service, data, blocking=True, target=entity_target)
    except (HomeAssistantError, vol.Invalid, OSError, ClientError) as error:
        _LOGGER.warning("Не вдалося надіслати повідомлення до %s: %s", target, type(error).__name__)
