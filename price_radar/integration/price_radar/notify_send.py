"""Текстове подання пропозиції й доставка через дії HA."""

import logging
import re
from urllib.parse import quote, urlsplit

import voluptuous as vol
from aiohttp import ClientError
from homeassistant.components.notify.legacy import NOTIFY_SERVICES
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import PRICE_LABEL

_LOGGER = logging.getLogger(__name__)
_STYLED = re.compile(r"([\\*~\[\]|`])")
_MARKDOWN = re.compile(r"([\\*~\[\]|`_<>#!])")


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


async def async_notify(hass: HomeAssistant, target: str, deals: list[dict]) -> None:
    data = {}
    entity_target = None
    styled = False
    if hass.states.get(target):
        service = "send_message"
        entity_target = {"entity_id": target}
    else:
        service = target.removeprefix("notify.")
        registered = hass.services.async_services_for_domain("notify").get(service)
        signal = hass.data.get(NOTIFY_SERVICES, {}).get("signal_messenger", ())
        if registered and getattr(registered.job.target, "__self__", None) in signal:
            styled = True
            data["data"] = {"text_mode": "styled"}
    data["message"] = "\n\n".join(render(deal, styled=styled) for deal in deals)
    try:
        await hass.services.async_call("notify", service, data, blocking=True, target=entity_target)
    except (HomeAssistantError, vol.Invalid, OSError, ClientError) as error:
        _LOGGER.warning("Не вдалося надіслати повідомлення до %s: %s", target, type(error).__name__)
