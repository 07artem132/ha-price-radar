"""Версійні політики add-on'а та походження ефективних значень."""

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any

from .analysis import DEFAULT_MIN_REAL_DISCOUNT
from .needs import DEFAULT_NEED_CANDIDATE_LIMIT
from .planning import PlanCriteria

SCHEMA_VERSION = 1
DEFAULT_SCAN_TIMES = ("08:00", "18:00")
_TIMES = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")


class InvalidSettings(ValueError):
    def __init__(self, code: str, *, field: str | None = None, status: int = 400) -> None:
        super().__init__(code)
        self.field = field
        self.status = status


def scan_times(value: object) -> list[str]:
    if (not isinstance(value, list) or not 1 <= len(value) <= 12
            or any(not isinstance(item, str) or not _TIMES.fullmatch(item) for item in value)
            or len(set(value)) != len(value)):
        raise ValueError("invalid_scan_times")
    return sorted(value)


@dataclass(frozen=True, slots=True)
class PolicyField:
    """Поле add-on’а; public дозволяє сирі й чинні значення у версійному API."""

    key: str
    group: str
    parse: Callable[[object], Any]
    default: Any
    apply: str
    public: bool
    resettable: bool
    per_chain: bool = False
    supports: Callable[[str], bool] = lambda _: True
    discovery_key: str | None = None
    discovery_overrides: str | None = None
    effective_value: Callable[[Any], Any] = lambda value: value
    count: Callable[[Any], int] | None = None
    admin_only: bool = False

    @property
    def overrides(self) -> str:
        return f"{self.key}_overrides"


def _radius(value: object) -> float:
    if type(value) not in (int, float) or not 1 <= value <= 50:
        raise ValueError("invalid_radius")
    return value


def _discount(value: object) -> float:
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError("invalid_min_real_discount")
    return value


def _bounded(key: str, lower: int, upper: int | float, *, integer: bool = False, unlimited: bool = False):
    def parse(value: object):
        if unlimited and value == "unlimited":
            return value
        if type(value) not in (int, float) or not lower <= value <= upper or (integer and type(value) is not int):
            raise ValueError(f"invalid_{key}")
        return value

    return parse


def _plan_mode(value: object) -> str:
    if value not in ("cheapest", "deals_first"):
        raise ValueError("invalid_plan_mode")
    return value


def _list(value: object) -> list:
    if not isinstance(value, list):
        raise ValueError("invalid_chains")
    return value


ACCOUNT_SYNC_DAYS = "account_sync_days"
ACCOUNT_SYNC_OFF = "off"


def account_sync_field(supports: Callable[[str], bool]) -> PolicyField:
    def parse(value: object) -> int | str:
        if value == ACCOUNT_SYNC_OFF:
            return ACCOUNT_SYNC_OFF
        if type(value) is int and 1 <= value <= 30:
            return value
        raise ValueError("invalid_account_sync_days")

    return PolicyField(ACCOUNT_SYNC_DAYS, "accounts", parse, 1, "next_scheduled_sync",
                       public=True, resettable=True, per_chain=True, supports=supports)


SCAN_TIMES = PolicyField("scan_times", "scanning", scan_times, DEFAULT_SCAN_TIMES,
                         "next_schedule", public=True, resettable=True, per_chain=True)
MIN_REAL_DISCOUNT = PolicyField("min_real_discount", "discounts", _discount, DEFAULT_MIN_REAL_DISCOUNT,
                                "next_evaluation", public=True, resettable=True, per_chain=True)


