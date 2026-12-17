"""Політика рецептів: перевірка даних та знімок для наступної дії."""

import asyncio
import json
import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass, replace
from datetime import timedelta
from hashlib import sha256
from types import MappingProxyType

from .recipe_measures import (
    MEASURE_VERSION, PRODUCE_WEIGHT_VERSION, canonical_product, validate_recipe_overrides,
)
from .recipe_search import (
    BUILTIN_RECIPE_PROFILES, RecipeGetForm, RecipeJsonApi, RecipePostForm, RecipeSearchSettings, RecipeSiteProfile,
)
from .recipe_urls import RecipeURLPolicy, RecipeURLSource, validate_recipe_url
from .settings import SCHEMA_VERSION, InvalidSettings, PolicyField, PolicyRegistry

_BUILTINS = {profile.source.host: profile for profile in BUILTIN_RECIPE_PROFILES}
_RESERVED_HOSTS = {host for profile in _BUILTINS.values() for host in (profile.source.host, *profile.source.aliases)}
_PROFILE_REQUIRED = {"host", "name", "recipe_paths"}
_PROFILE_OPTIONAL = {"enabled", "aliases", "photo_hosts", "recipe_id", "sitemap_paths", "search"}
_SEARCH_REQUIRED = {"kind", "path", "query_field"}
_SEARCH_OPTIONAL = {"get": set(), "post": {"fixed_fields"}, "json": {"results_field", "title_field", "url_field"}}
_IDENTIFIER = re.compile(r"[A-Za-z0-9_.~-]{1,64}")
_PATH = re.compile(r"/[-\w./~]{0,255}")
_SITEMAP_PATH = re.compile(r"/[-\w./~]+\.xml(?:\.gz)?")
_RECIPE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_CONTROLS = re.compile(r"[\x00-\x1f\x7f-\x9f\ud800-\udfff]")


def _text(value: object, maximum: int) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= maximum or not value.strip() or _CONTROLS.search(value):
        raise ValueError
    return value.strip()


def _host(value: object) -> str:
    domain = RecipeURLSource(_text(value, 253)).host
    if any(domain == blocked or domain.endswith(f".{blocked}") for blocked in ("obozrevatel.com", "oboz.ua")):
        raise ValueError
    return domain


def _list_of(value: object, parse, minimum: int, maximum: int) -> list:
    if not isinstance(value, list) or not minimum <= len(value) <= maximum:
        raise ValueError
    result = [parse(item) for item in value]
    if len(set(result)) != len(result):
        raise ValueError
    return result


def _identifier(value: object) -> str:
    if not isinstance(value, str) or not _IDENTIFIER.fullmatch(value):
        raise ValueError
    return value


def _path(value: object, source: RecipeURLSource, pattern: re.Pattern[str] = _PATH) -> str:
    if not isinstance(value, str) or len(value) > 256 or not pattern.fullmatch(value):
        raise ValueError
    validate_recipe_url(f"https://{source.host}{value}", source, RecipeURLPolicy(re.compile(re.escape(value))))
    return value


def _search(value: object, source: RecipeURLSource) -> dict:
    if not isinstance(value, dict) or not _SEARCH_REQUIRED <= value.keys():
        raise ValueError
    kind = value["kind"]
    if not isinstance(kind, str) or kind not in _SEARCH_OPTIONAL or value.keys() - _SEARCH_REQUIRED - _SEARCH_OPTIONAL[kind]:
        raise ValueError
    result = {"kind": kind, "path": _path(value["path"], source), "query_field": _identifier(value["query_field"])}
    if "fixed_fields" in value:
        fields = value["fixed_fields"]
        if (not isinstance(fields, dict) or len(fields) > 8 or result["query_field"] in fields
                or any(not isinstance(text, str) or len(text) > 200 or _CONTROLS.search(text)
                       for text in fields.values())):
            raise ValueError
        result["fixed_fields"] = {_identifier(key): text for key, text in fields.items()}
    if kind == "json":
        result.update({key: _identifier(value[key]) for key in _SEARCH_OPTIONAL[kind] if key in value})
        if result.get("title_field", "title") == result.get("url_field", "url"):
            raise ValueError
    return result


