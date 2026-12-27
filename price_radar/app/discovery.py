"""Вибір магазинів і кеш останнього успішного переліку."""

import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Iterable
from dataclasses import dataclass
from datetime import timedelta

from .analysis import DEFAULT_MIN_REAL_DISCOUNT
from .clock import Clock
from .db import Database, StoreSelection
from .geo import distance_km, home_city
from .providers.base import Chain, Coordinates, ProviderError, Registry, Store
from .settings import MIN_REAL_DISCOUNT, SCHEMA_VERSION, InvalidSettings, PolicyRegistry

CATALOG_TTL = timedelta(hours=24)
_LOGGER = logging.getLogger(__name__)


_DISCOVERY_KEYS = {
    "latitude", "longitude", "radius_km", "chains", "city_override", "min_real_discount",
    "radius_overrides", "store_overrides", "store_choice",
}


def _valid_radius(value: object) -> bool:
    return type(value) in (int, float) and 1 <= value <= 50


def _radius_for(settings: dict, chain: str) -> float:
    overrides = settings.get("radius_overrides")
    return overrides.get(chain, settings["radius_km"]) if overrides else settings["radius_km"]


def _settings(current: dict, update: object, registry: Registry) -> tuple[dict, dict[str, str] | None]:
    if not isinstance(update, dict):
        raise InvalidSettings("invalid_settings")
    settings = {"radius_km": 5, "chains": [], "city_override": None,
                "min_real_discount": DEFAULT_MIN_REAL_DISCOUNT, **current}
    for key in ("latitude", "longitude", "radius_km", "chains", "city_override", "min_real_discount"):
        if key in update:
            settings[key] = update[key]
    for key, bound in (("latitude", 90), ("longitude", 180)):
        value = settings.get(key)
        if type(value) not in (int, float) or not -bound <= value <= bound:
            raise InvalidSettings("invalid_coordinates")
    if not _valid_radius(settings["radius_km"]):
        raise InvalidSettings("invalid_radius")
    if "radius_overrides" in update:
        radius_overrides = update["radius_overrides"]
        if not isinstance(radius_overrides, dict) or any(
            chain not in registry or not _valid_radius(radius) for chain, radius in radius_overrides.items()
        ):
            raise InvalidSettings("invalid_radius_overrides")
        settings["radius_overrides"] = radius_overrides
    discount = settings["min_real_discount"]
    if type(discount) not in (int, float) or not 0 <= discount <= 100:
        raise InvalidSettings("invalid_min_real_discount")
    chains = settings["chains"]
    if not isinstance(chains, list) or any(not isinstance(chain, str) or chain not in registry for chain in chains):
        raise InvalidSettings("invalid_chains")
    settings["chains"] = list(dict.fromkeys(chains))
    city = settings["city_override"]
    if city is not None:
        if not isinstance(city, str):
            raise InvalidSettings("invalid_city")
        settings["city_override"] = city.strip() or None
    overrides = update.get("store_overrides")
    if "store_overrides" in update and (
        not isinstance(overrides, dict) or any(
            chain not in registry or not isinstance(store_id, str) or not store_id
            for chain, store_id in overrides.items()
        )
    ):
        raise InvalidSettings("invalid_store_overrides")
    return settings, overrides


@dataclass(frozen=True, slots=True)
class _Candidate:
    store: Store
    distance: float

    def response(self, manual: bool) -> dict:
        return {
            "chain": self.store.chain, "store_id": self.store.store_id, "name": self.store.name,
            "address": self.store.address, "distance_km": round(self.distance, 3),
            "manual": manual, "pickup_mode": self.store.pickup_mode,
        }