def _package_history_enabled(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("invalid_package_history_enabled")
    return value


PACKAGE_HISTORY = PolicyField("package_history_enabled", "discounts", _package_history_enabled,
                              False, "next_evaluation", public=True, resettable=True)


def _products_enabled(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("invalid_products_enabled")
    return value


PRODUCTS_ENABLED = PolicyField("products_enabled", "products", _products_enabled, True, "next_request",
                               public=True, resettable=True)


def _promotion_evidence_enabled(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("invalid_promotion_evidence_enabled")
    return value


PROMOTION_EVIDENCE = PolicyField("promotion_evidence_enabled", "discounts", _promotion_evidence_enabled,
                                 False, "next_evaluation", public=True, resettable=True)


def _conditional_explanations_enabled(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("invalid_conditional_explanations_enabled")
    return value


CONDITIONAL_EXPLANATIONS = PolicyField(
    "conditional_explanations_enabled", "pickup_plan", _conditional_explanations_enabled,
    False, "next_request", public=True, resettable=True,
)

_UNLIMITED = "unlimited"


def _retention(key: str, default: int | str, minimum: int, maximum: int, *, immediate: bool = False) -> PolicyField:
    def parse(value: object) -> int | str:
        if default == _UNLIMITED and value == _UNLIMITED:
            return _UNLIMITED
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError("invalid_retention_days")
        return value

    apply = "confirmed_immediate" if immediate else "confirmed_shortening"
    return PolicyField(key, "retention", parse, default, apply, public=True, resettable=True)


def _shortens_retention(target: int | str, active: int | str) -> bool:
    return type(target) is int and (type(active) is not int or target < active)


HISTORY_RETENTION = _retention("history_retention_days", _UNLIMITED, 90, date.max.toordinal())
DEAL_RETENTION = _retention("deal_retention_days", 30, 1, 90)
PLAN_RETENTION = _retention("plan_retention_days", 7, 1, 30)
CATALOG_RETENTION = _retention("catalog_retention_days", _UNLIMITED, 91, date.max.toordinal(), immediate=True)
RETENTION_FIELDS = (HISTORY_RETENTION, DEAL_RETENTION, PLAN_RETENTION, CATALOG_RETENTION)
_CONFIRMED_RETENTION = ("confirmed_shortening", "confirmed_immediate")

NEED_MATCH_INTERVAL_DAYS = PolicyField("need_match_interval_days", "scanning",
                                      _bounded("need_match_interval_days", 7, 30, integer=True), 7,
                                      "next_scan", public=True, resettable=True)
NEED_CANDIDATE_LIMIT = PolicyField("need_candidate_limit", "scanning",
                                   _bounded("need_candidate_limit", 1, DEFAULT_NEED_CANDIDATE_LIMIT, integer=True),
                                   DEFAULT_NEED_CANDIDATE_LIMIT, "next_scan",
                                   public=True, resettable=True, per_chain=True)
_PLAN_DEFAULTS = PlanCriteria()
PLAN_FIELDS = (
    PolicyField("plan_mode", "pickup_plan", _plan_mode, _PLAN_DEFAULTS.mode,
                "next_plan", public=True, resettable=True),
    PolicyField("plan_max_stores", "pickup_plan", _bounded("plan_max_stores", 1, 3, integer=True),
                _PLAN_DEFAULTS.max_stores, "next_plan", public=True, resettable=True),
    PolicyField("plan_max_distance_km", "pickup_plan", _bounded("plan_max_distance_km", 0, 100, unlimited=True),
                _PLAN_DEFAULTS.max_distance_km, "next_plan", public=True, resettable=True,
                effective_value=lambda value: None if value == "unlimited" else value),
    *(PolicyField(f"plan_{key}", "pickup_plan", _bounded(f"plan_{key}", lower, upper),
                  float(getattr(_PLAN_DEFAULTS, key)), "next_plan", public=True, resettable=True)
      for key, lower, upper in (("store_penalty_uah", 0, 1000), ("deals_premium_pct", 0, 100),
                                ("max_overbuy_ratio", 1, 5))),
)

DISCOVERY_FIELDS = (
    PolicyField("radius_km", "scanning", _radius, 5, "next_scan", public=True, resettable=False,
                per_chain=True, discovery_key="radius_km", discovery_overrides="radius_overrides"),
    PolicyField("chains", "scanning", _list, (), "next_scan", public=True, resettable=False,
                discovery_key="chains"),
)


def _price_targets_enabled(value: object) -> bool:
    if type(value) is not bool:
        raise ValueError("invalid_price_targets_enabled")
    return value


PRICE_TARGETS_ENABLED = PolicyField("price_targets_enabled", "price_targets", _price_targets_enabled, False,
                                    "immediate", public=True, resettable=True)


def _catalog_category_keys(value: object) -> list[str]:
    if (not isinstance(value, list)
            or any(not isinstance(key, str) or not re.fullmatch(r"[a-z][a-z0-9_]{0,63}", key) for key in value)
            or len(set(value)) != len(value)):
        raise ValueError("invalid_catalog_category_keys")
    return sorted(value)


def _catalog_collection_mode(value: object) -> str:
    if value not in ("all", "selected"):
        raise ValueError("invalid_catalog_collection_mode")
    return value


CATALOG_EXCLUSIONS = PolicyField("catalog_excluded_categories", "catalog", _catalog_category_keys, (),
                                 "immediate", public=False, resettable=True, admin_only=True, effective_value=list)
CATALOG_COLLECTION_MODE = PolicyField("catalog_collection_mode", "catalog", _catalog_collection_mode, "all",
                                      "immediate", public=False, resettable=True, admin_only=True)
CATALOG_INCLUSIONS = PolicyField("catalog_included_categories", "catalog", _catalog_category_keys, (),
                                 "immediate", public=False, resettable=True, admin_only=True, effective_value=list)
CATALOG_POLICY_FIELDS = (CATALOG_EXCLUSIONS, CATALOG_COLLECTION_MODE, CATALOG_INCLUSIONS)


def _catalog_window(value: object) -> list[str]:
    if (not isinstance(value, list) or len(value) != 2 or value[0] == value[1]
            or any(not isinstance(time, str) or not _TIMES.fullmatch(time) for time in value)):
        raise ValueError("invalid_catalog_window")
    return value


def _catalog_interval(value: object) -> int | float:
    if type(value) not in (int, float) or not 1 <= value < float("inf"):
        raise ValueError("invalid_catalog_request_interval_seconds")
    return value


def _catalog_switch(key: str, default: bool, apply: str, *, per_chain: bool = False) -> PolicyField:
    def parse(value: object) -> bool:
        if type(value) is not bool:
            raise ValueError(f"invalid_{key}")
        return value

    return PolicyField(key, "catalog", parse, default, apply, public=True, resettable=True, per_chain=per_chain)


def _window_contains(parent: Sequence[str], child: Sequence[str]) -> bool:
    def minutes(time: str) -> int:
        return int(time[:2]) * 60 + int(time[3:])

    start, end = map(minutes, parent)
    child_start, child_end = map(minutes, child)
    return (child_start - start) % 1440 + (child_end - child_start) % 1440 <= (end - start) % 1440


_CATALOG_WINDOW = PolicyField("catalog_window", "catalog", _catalog_window, ("01:00", "06:00"),
                              "next_page", public=True, resettable=True, per_chain=True, effective_value=tuple)
_CATALOG_INTERVAL = PolicyField("catalog_request_interval_seconds", "catalog", _catalog_interval, 1,
                                "next_page", public=True, resettable=True, per_chain=True)
_CATALOG_BUDGET = PolicyField("catalog_host_budget", "catalog",
                              _bounded("catalog_host_budget", 1, float("inf"), integer=True),
                              900, "next_page", public=True, resettable=True, per_chain=True)
_ZAKAZ_BUDGET = PolicyField("catalog_zakaz_host_budget", "catalog",
                            _bounded("catalog_zakaz_host_budget", 1, float("inf"), integer=True),
                            3600, "next_page", public=True, resettable=True)
CATALOG_COMPRESSION_ENABLED = _catalog_switch("catalog_compression_enabled", True, "next_maintenance")
CATALOG_COMPRESSION_AFTER = PolicyField(
    "catalog_compression_after_days", "catalog",
    _bounded("catalog_compression_after_days", 1, date.max.toordinal(), integer=True),
    14, "next_maintenance", public=True, resettable=True,
)
_CATALOG_SETTINGS = (
    _catalog_switch("catalog_enabled", False, "next_page", per_chain=True),
    _catalog_switch("catalog_analysis_enabled", True, "next_evaluation", per_chain=True),
    _catalog_switch("catalog_show_enabled", True, "next_request", per_chain=True),
    _catalog_switch("catalog_enrichment_enabled", False, "next_page"),
    _CATALOG_WINDOW, _CATALOG_INTERVAL, _CATALOG_BUDGET, _ZAKAZ_BUDGET,
    CATALOG_COMPRESSION_ENABLED, CATALOG_COMPRESSION_AFTER,
    *(PolicyField(key, "catalog", _bounded(key, lower, upper, integer=True), default, apply,
                  public=True, resettable=True)
      for key, lower, upper, default, apply in (
          ("catalog_scan_buffer_seconds", 0, 86399, 60, "next_page"),
          ("catalog_enrichment_daily_budget", 0, 40, 20, "next_page"),
          ("catalog_publication_hours", 1, 36, 36, "next_request"),
          ("catalog_sensor_limit", 0, 20, 20, "next_request"),
      )),
)


class PolicyRegistry:
    """Приймає поля від можливостей при створенні застосунку; власник — add-on."""

    def __init__(self, chains: Collection[str], addon_values: Mapping[str, Any],
                 fields: Sequence[PolicyField] = (SCAN_TIMES, MIN_REAL_DISCOUNT, PROMOTION_EVIDENCE, PACKAGE_HISTORY,
                                                  NEED_MATCH_INTERVAL_DAYS,
                                                  NEED_CANDIDATE_LIMIT, *PLAN_FIELDS, CONDITIONAL_EXPLANATIONS,
                                                  *DISCOVERY_FIELDS,
                                                  PRICE_TARGETS_ENABLED, *RETENTION_FIELDS, *_CATALOG_SETTINGS), *,
                 extra_fields: Sequence[PolicyField] = (), zakaz_chains: Collection[str] = ()) -> None:
        self.chains = chains
        self._zakaz_chains = zakaz_chains
        self.addon_values = addon_values
        fields = (*fields, *extra_fields)
        self.fields = {field.key: field for field in fields}
        writable = [(key, field) for field in fields if field.discovery_key is None
                    for key in ((field.key, field.overrides) if field.per_chain else (field.key,))]
        self._writable = dict(writable)
        if (len(self.fields) != len(fields) or len(self._writable) != len(writable)
                or any(self.fields.get(key, field) is not field for key, field in writable)):
            raise ValueError("Повторний ключ політики налаштувань")
        if any(field.apply in _CONFIRMED_RETENTION and not any(field is item for item in RETENTION_FIELDS)
               for field in fields):
            raise ValueError("Підтверджені скорочення підтримує лише вбудована політика зберігання")

    def _reset_keys(self, values: dict, pending: dict | None) -> dict:
        queued = pending["values"] if pending else {}
        return {key: None for key, field in self._writable.items() if field.resettable
                and queued.get(key, values.get(key)) is not None}

    def patch(self, current: dict, section: object, *, legacy: Mapping[str, Any] | None = None,
              is_admin: bool = False) -> dict:
        required = {"schema_version", "revision", "values"}
        allowed = required | {"confirm_retention", "reset"}
        if not isinstance(section, dict) or not required <= section.keys() <= allowed:
            raise InvalidSettings("invalid_policy", field="policy")
        if type(section["schema_version"]) is not int or section["schema_version"] != SCHEMA_VERSION:
            raise InvalidSettings("unsupported_policy_schema", field="schema_version")
        revision = current.get("revision", 0)
        if type(section["revision"]) is not int or section["revision"] < 0:
            raise InvalidSettings("invalid_policy_revision", field="revision")
        if section["revision"] != revision:
            raise InvalidSettings("stale_policy", field="revision", status=409)
        update = section["values"]
        if not isinstance(update, dict):
            raise InvalidSettings("invalid_policy", field="values")
        previous = current.get("values", {})
        pending = current.get("pending_retention")
        if "reset" in section:
            if section["reset"] is not True or update or legacy:
                raise InvalidSettings("invalid_policy", field="reset")
            update = self._reset_keys(previous, pending)
        values = previous.copy()
        queued = pending["values"].copy() if pending else {}
        confirmed = pending["shortenings"].copy() if pending else {}
        shortenings = {}
        for key, value in ({**legacy, **update} if legacy else update).items():
            field = self._writable.get(key)
            if field is None:
                raise InvalidSettings("unknown_policy_field", field=key)
            if field.admin_only and not is_admin:
                raise InvalidSettings("admin_required", field=key, status=403)
            try:
                if value is None:
                    if not field.resettable:
                        raise ValueError("policy_not_resettable")
                    values.pop(key, None)
                elif key == field.key:
                    values[key] = field.parse(value)
                elif not isinstance(value, dict) or any(
                    slug not in self.chains or not field.supports(slug) for slug in value
                ):
                    raise ValueError("invalid_policy_overrides")
                else:
                    values[key] = {slug: field.parse(item) for slug, item in value.items()}
            except ValueError as error:
                raise InvalidSettings(str(error), field=key) from error
            if field.apply in _CONFIRMED_RETENTION:
                target = self.resolve(key, values, {})["value"]
                shortens = _shortens_retention(target, self.resolve(key, previous, {})["value"])
                if shortens:
                    shortenings[key] = target
                if field.apply == "confirmed_shortening":
                    if shortens:
                        confirmed[key] = target
                        queued[key] = value
                        if key in previous:
                            values[key] = previous[key]
                        else:
                            values.pop(key)
                    else:
                        queued.pop(key, None)
                        confirmed.pop(key, None)
        self._validate_catalog_overrides(values)
        confirmation = section.get("confirm_retention", {})
        if (not isinstance(confirmation, dict) or any(type(days) is not int for days in confirmation.values())
                or confirmation != shortenings):
            raise InvalidSettings("unconfirmed_retention", field="confirm_retention")
        if queued != (pending["values"] if pending else {}):
            pending = {"revision": revision, "values": queued, "shortenings": confirmed} if queued else None
        if values == previous and pending == current.get("pending_retention"):
            return current
        return {"revision": revision + 1, "values": values, "pending_retention": pending}

    def _validate_catalog_overrides(self, values: dict) -> None:
        if overrides := values.get(_CATALOG_WINDOW.overrides):
            window = self.resolve(_CATALOG_WINDOW.key, values, {})["value"]
            if any(not _window_contains(window, subwindow) for subwindow in overrides.values()):
                raise InvalidSettings("catalog_window_outside_global", field=_CATALOG_WINDOW.overrides)
        if overrides := values.get(_CATALOG_INTERVAL.overrides):
            interval = self.resolve(_CATALOG_INTERVAL.key, values, {})["value"]
            if any(entry < interval for entry in overrides.values()):
                raise InvalidSettings("catalog_interval_faster_than_global", field=_CATALOG_INTERVAL.overrides)
        if overrides := values.get(_CATALOG_BUDGET.overrides):
            for chain, budget in overrides.items():
                key = self._catalog_budget_key(chain)
                if budget > self.resolve(key, values, {})["value"]:
                    raise InvalidSettings("catalog_budget_exceeds_host", field=_CATALOG_BUDGET.overrides)

    def _catalog_budget_key(self, chain: str) -> str:
        return _ZAKAZ_BUDGET.key if chain in self._zakaz_chains else _CATALOG_BUDGET.key

    def activate_retention(self, current: dict) -> dict:
        if (pending := current.get("pending_retention")) is None:
            return current
        values = current["values"] | pending["values"]
        return {"revision": current["revision"] + 1, "values": {key: value for key, value in values.items()
                                                                 if value is not None},
                "pending_retention": None}

    def resolve(self, key: str, values: dict, discovery: dict, chain: str | None = None) -> dict:
        field = self.fields[key]
        override_key = field.overrides
        if field.discovery_key:
            values = discovery
            key = field.discovery_key
            override_key = field.discovery_overrides or override_key
        if field.per_chain and chain is not None:
            overrides = values.get(override_key, {})
            if chain in overrides:
                return {"value": field.effective_value(overrides[chain]), "source": "ha_chain"}
            if field is _CATALOG_BUDGET:
                key = self._catalog_budget_key(chain)
                field = self.fields[key]
        if key in values:
            return {"value": field.effective_value(values[key]), "source": "ha_global"}
        if field.key in self.addon_values:
            return {"value": self.addon_values[field.key], "source": "addon"}
        return {"value": field.default, "source": "default"}

    def _reset_preview(self, values: dict, pending: dict | None, discovery: dict, *, include_admin: bool) -> dict:
        keys = self._reset_keys(values, pending)
        target = {key: value for key, value in values.items() if key not in keys} if keys else values
        global_changes, chains, shortenings = {}, {}, {}
        private = admin_required = False
        for key in keys:
            field = self._writable[key]
            admin_required |= field.admin_only
            if not (field.public or include_admin and field.admin_only):
                private = True
                continue
            if key == field.key:
                projected = self.resolve(key, target, discovery)
                global_changes[key] = projected
                if (field.apply in _CONFIRMED_RETENTION
                        and _shortens_retention(projected["value"], self.resolve(key, values, discovery)["value"])):
                    shortenings[key] = projected["value"]
            else:
                for slug in values[key]:
                    chains.setdefault(slug, {})[field.key] = self.resolve(field.key, target, discovery, slug)
        return {"changed": bool(keys), "private": private, "global": global_changes, "chains": chains,
                "shortenings": shortenings, **({"admin_required": True} if admin_required else {})}

    def response(self, policy: dict, discovery: dict, *, include_admin: bool = False) -> dict:
        fields = [field for field in self.fields.values() if field.public or include_admin and field.admin_only]
        values = policy.get("values", {})
        pending = policy.get("pending_retention")
        public_pending = None
        if pending:
            shortenings = {key: days for key, days in pending["shortenings"].items()
                           if (field := self.fields.get(key)) is not None and field.public}
            if shortenings:
                public_pending = {"revision": pending["revision"], "shortenings": shortenings,
                                  "values": {key: pending["values"][key] for key in shortenings}}
        recipe_counts = {}
        for field in self.fields.values():
            if not field.public and field.group == "recipes" and field.count is not None:
                effective = self.resolve(field.key, values, discovery)
                recipe_counts[field.key] = {"count": field.count(effective["value"]), "source": effective["source"]}
        return {
            "schema_version": SCHEMA_VERSION, "revision": policy.get("revision", 0),
            **({"recipe_private": recipe_counts} if recipe_counts else {}),
            "pending_retention": public_pending,
            "reset": self._reset_preview(values, pending, discovery, include_admin=include_admin),
            "values": {key: value for key, value in values.items()
                       if (field := self._writable.get(key)) is not None
                       and (field.public or include_admin and field.admin_only)},
            "global": {field.key: self.resolve(field.key, values, discovery) for field in fields},
            "chains": {slug: {field.key: self.resolve(field.key, values, discovery, slug)
                              for field in fields if field.per_chain and field.supports(slug)}
                       for slug in self.chains},
        }
