"""Останній скан, поточні ціни й підсумки порад щодо рецептів."""

from collections.abc import Callable
from datetime import datetime

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util.dt import parse_datetime, utcnow

from . import RadarConfigEntry
from .accounts import ACCOUNT_CHAINS, ACCOUNT_STATES
from .const import DOMAIN, PRICE_LABEL
from .coordinator import RadarCoordinator, RecipeSummary
from .entity import RadarEntity
from .media import chart_path

_WATCH_PREFIX = "watch_"


async def async_setup_entry(hass: HomeAssistant, entry: RadarConfigEntry, async_add_entities: AddEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    registry = er.async_get(hass)
    known = {
        entity.unique_id for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == Platform.SENSOR and entity.unique_id.startswith(_WATCH_PREFIX)
    }

    @callback
    def sync_watches() -> None:
        if coordinator.data is None:
            return
        active = {_watch_id(watch_id): watch_id for watch_id in coordinator.data.watches}
        for unique_id in known - active.keys():
            if entity_id := registry.async_get_entity_id(Platform.SENSOR, DOMAIN, unique_id):
                registry.async_remove(entity_id)
        # Після запуску HA створюємо і вже зареєстровані сутності.
        if new := active.keys() - added:
            async_add_entities(WatchSensor(coordinator, active[unique_id]) for unique_id in new)
        known.clear()
        known.update(active)
        added.clear()
        added.update(active)

    added: set[str] = set()
    async_add_entities([
        LastScanSensor(coordinator),
        DealCountSensor(coordinator, "deals", "deals"),
        FakeDiscountSensor(coordinator),
    ])
    added_accounts: set[str] = set()
    recipe_sensor_added = False

    @callback
    def sync_sensors() -> None:
        nonlocal recipe_sensor_added
        sync_watches()
        if coordinator.recipe_sensor_enabled and not recipe_sensor_added:
            recipe_sensor_added = True
            async_add_entities([RecipeMinimumSensor(coordinator)])
        if coordinator.data is None:
            return
        for chain, name in ACCOUNT_CHAINS.items():
            account = coordinator.data.accounts.get(chain)
            if chain not in added_accounts and account and account["ever_connected"]:
                added_accounts.add(chain)
                async_add_entities([
                    AccountStateSensor(coordinator, chain, name),
                    AccountBonusesSensor(coordinator, chain, name),
                ])

    sync_sensors()
    entry.async_on_unload(coordinator.async_add_listener(sync_sensors))


def _watch_id(watch_id: int) -> str:
    return f"{_WATCH_PREFIX}{watch_id}"


class AccountSensor(RadarEntity, SensorEntity):
    def __init__(self, coordinator: RadarCoordinator, chain: str, name: str) -> None:
        super().__init__(coordinator)
        self._chain = chain
        self._attr_unique_id = f"{self._attr_translation_key}_{chain}"
        self._attr_translation_placeholders = {"chain": name}

    @property
    def _account(self) -> dict | None:
        return self.coordinator.data.accounts.get(self._chain)

    @property
    def available(self) -> bool:
        return super().available and self._account is not None


class AccountStateSensor(AccountSensor):
    _attr_translation_key = "account"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ACCOUNT_STATES

    @property
    def native_value(self) -> str | None:
        return account["state"] if (account := self._account) else None

    @property
    def extra_state_attributes(self) -> dict | None:
        if account := self._account:
            return {attr: account[attr] for attr in ("label", "last_sync", "reason")}
        return None


class AccountBonusesSensor(AccountSensor):
    _attr_translation_key = "bonuses"

    @property
    def _bonuses(self) -> dict | None:
        return account["bonuses"] if (account := self._account) else None

    @property
    def native_value(self) -> float | None:
        return bonuses["amount"] if (bonuses := self._bonuses) else None

    @property
    def native_unit_of_measurement(self) -> str | None:
        return bonuses["unit"] if (bonuses := self._bonuses) else None

    @property
    def extra_state_attributes(self) -> dict | None:
        return {"card": bonuses["card"]} if (bonuses := self._bonuses) else None


class RecipeMinimumSensor(RadarEntity, SensorEntity):
    _attr_unique_id = "recipe_minimum"
    _attr_translation_key = "recipe_minimum"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "UAH"

    def __init__(self, coordinator: RadarCoordinator) -> None:
        super().__init__(coordinator)
        self._cancel_expiry: Callable[[], None] | None = None

    @property
    def available(self) -> bool:
        return super().available and self.coordinator.recipe_summary is not None

    @property
    def _current_summary(self) -> RecipeSummary | None:
        summary = self.coordinator.recipe_summary
        if summary is not None and summary.expires_at is not None and summary.expires_at > utcnow():
            return summary
        return None

    @property
    def native_value(self) -> int | float | None:
        return summary.minimum if (summary := self._current_summary) is not None else None

    @property
    def extra_state_attributes(self) -> dict | None:
        if (summary := self._current_summary) is not None and summary.expires_at is not None:
            return {"expires_at": summary.expires_at.isoformat()}
        return None

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._async_cancel_expiry)
        self._async_schedule_expiry()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._async_schedule_expiry()
        super()._handle_coordinator_update()

    @callback
    def _async_schedule_expiry(self) -> None:
        self._async_cancel_expiry()
        if (summary := self._current_summary) is not None and summary.expires_at is not None:
            self._cancel_expiry = async_track_point_in_utc_time(self.hass, self._async_expire, summary.expires_at)

    @callback
    def _async_cancel_expiry(self) -> None:
        if self._cancel_expiry is not None:
            self._cancel_expiry()
            self._cancel_expiry = None

    @callback
    def _async_expire(self, _now: datetime) -> None:
        self._cancel_expiry = None
        self.async_write_ha_state()