class Discovery:
    def __init__(self, database: Database, clock: Clock, registry: Registry, policy: PolicyRegistry) -> None:
        self._db = database
        self._clock = clock
        self.registry = registry
        self.policy = policy
        self.on_settings_changed: Callable[[dict, dict], Awaitable[None]] | None = None
        self.on_selection_changed: Callable[[], None] | None = None
        self._lock = asyncio.Lock()
        self._catalogs: dict[str, list[Chain]] = defaultdict(list)
        for chain in registry.values():
            self._catalogs[chain.catalog].append(chain)
        self._errors: dict[str, ProviderError] = {}

    @property
    def errors(self) -> dict[str, dict[str, str]]:
        return {chain: error.as_dict() for chain, error in self._errors.items()}

    async def _refresh(self, chains: Collection[str], home: Coordinates, city: str) -> None:
        catalogs = dict.fromkeys(self.registry[chain].catalog for chain in chains)
        await asyncio.gather(*(self._refresh_catalog(catalog, home, city) for catalog in catalogs))

    async def _refresh_catalog(self, catalog: str, home: Coordinates, city: str) -> None:
        group = self._catalogs[catalog]
        location = json.dumps((city.casefold(), *home), ensure_ascii=False) if group[0].local_catalog else None
        refreshed = await self._db.catalog_refreshed_at(catalog, location)
        if refreshed is not None and self._clock.now() - refreshed < CATALOG_TTL:
            return
        chains = [chain.id for chain in group]
        try:
            stores = await group[0].provider.stores(home, city)
        except ProviderError as error:
            _LOGGER.warning("Каталог магазинів %s: помилка провайдера (%s)", catalog, error.kind)
            self._errors.update(dict.fromkeys(chains, error))
            return
        await self._db.refresh_catalog(catalog, chains, stores, self._clock.now(), location)
        for chain in chains:
            self._errors.pop(chain, None)

    async def effective_settings(self, *, include_admin: bool = False) -> dict:
        discovery, policy = await self._db.settings_state()
        return self.policy.response(policy, discovery, include_admin=include_admin)

    async def prune(self, *, activate: bool = False) -> bool:
        # Скорочення і запис політики мають той самий порядок навіть під час скану.
        async with self._lock:
            return await self._db.prune(self._clock.now(), self.policy, activate=activate)

    async def update(self, update: object, *, initialize: bool = False, is_admin: bool = False) -> tuple[dict, bool, bool]:
        if not isinstance(update, dict):
            raise InvalidSettings("invalid_settings")
        async with self._lock:
            previous, current_policy = await self._db.settings_state()
            versioned = "policy" in update
            section = update.get("policy")
            if isinstance(section, dict) and "reset" in section and (initialize or update.keys() != {"policy"}):
                raise InvalidSettings("invalid_policy", field="reset")
            if initialize and previous:
                # Чинні налаштування add-on'а мають перевагу над старою копією HA.
                update = {key: value for key, value in update.items()
                          if key in ("latitude", "longitude") or key in _DISCOVERY_KEYS - previous.keys()
                          and key not in ("store_overrides", "store_choice")}
                if all(previous.get(key) == value for key, value in update.items()):
                    update = {}
            legacy_policy = {}
            if MIN_REAL_DISCOUNT.key in update and (not initialize or not previous
                    and MIN_REAL_DISCOUNT.key not in current_policy["values"]):
                try:
                    legacy_policy[MIN_REAL_DISCOUNT.key] = MIN_REAL_DISCOUNT.parse(update[MIN_REAL_DISCOUNT.key])
                except ValueError as error:
                    raise InvalidSettings(str(error)) from error
            if not versioned and legacy_policy:
                section = {"schema_version": SCHEMA_VERSION, "revision": current_policy["revision"], "values": {}}
            policy = (self.policy.patch(current_policy, section, legacy=legacy_policy, is_admin=is_admin)
                      if versioned or legacy_policy else current_policy)
            policy_update = policy if policy != current_policy else None
            if (initialize and previous and not update) or (versioned and not _DISCOVERY_KEYS.intersection(update)):
                if policy_update is not None:
                    await self._db.save_discovery(None, {}, self._clock.now(), stores_changed=False,
                                                  policy=policy_update, previous_policy=current_policy)
                    if self.on_settings_changed:
                        await self.on_settings_changed(previous, policy)
                result = {"stores": [], "missing": []}
                if versioned:
                    result["policy"] = self.policy.response(policy, previous, include_admin=is_admin)
                if initialize:
                    result["settings_schema_version"] = SCHEMA_VERSION
                return result, False, False
            if "store_choice" in update:
                choice = update["store_choice"]
                if (not isinstance(choice, dict) or choice.keys() != {"chain", "store_id", "radius_km"}
                        or not isinstance(choice["chain"], str) or choice["chain"] not in self.registry
                        or {"radius_overrides", "store_overrides"}.intersection(update)):
                    raise InvalidSettings("invalid_store_choice", field="store_choice")
                chain, store, radius = choice["chain"], choice["store_id"], choice["radius_km"]
                selections = await self._db.store_selections()
                radii = previous.get("radius_overrides", {}).copy()
                manual = {slug: selection.store_id for slug, selection in selections.items() if selection.manual}
                if store is None:
                    manual.pop(chain, None)
                else:
                    manual[chain] = store
                if radius is None:
                    radii.pop(chain, None)
                else:
                    radii[chain] = radius
                update = {**update, "radius_overrides": radii, "store_overrides": manual}
            settings, overrides = _settings(previous, update, self.registry)
            reselect: Collection[str] = ()
            if previous:
                if any(previous.get(key) != settings[key] for key in ("latitude", "longitude", "city_override")):
                    reselect = self.registry.keys()
                else:
                    reselect = {key for key in self.registry if _radius_for(previous, key) != _radius_for(settings, key)}
            changed = settings != previous
            previous_enabled = (previous["chains"] or self.registry.keys()) if previous else ()
            result, stores_changed = await self._select(settings, store_settings=changed, overrides=overrides,
                                                        reselect=reselect, previous_enabled=previous_enabled,
                                                        policy=policy_update, previous_policy=current_policy)
            if self.on_settings_changed and (changed or policy_update is not None):
                await self.on_settings_changed(settings, policy)
            if versioned:
                result["policy"] = self.policy.response(policy, settings, include_admin=is_admin)
            if initialize:
                result["settings_schema_version"] = SCHEMA_VERSION
            return result, not previous, changed or stores_changed

    def record_provider_result(self, chain: str, error: ProviderError | None) -> None:
        if error is None:
            self._errors.pop(chain, None)
        else:
            self._errors[chain] = error

    async def enabled_chains(self) -> Collection[str]:
        settings = await self._db.discovery_settings()
        return (settings["chains"] or self.registry.keys()) if settings else ()

    async def selected_stores(self, *, refresh: bool = False, chains: Collection[str] | None = None) -> list[Store]:
        async with self._lock:
            settings = await self._db.discovery_settings()
            if not settings:
                return []
            enabled = settings["chains"] or self.registry.keys()
            if chains is not None:
                enabled = [chain for chain in enabled if chain in chains]
            if refresh and enabled:
                await self._select(settings, refresh_chains=enabled)
            return await self._db.selected_stores(enabled)

    async def report_scan(self, store: Store, error: ProviderError | None, *, failed: bool) -> None:
        self.record_provider_result(store.chain, error)
        async with self._lock:
            streak = await self._db.report_store_scan(store, failed=failed)
            if streak < 3:
                return
            choice = (await self._db.store_selections()).get(store.chain)
            if choice is None or choice.manual or choice.store_id != store.store_id:
                return
            settings = await self._db.discovery_settings()
            if store.chain not in (settings["chains"] or self.registry):
                return
            home = settings["latitude"], settings["longitude"]
            alternate = await self._nearest(
                store.chain,
                (_Candidate(candidate, distance_km(home, (candidate.lat, candidate.lon)))
                 for candidate in await self._db.active_stores((store.chain,)) if candidate.store_id != store.store_id),
                _radius_for(settings, store.chain),
            )
            if alternate is not None:
                await self._db.save_discovery(None, {store.chain: alternate}, self._clock.now(), stores_changed=True)

    async def _nearest(self, chain: str, candidates: Iterable[_Candidate], radius: float) -> StoreSelection | None:
        def order(candidate: _Candidate) -> tuple[float, str]:
            return candidate.distance, candidate.store.store_id

        eligible = (candidate for candidate in candidates if candidate.distance <= radius)
        check = self.registry[chain].store_ready
        if check is None:
            nearest = min(eligible, key=order, default=None)
            return StoreSelection(nearest.store.store_id, False) if nearest is not None else None
        try:
            for candidate in sorted(eligible, key=order):
                if await check(candidate.store):
                    return StoreSelection(candidate.store.store_id, False)
        except ProviderError as error:
            _LOGGER.warning("Вибір магазину мережі %s: помилка провайдера (%s)", chain, error.kind)
            self.record_provider_result(chain, error)
        return None

    async def stores(self, chain: str | None, *, all_stores: bool) -> dict:
        async with self._lock:
            settings = await self._db.discovery_settings()
            if not settings:
                return {"stores": [], "missing": []}
            result, _ = await self._select(settings, chain=chain, all_stores=all_stores)
            return result

    async def _select(
        self, settings: dict, *, chain: str | None = None, all_stores: bool = False,
        store_settings: bool = False, overrides: dict[str, str] | None = None, reselect: Collection[str] = (),
        previous_enabled: Collection[str] | None = None, policy: dict | None = None,
        previous_policy: dict | None = None, refresh_chains: Collection[str] | None = None,
    ) -> tuple[dict, bool]:
        home = settings["latitude"], settings["longitude"]
        city = home_city(home, settings["city_override"])
        enabled = settings["chains"] or list(self.registry)
        visible = [chain] if chain is not None else enabled if refresh_chains is None else refresh_chains
        consider = set(enabled) | set(visible) | (overrides.keys() if overrides is not None else set())
        await self._refresh(consider if refresh_chains is None else refresh_chains, home, city)
        candidates: dict[str, dict[str, _Candidate]] = defaultdict(dict)
        for store in await self._db.active_stores(consider):
            candidates[store.chain][store.store_id] = _Candidate(store, distance_km(home, (store.lat, store.lon)))
        selections = await self._db.store_selections()
        if overrides is not None and any(store_id not in candidates[key] for key, store_id in overrides.items()):
            raise InvalidSettings("invalid_store_overrides")

        updates: dict[str, StoreSelection | None] = {
            key: None for key, selection in selections.items()
            if key in reselect and key not in enabled and not selection.manual
        }
        reconcile = (enabled if refresh_chains is None else refresh_chains) if overrides is None else (
            selections.keys() | overrides.keys() | set(enabled)
        )
        for key in reconcile:
            previous = selections.get(key)
            options = candidates[key]
            manual_id = (overrides.get(key) if overrides is not None else
                         previous.store_id if previous is not None and previous.manual else None)
            if manual_id in options:
                choice = StoreSelection(manual_id, True)
            elif key not in enabled:
                if previous is not None and previous.manual:
                    updates[key] = None
                continue
            elif key not in reselect and previous is not None and not previous.manual and previous.store_id in options:
                choice = previous
            else:
                choice = await self._nearest(key, options.values(), _radius_for(settings, key))
            if choice != previous:
                updates[key] = choice
        if store_settings or updates or policy is not None:
            def selected_ids(chains: Collection[str]) -> dict[str, str]:
                return {key: choice.store_id for key in chains if (choice := selections.get(key)) is not None}

            before = selected_ids(enabled if previous_enabled is None else previous_enabled)
            selections.update(updates)
            stores_changed = before != selected_ids(enabled)
            await self._db.save_discovery(settings if store_settings else None, updates, self._clock.now(),
                                          stores_changed=stores_changed, policy=policy, previous_policy=previous_policy)
            if stores_changed and self.on_selection_changed is not None:
                self.on_selection_changed()

        result = []
        missing = []
        enabled = set(enabled)
        for key in visible:
            choice = selections.get(key)
            options = candidates[key]
            if all_stores:
                result.extend(item.response(bool(choice and choice.manual and choice.store_id == item.store.store_id))
                              for item in sorted(options.values(), key=lambda item: (item.distance, item.store.store_id)))
            elif key in enabled:
                if choice is None:
                    missing.append(key)
                else:
                    result.append(options[choice.store_id].response(choice.manual))
        return {"city": city, "stores": result, "missing": missing}, bool(updates)