def _sites(value: object) -> list[dict]:
    if not isinstance(value, list) or len(value) > 16:
        raise ValueError("invalid_recipe_sites")
    used: set[str] = set()
    rows = []
    try:
        for row in value:
            if not isinstance(row, dict) or "host" not in row or type(row.get("enabled", True)) is not bool:
                raise ValueError
            host = _host(row["host"])
            normalized = {"host": host, "enabled": row.get("enabled", True)}
            if host in _BUILTINS:
                if row.keys() - {"host", "enabled"}:
                    raise ValueError
                aliases = _BUILTINS[host].source.aliases
            else:
                if not _PROFILE_REQUIRED <= row.keys() <= _PROFILE_REQUIRED | _PROFILE_OPTIONAL:
                    raise ValueError
                aliases = normalized["aliases"] = _list_of(row.get("aliases", []), _host, 0, 8)
                if host in aliases or not _RESERVED_HOSTS.isdisjoint((host, *aliases)):
                    raise ValueError
                source = RecipeURLSource(host, tuple(aliases))
                normalized["name"] = _text(row["name"], 80)
                normalized["recipe_paths"] = _list_of(row["recipe_paths"], lambda path: _path(path, source), 1, 16)
                if "/" in normalized["recipe_paths"]:
                    raise ValueError
                if "photo_hosts" in row:
                    normalized["photo_hosts"] = _list_of(row["photo_hosts"], _host, 0, 8)
                if "recipe_id" in row:
                    normalized["recipe_id"] = _identifier(row["recipe_id"])
                if "sitemap_paths" in row:
                    normalized["sitemap_paths"] = _list_of(row["sitemap_paths"],
                                                           lambda path: _path(path, source, _SITEMAP_PATH), 1, 16)
                if "search" in row:
                    normalized["search"] = _search(row["search"], source)
            hosts = (host, *aliases)
            if not used.isdisjoint(hosts):
                raise ValueError
            used.update(hosts)
            rows.append(normalized)
    except ValueError:
        raise ValueError("invalid_recipe_sites") from None
    return rows


def _profile(row: dict) -> RecipeSiteProfile:
    host, enabled = row["host"], row["enabled"]
    if host in _BUILTINS:
        return replace(_BUILTINS[host], enabled=enabled)
    paths = "|".join(re.escape(path) + (".+" if path.endswith("/") else "") for path in row["recipe_paths"])
    parameter = row.get("recipe_id")
    recipe_policy = RecipeURLPolicy(re.compile(paths), {parameter: _RECIPE_ID} if parameter else {},
                                    frozenset((parameter,)) if parameter else frozenset())
    form = None
    if search := row.get("search"):
        path, field = search["path"], search["query_field"]
        match search["kind"]:
            case "get":
                form = RecipeGetForm(path, field)
            case "post":
                form = RecipePostForm(path, field, tuple(sorted(search.get("fixed_fields", {}).items())))
            case "json":
                form = RecipeJsonApi(path, field, search.get("results_field"),
                                     search.get("title_field", "title"), search.get("url_field", "url"))
    definition = {key: value for key, value in row.items() if key != "enabled"}
    digest = sha256(json.dumps(definition, sort_keys=True).encode()).digest()
    revision = int.from_bytes(digest[:8]) >> 1
    profile = RecipeSiteProfile(row["name"], RecipeURLSource(host, tuple(row["aliases"])), recipe_policy, form,
                                enabled, revision, photo_hosts=tuple(row.get("photo_hosts", ())))
    if (sitemaps := row.get("sitemap_paths")) is not None:
        profile = replace(profile, sitemap_policy=RecipeURLPolicy(re.compile("|".join(map(re.escape, sitemaps)))))
    return profile


def _flag(key: str):
    def parse(value: object) -> bool:
        if type(value) is not bool:
            raise ValueError(f"invalid_{key}")
        return value
    return parse


