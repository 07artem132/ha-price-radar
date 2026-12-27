"""Опитування add-on'а та збереження останніх даних під час збоїв."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .bootstrap_options import PENDING as BOOTSTRAP_PENDING
from .client import AddonClient, AddonError
from .const import (
    CONF_POLL_INTERVAL, CONF_RECIPE_SENSOR, CONF_TODO_ENTITY, DEFAULT_POLL_MINUTES,
    DEFAULT_SETTINGS, DISCOVERY_OPTIONS, NAME, PRICE_LABEL,
)
from .media import card_path, chart_path
from .notifications import RadarNotifications
from .recipe_commands import RecipeCommandConsumer
from .repairs import RadarRepairs
from .shopping import ShoppingSync
from .target_delivery import PriceTargetDelivery
from .todo_writer import TodoWriter

_LOGGER = logging.getLogger(__name__)
RETRY_INTERVALS = tuple(timedelta(minutes=minutes) for minutes in (2, 5, 10, 15))
MAX_STALE = timedelta(hours=6)
SCAN_WAIT_TIMEOUT = 600


@dataclass(frozen=True, slots=True)
class RecipeSummary:
    minimum: int | float | None
    expires_at: datetime | None
    options_revision: int


@dataclass(frozen=True, slots=True)
class CatalogFakes:
    total: int
    items: list[dict]
    truncated: bool
    valid_until: datetime


@dataclass(slots=True)
class RadarData:
    health: dict
    watches: dict[int, dict]
    stores: dict[tuple[str, str], dict]
    deals: list[dict]
    fakes: list[dict]
    accounts: dict[str, dict]
    recipe_summary: RecipeSummary | None
    catalog_fakes: CatalogFakes | None = None


def _deal_details(deal: dict, stores: dict[tuple[str, str], dict]) -> dict:
    offer = deal["offer"]
    details = {
        **deal,
        "image_url": offer.get("image"),
        "product_url": offer.get("url"),
        "chart_path": chart_path(offer["product_key"], offer.get("store_id")),
        "price_label": PRICE_LABEL,
    }
    if deal.get("source") == "catalog":
        details["source_label"] = "Каталог"
    else:
        details["card_path"] = card_path(deal["id"])
    if store := stores.get((offer["chain"], offer["store_id"])):
        details.update(store_address=store["address"], distance_km=store["distance_km"])
    return details


class RadarCoordinator(DataUpdateCoordinator[RadarData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: AddonClient,
                 repairs: RadarRepairs, notifications: RadarNotifications) -> None:
        self._normal_interval = timedelta(minutes=entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_MINUTES))
        super().__init__(hass, _LOGGER, name=NAME, config_entry=entry, update_interval=self._normal_interval,
                         always_update=False)
        self.client = client
        self.repairs = repairs
        self._notifications = notifications
        self._target_delivery = PriceTargetDelivery(hass, entry, client, notifications)
        self.todo_writer = TodoWriter(hass, entry)
        self.recipe_commands = RecipeCommandConsumer(hass, entry, client, self.todo_writer)
        self._shopping = None
        self._todo_entity = None
        self._stop_shopping = None
        self._set_shopping(entry.options)
        entry.async_on_unload(self._async_stop_shopping)
        self._settings = self._discovery_options(entry.options)
        self._settings_pending = True
        self._initialize_settings = True
        self._addon_owns_discovery = False
        self._last_success = None
        self._retry = 0
        self._scan_wait: asyncio.Task[None] | None = None
        self._scan_request = 0
        self.recipe_sensor_enabled = entry.options.get(CONF_RECIPE_SENSOR, False)
        self._recipe_sensor_revision = 0
        self._catalog_epoch = 0
        self._catalog_min_policy = 0
        self._catalog_not_before: datetime | None = None
        self._catalog_latest: datetime | None = None
        self._catalog_cancel_expiry: Callable[[], None] | None = None
        entry.async_on_unload(self._async_cancel_catalog_expiry)

    @property
    def catalog_fakes(self) -> CatalogFakes | None:
        if self.data is not None and (summary := self.data.catalog_fakes) is not None:
            if summary.valid_until > dt_util.utcnow():
                return summary
        return None

    @callback
    def _async_cancel_catalog_expiry(self) -> None:
        if self._catalog_cancel_expiry is not None:
            self._catalog_cancel_expiry()
            self._catalog_cancel_expiry = None

    @callback
    def _async_expire_catalog(self, _now: datetime) -> None:
        self._catalog_cancel_expiry = None
        if self.data is not None and self.data.catalog_fakes is not None:
            self.data = replace(self.data, catalog_fakes=None)
            self.async_update_listeners()

    @callback
    def async_catalog_selection_changed(self, *, policy_revision: int | None = None) -> None:
        """Старі результати не переживають підтверджену зміну політики чи магазину."""
        self._catalog_epoch += 1
        if policy_revision is None:
            self._catalog_not_before = dt_util.utcnow()
        else:
            self._catalog_min_policy = max(self._catalog_min_policy, policy_revision)
        self._async_cancel_catalog_expiry()
        self._async_expire_catalog(dt_util.utcnow())

    @callback
    def _async_catalog_fakes(self, payload, stores: dict[tuple[str, str], dict],
                             epoch: int, requested_at: datetime) -> CatalogFakes | None:
        if epoch != self._catalog_epoch:
            return self.catalog_fakes
        if not isinstance(payload, dict):
            # Стара версія API або вимкнений збір не мають секції каталогу.
            if self._catalog_latest is not None:
                self._catalog_latest = max(self._catalog_latest, requested_at)
            return None
        observed, until, policy = payload.get("observed_at"), payload.get("valid_until"), payload.get("policy_revision")
        try:
            observed = dt_util.parse_datetime(observed) if isinstance(observed, str) else None
            until = dt_util.parse_datetime(until) if isinstance(until, str) else None
        except ValueError:
            return None
        if observed is None or observed.utcoffset() is None or type(policy) is not int:
            return None
        if (policy < self._catalog_min_policy
                or (self._catalog_not_before is not None and observed < self._catalog_not_before)
                or (self._catalog_latest is not None and observed < self._catalog_latest)):
            return self.catalog_fakes

        self._catalog_latest = observed
        self._catalog_min_policy = policy
        total, items = payload.get("total"), payload.get("items")
        if (until is None or until.utcoffset() is None or until <= dt_util.utcnow() or until <= observed
                or type(total) is not int or not isinstance(items, list) or not 0 <= len(items) <= total
                or not isinstance(payload.get("revision"), str)):
            return None
        try:
            details = [_deal_details(deal, stores) for deal in items]
        except (KeyError, TypeError, AttributeError):
            return None
        return CatalogFakes(total, details, payload.get("truncated") is True, until)

    @property
    def recipe_summary(self) -> RecipeSummary | None:
        if self.data is not None and (summary := self.data.recipe_summary) is not None:
            if summary.options_revision == self._recipe_sensor_revision:
                return summary
        return None

    async def _async_recipe_summary(self, health: dict) -> RecipeSummary | None:
        if not self.recipe_sensor_enabled or health.get("recipes_enabled") is not True:
            return None
        revision = self._recipe_sensor_revision
        try:
            payload = await self.client.async_recipe_suggestion_summary()
        except AddonError:
            return None
        if revision != self._recipe_sensor_revision:
            return None
        until = payload["expires_at"]
        return RecipeSummary(payload["minimum_uah"], dt_util.parse_datetime(until) if until else None, revision)

    @staticmethod
    def _discovery_options(options: dict) -> dict:
        return {**DEFAULT_SETTINGS, **{key: options[key] for key in DISCOVERY_OPTIONS if key in options}}

    @callback
    def _async_stop_shopping(self) -> None:
        if self._stop_shopping is not None:
            self._stop_shopping()
            self._stop_shopping = None

    @callback
    def _set_shopping(self, options: dict) -> None:
        entity = options.get(CONF_TODO_ENTITY)
        if entity == self._todo_entity:
            return
        self._async_stop_shopping()
        self._todo_entity = entity
        self._shopping = ShoppingSync(self.hass, self.client, entity) if entity else None
        if self._shopping:
            self._stop_shopping = self._shopping.async_listen(self.async_request_refresh)

    @callback
    def accept_legacy_discovery(self, settings: dict) -> None:
        self._settings = settings
        self._settings_pending = False

    async def async_options_changed(self, _hass: HomeAssistant, entry: ConfigEntry) -> None:
        options = entry.options
        enabled = options.get(CONF_RECIPE_SENSOR, False)
        if enabled != self.recipe_sensor_enabled:
            self.recipe_sensor_enabled = enabled
            self._recipe_sensor_revision += 1
            self.async_update_listeners()
        old_entity = self._todo_entity
        self.todo_writer.async_options_changed()
        self._set_shopping(options)
        self._notifications.apply_options(options)
        normal = timedelta(minutes=options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_MINUTES))
        if normal != self._normal_interval:
            self._normal_interval = normal
            if not self._retry and self._scan_wait is None:
                self.update_interval = normal
                if self._listeners:
                    self._async_unsub_refresh()
                    self._schedule_refresh()
        if not self._addon_owns_discovery:
            settings = self._discovery_options(options)
            if settings != self._settings:
                self._settings = settings
                self._settings_pending = True
                await self.async_request_refresh()
                return
        if old_entity != self._todo_entity:
            await self.async_request_refresh()

    async def async_add_watch(self, payload: dict) -> dict:
        watch = await self.client.async_add_watch(payload)
        if watch.pop("scan_pending", False):
            self.async_refresh_after_scan()
        return watch

    @callback
    def async_refresh_after_scan(self) -> None:
        self._scan_request += 1
        if self._scan_wait is None:
            self._scan_wait = self.config_entry.async_create_background_task(
                self.hass, self._async_wait_for_scan(), "price_radar_scan_refresh", eager_start=False,
            )

    async def _async_wait_for_scan(self) -> None:
        delay = 2
        try:
            async with asyncio.timeout(SCAN_WAIT_TIMEOUT):
                while True:
                    request = self._scan_request
                    try:
                        if not await self.client.async_scan_running() and request == self._scan_request:
                            break
                    except AddonError:
                        # Add-on або БД можуть відновитися ще до спливу часу очікування.
                        pass
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 30)
        except TimeoutError:
            _LOGGER.debug("Вичерпано час очікування скану")
        finally:
            self._scan_wait = None
        await self.async_request_refresh()

    async def _async_update_data(self) -> RadarData:
        await self.repairs.async_check_restart()
        try:
            health = await self.client.async_health()
            if not await self.repairs.async_check_health(health):
                raise AddonError("incompatible_addon")
            if health["database"] != "ok":
                raise AddonError("database_unavailable")
            entry = self.config_entry
            if self._settings_pending:
                sent = self._settings
                payload = {**sent, "latitude": self.hass.config.latitude, "longitude": self.hass.config.longitude}
                if self._initialize_settings:
                    self._addon_owns_discovery, scan_pending = await self.client.async_initialize_settings(payload)
                    self._initialize_settings = False
                    if self._addon_owns_discovery:
                        entry = self.config_entry
                        local = {key: value for key, value in entry.options.items() if key not in DISCOVERY_OPTIONS}
                        if local != entry.options:
                            self.hass.config_entries.async_update_entry(entry, options=local)
                else:
                    scan_pending = await self.client.async_set_settings(payload)
                    self.async_catalog_selection_changed()
                self._settings_pending = not self._addon_owns_discovery and self._settings != sent
                if scan_pending:
                    self.async_refresh_after_scan()
            # Спочатку синхронізуємо вибір мереж: не запускати архів зі старою областю.
            if (not self._settings_pending and isinstance(health.get("bootstrap"), dict)
                    and (choice := entry.data.get(BOOTSTRAP_PENDING)) is not None):
                try:
                    await self.client.async_bootstrap_choose(download=choice["download"], since=choice["since"])
                except AddonError:
                    _LOGGER.debug("Не підтверджено вибір стартового архіву; повторимо під час наступного опитування.")
                else:
                    self.hass.config_entries.async_update_entry(
                        entry, data={key: value for key, value in entry.data.items() if key != BOOTSTRAP_PENDING},
                    )
            if self._shopping:
                await self._shopping.async_sync()
            catalog_epoch, catalog_requested_at = self._catalog_epoch, dt_util.utcnow()
            watches, stores, snapshot, accounts = await asyncio.gather(
                self.client.async_watchlist(), self.client.async_stores(), self.client.async_deals(),
                self.client.async_accounts(),
            )
        except AddonError as error:
            self.update_interval = RETRY_INTERVALS[self._retry]
            self._retry = min(self._retry + 1, len(RETRY_INTERVALS) - 1)
            if self._last_success is not None:
                remaining = MAX_STALE - (dt_util.utcnow() - self._last_success)
                if remaining > timedelta(0):
                    self.update_interval = min(self.update_interval, remaining)
                    if self.data.recipe_summary is not None:
                        return replace(self.data, recipe_summary=None)
                    return self.data
            raise UpdateFailed(str(error)) from error
        self._retry = 0
        self.update_interval = self._normal_interval
        self._last_success = dt_util.utcnow()
        stores_by_id = {(store["chain"], store["store_id"]): store for store in stores["stores"]}
        deals = [_deal_details(deal, stores_by_id) for deal in snapshot["deals"]]
        fakes = [_deal_details(fake, stores_by_id) for fake in snapshot["fakes"]]
        accounts_by_chain = {account["chain"]: account for account in accounts}
        self.repairs.async_check_accounts(accounts_by_chain)
        await self._notifications.async_update(health.get("last_scan"), deals, fakes)
        await self._target_delivery.async_poll()
        recipe_summary = await self._async_recipe_summary(health)
        catalog = self._async_catalog_fakes(snapshot.get("catalog_fakes"), stores_by_id,
                                            catalog_epoch, catalog_requested_at)
        self._async_cancel_catalog_expiry()
        if catalog is not None:
            self._catalog_cancel_expiry = async_track_point_in_utc_time(
                self.hass, self._async_expire_catalog, catalog.valid_until,
            )
        return RadarData(
            health, {watch["id"]: watch for watch in watches}, stores_by_id, deals, fakes, accounts_by_chain,
            recipe_summary, catalog,
        )