class LastScanSensor(RadarEntity, SensorEntity):
    _attr_unique_id = "last_scan"
    _attr_translation_key = "last_scan"
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self):
        if self.coordinator.data is not None and (last_scan := self.coordinator.data.health.get("last_scan")):
            return parse_datetime(last_scan)
        return None

    @property
    def extra_state_attributes(self):
        if self.coordinator.data is not None:
            return {"providers": self.coordinator.data.health.get("providers", {})}
        return None


class DashboardSensor(RadarEntity, SensorEntity):
    _dashboard_kind: str

    @property
    def capability_attributes(self) -> dict:
        # Звичайні атрибути не потрапляють до стану, коли сенсор недоступний.
        return {**(super().capability_attributes or {}), "price_radar_kind": self._dashboard_kind}


class DealCountSensor(DashboardSensor):
    _unrecorded_attributes = frozenset({"deals", "fakes"})

    def __init__(self, coordinator: RadarCoordinator, unique_id: str, attribute: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = self._attr_translation_key = unique_id
        self._dashboard_kind = attribute

    @property
    def native_value(self):
        if self.coordinator.data is not None:
            return len(getattr(self.coordinator.data, self._dashboard_kind))
        return None

    @property
    def extra_state_attributes(self):
        if self.coordinator.data is not None:
            offers = getattr(self.coordinator.data, self._dashboard_kind)
            return {self._dashboard_kind: offers[:20] if self._dashboard_kind == "deals" else offers}
        return None


class FakeDiscountSensor(DealCountSensor):
    def __init__(self, coordinator: RadarCoordinator) -> None:
        super().__init__(coordinator, "fake_discounts", "fakes")

    @property
    def native_value(self) -> int | None:
        tracked = super().native_value
        if tracked is not None and (catalog := self.coordinator.catalog_fakes) is not None:
            return tracked + catalog.total
        return tracked

    @property
    def extra_state_attributes(self) -> dict | None:
        if (attrs := super().extra_state_attributes) is None:
            return None
        catalog = self.coordinator.catalog_fakes
        attrs["catalog_total"] = catalog.total if catalog is not None else None
        if catalog is not None:
            attrs.update(fakes=[*attrs["fakes"], *catalog.items], catalog_truncated=catalog.truncated,
                         catalog_valid_until=catalog.valid_until.isoformat())
        return attrs


class WatchSensor(DashboardSensor):
    _dashboard_kind = "watch"
    _unrecorded_attributes = frozenset({"personal_price"})
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "UAH"

    def __init__(self, coordinator: RadarCoordinator, watch_id: int) -> None:
        super().__init__(coordinator)
        self._watch_id = watch_id
        self._attr_unique_id = _watch_id(watch_id)

    @property
    def _watch(self) -> dict:
        return self.coordinator.data.watches.get(self._watch_id, {})

    @property
    def name(self) -> str | None:
        return self._watch.get("title")

    @property
    def native_value(self):
        if best := self._watch.get("best"):
            return best["price"]
        return None

    @property
    def entity_picture(self) -> str | None:
        if best := self._watch.get("best"):
            return best.get("image")
        return None

    @property
    def extra_state_attributes(self):
        watch = self._watch
        if not watch:
            return None
        best = watch.get("best")
        attributes = {"watch_id": self._watch_id, "sources": watch["sources"], "product_key": watch["product_key"],
                      "purchase": watch.get("purchase"), "promo_until": best.get("promo_until") if best else None}
        if best:
            for key in ("chain", "store_id", "price_scope", "old_price", "unit_price", "unit_price_unit",
                        "stock", "stock_qty", "conditional_offer", "last_seen", "not_found_since"):
                attributes[key] = best.get(key)
            attributes["image_url"] = best.get("image")
            attributes["product_url"] = best.get("url")
            if product_key := best.get("product_key"):
                attributes["chart_path"] = chart_path(product_key, best["store_id"])
            attributes["price_label"] = PRICE_LABEL
            if personal := best.get("personal"):
                attributes["personal_price"] = personal
            if evaluation := best.get("evaluation"):
                for key in ("verdict", "flags", "reasons", "score", "ref_price", "min_price_90d",
                            "pre_promo_min", "real_pct", "claimed_pct", "history_days"):
                    attributes[key] = evaluation.get(key)
            if store := self.coordinator.data.stores.get((best["chain"], best["store_id"])):
                attributes.update(store_name=store["name"], store_address=store["address"], distance_km=store["distance_km"])
        return attributes
