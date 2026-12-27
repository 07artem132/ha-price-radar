"""Поля форми D5; узгодженість глобальної та мережевої політик перевіряє add-on."""

import re
from datetime import date
from math import isfinite

import voluptuous as vol
from homeassistant.helpers import selector

RETENTION = "catalog_retention_days"
WINDOW = "catalog_window"
CATALOG_CHAIN_FIELDS = (
    "catalog_enabled", "catalog_analysis_enabled", "catalog_show_enabled", WINDOW,
    "catalog_request_interval_seconds", "catalog_host_budget",
)
CATALOG_FIELDS = (*CATALOG_CHAIN_FIELDS, "catalog_zakaz_host_budget", "catalog_scan_buffer_seconds", RETENTION,
                  "catalog_compression_enabled", "catalog_compression_after_days", "catalog_publication_hours",
                  "catalog_sensor_limit", "catalog_enrichment_enabled", "catalog_enrichment_daily_budget")
_LIMITS = {
    "catalog_request_interval_seconds": (1, None, "any"),
    "catalog_host_budget": (1, None, 1),
    "catalog_zakaz_host_budget": (1, None, 1),
    "catalog_scan_buffer_seconds": (0, 86399, 1),
    RETENTION: (0, date.max.toordinal(), 1),
    "catalog_compression_after_days": (1, date.max.toordinal(), 1),
    "catalog_publication_hours": (1, 36, 1),
    "catalog_sensor_limit": (0, 20, 1),
    "catalog_enrichment_daily_budget": (0, 40, 1),
}
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_WINDOW_INPUTS = ("window_start", "window_end")


def edit_schema(key: str, current, inherit: bool, submitted: dict | None) -> vol.Schema:
    fields = {vol.Optional("inherit", default=inherit): selector.BooleanSelector()}
    if key == WINDOW:
        for name, time in zip(_WINDOW_INPUTS, current, strict=True):
            value = (submitted or {}).get(name, time)
            fields[vol.Optional(name, description={"suggested_value": value})] = selector.TextSelector()
    elif key in _LIMITS:
        lower, upper, step = _LIMITS[key]
        value = (submitted or {}).get("value", 0 if current == "unlimited" else current)
        config = selector.NumberSelectorConfig(min=lower, step=step, mode=selector.NumberSelectorMode.BOX)
        if upper is not None:
            config["max"] = upper
        fields[vol.Optional("value", description={"suggested_value": value})] = selector.NumberSelector(config)
    else:
        value = (submitted or {}).get("value", current)
        fields[vol.Optional("value", default=value)] = selector.BooleanSelector()
    return vol.Schema(fields)


def edit_value(key: str, submitted: dict):
    if submitted.get("inherit"):
        return None
    if key == WINDOW:
        start, end = (submitted.get(name) for name in _WINDOW_INPUTS)
        if not all(isinstance(time, str) and _TIME.fullmatch(time) for time in (start, end)) or start == end:
            raise ValueError("invalid_catalog_window")
        return [start, end]
    value = submitted.get("value")
    if key not in _LIMITS:
        if type(value) is not bool:
            raise ValueError("invalid_policy_value")
        return value
    lower, upper, step = _LIMITS[key]
    if (type(value) not in (int, float) or (type(value) is float and not isfinite(value)) or value < lower
            or (upper is not None and value > upper) or (step == 1 and int(value) != value)
            or (key == RETENTION and 0 < value < 91)):
        raise ValueError("invalid_catalog_retention" if key == RETENTION else "invalid_policy_value")
    if key == RETENTION and value == 0:
        return "unlimited"
    return int(value) if step == 1 else value


def policy_patch(policy: dict, key: str, chain: str | None, value) -> dict:
    """Змінює лише одне значення, зберігаючи перевизначення інших мереж."""
    if chain is None:
        return {key: value} if policy["values"].get(key) != value else {}
    override_key = f"{key}_overrides"
    overrides = policy["values"].get(override_key, {})
    if overrides.get(chain) == value:
        return {}
    changed = overrides.copy()
    if value is None:
        del changed[chain]
    else:
        changed[chain] = value
    return {override_key: changed or None}
