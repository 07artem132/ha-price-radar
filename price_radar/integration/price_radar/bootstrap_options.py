"""Вибір і стан початкового наповнення в Home Assistant."""

from datetime import date
from zoneinfo import ZoneInfo

import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.helpers import selector, translation
from homeassistant.util import dt as dt_util

from .const import DOMAIN

PENDING = "bootstrap_pending"
STEP = "bootstrap_archive"
UNAVAILABLE = {"state": "unavailable", "reason": "preview_unavailable"}


def first_schema(submitted: dict) -> vol.Schema:
    return vol.Schema({
        vol.Required("download", default=submitted.get("download", True)): selector.BooleanSelector(),
        _since_field(submitted.get("since")): selector.DateSelector(),
    })


def options_schema(since: str | None, submitted: dict) -> vol.Schema:
    return vol.Schema({
        vol.Required("action", default=submitted.get("action", "keep")): selector.SelectSelector(
            selector.SelectSelectorConfig(options=["keep", "refresh", "stop", "resume", "start"],
                                          translation_key="bootstrap_action"),
        ),
        _since_field(submitted.get("since", since)): selector.DateSelector(),
    })


def _since_field(since: str | None) -> vol.Optional:
    return vol.Optional("since", description={"suggested_value": since} if since else None)


def valid_since(since: str | None) -> bool:
    if since is None:
        return True
    try:
        day = date.fromisoformat(since)
    except (TypeError, ValueError):
        return False
    return day.isoformat() == since and day <= dt_util.utcnow().astimezone(ZoneInfo("Europe/Kyiv")).date()


async def placeholders(hass: HomeAssistant, data: dict) -> dict[str, str]:
    labels = await translation.async_get_translations(hass, hass.config.language, "selector", [DOMAIN])
    prefix = f"component.{DOMAIN}.selector.bootstrap_value.options."

    def label(key: str) -> str:
        return labels.get(prefix + key, labels.get(prefix + "other_error", key))

    def text(value, missing="unknown") -> str:
        if value is None:
            return label(missing)
        return f"{value:,}".replace(",", " ") if type(value) is int else str(value)

    def periods(key: str) -> str:
        values = data.get(key)
        return ", ".join(values) if values else label("none" if values == [] else "unknown")

    coverage = data.get("coverage")
    if coverage:
        gaps = "; ".join(f"{gap['month']} · {gap['chain']} · {gap['source']} ({label(gap['reason'])})"
                         for gap in coverage[:5])
        coverage_text = f"{len(coverage)}: {gaps}" + ("; …" if len(coverage) > 5 else "")
    else:
        coverage_text = label("none" if coverage == [] else "unknown")
    sources = data.get("sources")
    return {
        "state": label(data.get("state", "unavailable")), "reason": label(data.get("reason") or "none"),
        "available": periods("available_periods"), "received": periods("received_periods"),
        "since": text(data.get("since"), "all"), "priority": text(data.get("priority_days", 90)),
        "traffic": text(data.get("download_bytes")), "disk": text(data.get("expanded_bytes")),
        "bytes": text(data.get("received_bytes")), "coverage": coverage_text,
        "sources": "; ".join(f"{row['attribution']} ({row['id']} · {row['level']})" for row in sources)
        if sources else label("none" if sources == [] else "unknown"),
        "accepted": text(data.get("accepted")), "excluded": text(data.get("excluded")),
        "unclassified": text(data.get("unclassified")), "revision": text(data.get("revision")),
        "applied_revision": text(data.get("applied_revision")), "released_on": text(data.get("released_on")),
    }