def _number(key: str, maximum: int, *, minimum: int = 1):
    def parse(value: object) -> int:
        if type(value) is not int or not minimum <= value <= maximum:
            raise ValueError(f"invalid_{key}")
        return value
    return parse


def _criterion(value: object) -> str:
    if value not in ("checkout", "unit_with_pantry"):
        raise ValueError("invalid_recipe_criterion")
    return value


def _pantry(value: object) -> list[str]:
    try:
        return _list_of(value, lambda item: canonical_product(_text(item, 100)), 0, 256)
    except ValueError:
        raise ValueError("invalid_recipe_pantry") from None


def _reference_map(value: object) -> dict:
    if not isinstance(value, dict) or len(value) > 256:
        raise ValueError
    if any(_text(key, 100) != key for key in value):
        raise ValueError
    return value


def _measures(value: object) -> dict:
    try:
        value = _reference_map(value)
        validate_recipe_overrides({key: _reference_map(group) for key, group in value.items()}, None)
    except ValueError:
        raise ValueError("invalid_recipe_measures") from None
    return value


def _produce_weights(value: object) -> dict:
    try:
        value = _reference_map(value)
        validate_recipe_overrides(None, value)
    except ValueError:
        raise ValueError("invalid_recipe_produce_weights") from None
    return value


def recipe_policy_fields(chains: Collection[str]) -> tuple[PolicyField, ...]:
    def known_chain(value: object) -> str:
        if not isinstance(value, str) or value not in chains:
            raise ValueError
        return value

    def chain_list(value: object) -> list[str]:
        try:
            return _list_of(value, known_chain, 0, len(chains))
        except ValueError:
            raise ValueError("invalid_recipe_chains") from None

    return tuple(PolicyField(key, "recipes", parse, default, "next_recipe_action", public=public, resettable=True,
                             count=count)
                 for key, parse, default, public, count in (
                     ("recipes_enabled", _flag("recipes_enabled"), True, True, None),
                     ("recipe_sites", _sites, (), False, len),
                     ("recipe_robots_ttl_hours", _number("recipe_robots_ttl_hours", 24), 24, True, None),
                     ("recipe_sitemap_refresh_days", _number("recipe_sitemap_refresh_days", 90), 7, True, None),
                     ("recipe_servings", _number("recipe_servings", 24), 4, True, None),
                     ("recipe_suggestion_count", _number("recipe_suggestion_count", 10), 3, True, None),
                     ("recipe_menu_preview_enabled", _flag("recipe_menu_preview_enabled"), False, True, None),
                     ("recipe_round_packages", _flag("recipe_round_packages"), True, True, None),
                     ("recipe_criterion", _criterion, "checkout", True, None),
                     ("recipe_chains", chain_list, None, True, None),
                     ("recipe_pantry_enabled", _flag("recipe_pantry_enabled"), False, True, None),
                     ("recipe_pantry_lots_enabled", _flag("recipe_pantry_lots_enabled"), False, True, None),
                     ("recipe_pantry_reminders_enabled", _flag("recipe_pantry_reminders_enabled"), False, True, None),
                     ("recipe_pantry_reminder_days", _number("recipe_pantry_reminder_days", 30, minimum=0), 3, True, None),
                     ("recipe_extra_servings_enabled", _flag("recipe_extra_servings_enabled"), False, True, None),
                     ("recipe_have_by_default", _pantry, (), False, len),
                     ("recipe_measure_overrides", _measures, MappingProxyType({}), False,
                      lambda groups: sum(map(len, groups.values()))),
                     ("recipe_produce_weight_overrides", _produce_weights, MappingProxyType({}), False, len),
                 ))


def _freeze(value):
    return MappingProxyType({key: _freeze(item) for key, item in value.items()}) if isinstance(value, Mapping) else value


def _json_value(value):
    return dict(value) if isinstance(value, MappingProxyType) else value


