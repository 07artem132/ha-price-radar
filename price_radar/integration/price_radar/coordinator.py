"""Опитування add-on'а та збереження останніх даних під час збоїв."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import AddonClient, AddonError
from .const import (
    CONF_CITY_OVERRIDE, CONF_PICKUP_TODO_ENTITY, CONF_RADIUS_OVERRIDES, CONF_STORE_OVERRIDES, CONF_TODO_ENTITY,
    DEFAULT_SETTINGS, NAME, PRICE_LABEL,
)
from .media import card_path, chart_path
from .notifications import RadarNotifications
from .repairs import RadarRepairs
from .shopping import ShoppingSync

_LOGGER = logging.getLogger(__name__)
POLL_INTERVAL = timedelta(minutes=30)
RETRY_INTERVALS = tuple(timedelta(minutes=minutes) for minutes in (2, 5, 10, 15))
MAX_STALE = timedelta(hours=6)
SCAN_WAIT_TIMEOUT = 600


@dataclass(slots=True)
class RadarData:
    health: dict
    watches: dict[int, dict]
    stores: dict[tuple[str, str], dict]
    deals: list[dict]
    fakes: list[dict]
    accounts: dict[str, dict]


def _deal_details(deal: dict, stores: dict[tuple[str, str], dict]) -> dict:
    offer = deal["offer"]
    details = {
        **deal,
        "image_url": offer.get("image"),
        "product_url": offer.get("url"),
        "chart_path": chart_path(offer["product_key"], offer.get("store_id")),
        "card_path": card_path(deal["id"]),
        "price_label": PRICE_LABEL,
    }
    if store := stores.get((offer["chain"], offer["store_id"])):
        details.update(store_address=store["address"], distance_km=store["distance_km"])
    return details


class RadarCoordinator(DataUpdateCoordinator[RadarData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: AddonClient,
                 repairs: RadarRepairs, notifications: RadarNotifications) -> None:
        super().__init__(hass, _LOGGER, name=NAME, config_entry=entry, update_interval=POLL_INTERVAL, always_update=False)
        self.client = client
        self.repairs = repairs
        self._notifications = notifications
        todo_entity = entry.options.get(CONF_TODO_ENTITY)
        self.pickup_todo_entity = entry.options.get(CONF_PICKUP_TODO_ENTITY, todo_entity)
        self._shopping = ShoppingSync(hass, client, todo_entity) if todo_entity else None
        if self._shopping:
            self._shopping.async_listen(entry, self.async_request_refresh)
        self._settings = {key: entry.options.get(key, default) for key, default in DEFAULT_SETTINGS.items()}
        self._settings.update(
            {key: entry.options[key] for key in (CONF_CITY_OVERRIDE, CONF_RADIUS_OVERRIDES, CONF_STORE_OVERRIDES)
             if key in entry.options},
        )
        self._settings_pending = True
        self._last_success = None
        self._retry = 0
        self._scan_wait: asyncio.Task[None] | None = None
        self._scan_request = 0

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
            if self._settings_pending:
                scan_pending = await self.client.async_set_settings({
                    **self._settings, "latitude": self.hass.config.latitude, "longitude": self.hass.config.longitude,
                })
                self._settings_pending = False
                if scan_pending:
                    self.async_refresh_after_scan()
            if self._shopping:
                await self._shopping.async_sync()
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
                    return self.data
            raise UpdateFailed(str(error)) from error
        self._retry = 0
        self.update_interval = POLL_INTERVAL
        self._last_success = dt_util.utcnow()
        stores_by_id = {(store["chain"], store["store_id"]): store for store in stores["stores"]}
        deals = [_deal_details(deal, stores_by_id) for deal in snapshot["deals"]]
        fakes = [_deal_details(fake, stores_by_id) for fake in snapshot["fakes"]]
        accounts_by_chain = {account["chain"]: account for account in accounts}
        self.repairs.async_check_accounts(accounts_by_chain)
        await self._notifications.async_update(health.get("last_scan"), deals, fakes)
        return RadarData(health, {watch["id"]: watch for watch in watches}, stores_by_id, deals, fakes, accounts_by_chain)
