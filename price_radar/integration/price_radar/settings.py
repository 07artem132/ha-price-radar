"""Дозвільний список параметрів для скидання й діагностики HA."""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_NOTIFY_REPEAT_DAYS, CONF_NOTIFY_TARGET, CONF_POLL_INTERVAL, CONF_QUIET_HOURS,
    DEFAULT_NOTIFY_REPEAT_DAYS, DEFAULT_POLL_MINUTES, DEFAULT_QUIET_HOURS, MAX_HISTORY_DAYS,
)

# Не приймаємо рядки з невідомих ключів відповіді навіть як назви мереж.
CHAINS = frozenset({
    "alcohub", "atb", "auchan", "avrora", "biotus", "chudomarket", "cosmos", "ekomarket", "epicentr", "eva",
    "grono", "ideal", "kharkiv", "klass", "masterzoo", "megamarket", "metro", "novus", "okwine", "onde", "silpo",
    "tavriav", "torba", "ultramarket", "varus", "vostorg", "winetime", "zaraz",
})
SOURCES = ("default", "addon", "ha_global", "ha_chain")
RETENTION_LIMITS = {"history_retention_days": (90, MAX_HISTORY_DAYS), "deal_retention_days": (1, 90),
                    "plan_retention_days": (1, 30)}
_CLOCK = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]")


def _number(lo: int, hi: int, *, integral: bool = False) -> Callable[[Any], bool]:
    return lambda value: (type(value) in (int, float) and lo <= value <= hi
                          and (not integral or int(value) == value))


def _quiet_hours(value: Any) -> bool:
    return (isinstance(value, dict) and value.keys() <= DEFAULT_QUIET_HOURS.keys()
            and all(isinstance(hour, str) and _TIME.fullmatch(hour) for hour in value.values()))


@dataclass(frozen=True, slots=True)
class AddonField:
    """Явний дозвіл експорту зі схемою ефективного значення й підписом форми."""

    step: str
    accepts: Callable[[Any], bool]
    per_chain: bool = False


@dataclass(frozen=True, slots=True)
class LocalField:
    group: str
    default: Any
    accepts: Callable[[Any], bool]
    resettable: bool = True
    private: bool = False


ADDON_FIELDS = {
    "scan_times": AddonField("scan_global", lambda value: isinstance(value, list) and 1 <= len(value) <= 1440
                             and all(isinstance(item, str) and _CLOCK.fullmatch(item) for item in value), True),
    "radius_km": AddonField("scan_networks", _number(1, 50), True),
    "chains": AddonField("scan_networks", lambda value: isinstance(value, list)
                        and all(isinstance(item, str) and item in CHAINS for item in value)),
    "min_real_discount": AddonField("discount_global", _number(0, 100), True),
    "need_match_interval_days": AddonField("need_interval", _number(7, 30, integral=True)),
    "need_candidate_limit": AddonField("candidate_global", _number(1, 5, integral=True), True),
    "account_sync_days": AddonField("account_sync_global", lambda value: value == "off"
                                   or _number(1, 30, integral=True)(value), True),
    "plan_mode": AddonField("plan_mode", lambda value: value in ("cheapest", "deals_first")),
    "plan_max_stores": AddonField("plan_max_stores", _number(1, 3, integral=True)),
    "plan_max_distance_km": AddonField("plan_max_distance_km", lambda value: value is None
                                       or _number(0, 100)(value)),
    "plan_store_penalty_uah": AddonField("plan_store_penalty_uah", _number(0, 1000)),
    "plan_deals_premium_pct": AddonField("plan_deals_premium_pct", _number(0, 100)),
    "plan_max_overbuy_ratio": AddonField("plan_max_overbuy_ratio", _number(1, 5)),
    **{key: AddonField("retention", _number(lo, hi, integral=True)) for key, (lo, hi) in RETENTION_LIMITS.items()},
}
LOCAL_FIELDS = {
    CONF_POLL_INTERVAL: LocalField("scanning", DEFAULT_POLL_MINUTES, _number(5, 120, integral=True)),
    CONF_QUIET_HOURS: LocalField("notifications", DEFAULT_QUIET_HOURS, _quiet_hours),
    CONF_NOTIFY_REPEAT_DAYS: LocalField("notifications", DEFAULT_NOTIFY_REPEAT_DAYS, _number(1, 30, integral=True)),
    CONF_NOTIFY_TARGET: LocalField("notifications", None, lambda value: isinstance(value, str),
                                  resettable=False, private=True),
}


def local_settings(options: Mapping[str, Any]) -> dict:
    result = {}
    for key, field in LOCAL_FIELDS.items():
        if field.private:
            result[key] = {"configured": bool(options.get(key))}
            continue
        value = options.get(key, field.default)
        if field.accepts(value):
            if key == CONF_QUIET_HOURS:
                value = field.default | value
            result[key] = {"value": value, "source": "ha_global" if key in options else "default"}
    return result


def effective_rows(rows: object, *, chain: bool = False) -> dict:
    if not isinstance(rows, dict):
        return {}
    result = {}
    for key, field in ADDON_FIELDS.items():
        row = rows.get(key)
        if ((not chain or field.per_chain) and isinstance(row, dict) and "value" in row
                and row.get("source") in (SOURCES if chain else SOURCES[:-1]) and field.accepts(row["value"])):
            result[key] = {"value": row["value"], "source": row["source"]}
    return result


def chain_rows(chains: object) -> dict:
    if not isinstance(chains, dict):
        return {}
    return {slug: effective for slug, rows in chains.items()
            if slug in CHAINS and (effective := effective_rows(rows, chain=True))}


def pending_days(shortenings: object) -> dict:
    if not isinstance(shortenings, dict):
        return {}
    return {key: days for key, days in shortenings.items() if key in RETENTION_LIMITS
            and type(days) is int and ADDON_FIELDS[key].accepts(days)}