@dataclass(frozen=True, slots=True)
class RecipePolicy:
    search: RecipeSearchSettings
    servings: int
    suggestion_count: int
    _menu_preview_requested: bool
    round_packages: bool
    criterion: str
    chains: tuple[str, ...] | None
    pantry_enabled: bool
    have_by_default: frozenset[str]
    measure_overrides: Mapping
    produce_weight_overrides: Mapping
    pantry_lots_enabled: bool = False
    pantry_reminder_days: int | None = None
    extra_servings_enabled: bool = False

    def chains_for(self, active: Collection[str]) -> tuple[str, ...]:
        return tuple(active) if self.chains is None else tuple(chain for chain in self.chains if chain in active)

    @property
    def menu_preview_enabled(self) -> bool:
        return self._menu_preview_requested and self.pantry_lots_enabled


class RecipePolicies:
    """Публікує один незмінний знімок лише після успішного запису політики."""

    def __init__(self, registry: PolicyRegistry) -> None:
        self._registry = registry
        self._keys = frozenset(field.key for field in registry.fields.values() if field.group == "recipes")
        self._values: dict = {}
        self.current = self._snapshot({}, {})
        self.changed = asyncio.Event()

    def _effective(self, values: dict, discovery: dict) -> dict:
        return {key: self._registry.resolve(key, values, discovery) for key in sorted(self._keys)}

    def _snapshot(self, values: dict, discovery: dict) -> RecipePolicy:
        effective = self._effective(values, discovery)
        v = {key: row["value"] for key, row in effective.items()}
        lots = v["recipes_enabled"] and v["recipe_pantry_enabled"] and v["recipe_pantry_lots_enabled"]
        return RecipePolicy(
            RecipeSearchSettings(v["recipes_enabled"], tuple(map(_profile, v["recipe_sites"])),
                                 timedelta(hours=v["recipe_robots_ttl_hours"]), v["recipe_sitemap_refresh_days"]),
            v["recipe_servings"], v["recipe_suggestion_count"], v["recipe_menu_preview_enabled"],
            v["recipe_round_packages"],
            v["recipe_criterion"] if v["recipe_pantry_enabled"] else "checkout",
            None if v["recipe_chains"] is None else tuple(v["recipe_chains"]), v["recipe_pantry_enabled"],
            frozenset(v["recipe_have_by_default"] if v["recipe_pantry_enabled"] else ()),
            _freeze(v["recipe_measure_overrides"]), _freeze(v["recipe_produce_weight_overrides"]),
            lots, v["recipe_pantry_reminder_days"] if lots and v["recipe_pantry_reminders_enabled"] else None,
            extra_servings_enabled=v["recipe_extra_servings_enabled"],
        )

    def publish(self, discovery: dict, policy: dict) -> bool:
        values = {key: value for key, value in policy["values"].items() if key in self._keys}
        if values == self._values:
            return False
        self.current = self._snapshot(values, discovery)
        self._values = values
        previous = self.changed
        self.changed = asyncio.Event()
        previous.set()
        return True

    def response(self, discovery: dict, policy: dict) -> dict:
        values = policy["values"]
        effective = self._effective(values, discovery)
        return {"schema_version": SCHEMA_VERSION, "revision": policy["revision"],
                "values": {key: value for key, value in values.items() if key in self._keys},
                "effective": {key: {**row, "value": _json_value(row["value"])} for key, row in effective.items()},
                "builtins": [{"host": host, "name": profile.name} for host, profile in _BUILTINS.items()],
                "chains": sorted(self._registry.chains),
                "catalogs": {"measures": MEASURE_VERSION, "produce_weights": PRODUCE_WEIGHT_VERSION}}

    def patch(self, body: object) -> dict:
        required = {"schema_version", "revision", "values"}
        if not isinstance(body, dict) or not required <= body.keys() <= required | {"reset"}:
            raise InvalidSettings("invalid_policy", field="policy")
        if not isinstance(values := body["values"], dict):
            raise InvalidSettings("invalid_policy", field="values")
        if unknown := values.keys() - self._keys:
            raise InvalidSettings("unknown_policy_field", field=min(unknown))
        if "reset" in body:
            if body["reset"] is not True or values:
                raise InvalidSettings("invalid_policy", field="reset")
            body = {"schema_version": body["schema_version"], "revision": body["revision"],
                    "values": dict.fromkeys(self._keys)}
        return {"policy": body}
