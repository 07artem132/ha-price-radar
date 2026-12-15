"""Опитування add-on'а та збереження останніх даних під час збоїв."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .client import AddonClient, AddonError
from .const import DEFAULT_SETTINGS, NAME
from .repairs import RadarRepairs

_LOGGER = logging.getLogger(__name__)
POLL_INTERVAL = timedelta(minutes=30)
RETRY_INTERVALS = tuple(timedelta(minutes=minutes) for minutes in (2, 5, 10, 15))
MAX_STALE = timedelta(hours=6)


@dataclass(slots=True)
class RadarData:
    health: dict
    watches: dict[int, dict]
    stores: dict[tuple[str, str], dict]


class RadarCoordinator(DataUpdateCoordinator[RadarData]):
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: AddonClient, repairs: RadarRepairs) -> None:
        super().__init__(hass, _LOGGER, name=NAME, config_entry=entry, update_interval=POLL_INTERVAL, always_update=False)
        self.client = client
        self.repairs = repairs
        self._settings = {key: entry.options.get(key, default) for key, default in DEFAULT_SETTINGS.items()}
        self._settings_pending = True
        self._last_success = None
        self._retry = 0

    async def _async_update_data(self) -> RadarData:
        await self.repairs.async_check_restart()
        try:
            health = await self.client.async_health()
            if not await self.repairs.async_check_health(health):
                raise AddonError("incompatible_addon")
            if health["database"] != "ok":
                raise AddonError("database_unavailable")
            if self._settings_pending:
                await self.client.async_set_settings({
                    **self._settings, "latitude": self.hass.config.latitude, "longitude": self.hass.config.longitude,
                })
                self._settings_pending = False
            watches, stores = await asyncio.gather(self.client.async_watchlist(), self.client.async_stores())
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
        return RadarData(health, {watch["id"]: watch for watch in watches},
                         {(store["chain"], store["store_id"]): store for store in stores["stores"]})
