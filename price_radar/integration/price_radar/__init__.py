"""Інтеграція Цінового радара для Home Assistant."""

from homeassistant.components import frontend, persistent_notification
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_URL, EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import llm
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration

from .accounts import account_panel_url
from .assistant import RadarAPI
from .catalog_access import CatalogAccessView, CatalogProfileView, CatalogView
from .client import async_get_client
from .const import DOMAIN, RESTART_NOTIFICATION
from .coordinator import RadarCoordinator
from .media_view import MediaView
from .notifications import RadarNotifications, notification_store
from .repairs import RadarRepairs
from .services import async_register_services
from .target_delivery import target_delivery_store

PLATFORMS = [Platform.SENSOR]
_CARD_PATH = "/price_radar_static/price-radar-card.js"
type RadarConfigEntry = ConfigEntry[RadarCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    async_register_services(hass)
    hass.http.register_view(MediaView(hass))
    hass.http.register_view(CatalogView(hass))
    hass.http.register_view(CatalogProfileView(hass))
    hass.http.register_view(CatalogAccessView(hass))
    integration = await async_get_integration(hass, DOMAIN)
    card_file = integration.file_path / "frontend" / "price-radar-card.js"
    await hass.http.async_register_static_paths([StaticPathConfig(_CARD_PATH, str(card_file), True)])
    frontend.add_extra_js_url(hass, f"{_CARD_PATH}?v={integration.manifest['version']}")
    return True


async def async_setup_entry(hass: HomeAssistant, entry: RadarConfigEntry) -> bool:
    integration = await async_get_integration(hass, DOMAIN)
    repairs = RadarRepairs(
        hass, entry.entry_id, integration.file_path / "manifest.json", integration.manifest["version"],
        f"{account_panel_url(entry)}/accounts",
    )
    await repairs.async_load()
    client = async_get_client(hass, entry.data[CONF_URL])
    notifications = RadarNotifications(hass, entry.entry_id, entry.options, client)
    await notifications.async_load()
    coordinator = RadarCoordinator(hass, entry, client, repairs, notifications)
    entry.runtime_data = coordinator
    entry.async_on_unload(entry.add_update_listener(coordinator.async_options_changed))

    @callback
    def on_notification(event, notifications) -> None:
        if event != persistent_notification.UpdateType.REMOVED and RESTART_NOTIFICATION in notifications:
            entry.async_create_background_task(hass, repairs.async_check_restart(), "price_radar_restart_check")

    entry.async_on_unload(persistent_notification.async_register_callback(hass, on_notification))
    await coordinator.async_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(llm.async_register_api(hass, RadarAPI(hass, entry.entry_id, coordinator)))

    async def stop_commands(_event) -> None:
        await coordinator.recipe_commands.async_stop()

    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, stop_commands))
    coordinator.recipe_commands.async_start()
    return True


async def async_unload_entry(hass: HomeAssistant, entry: RadarConfigEntry) -> bool:
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.recipe_commands.async_stop()
    entry.runtime_data.repairs.async_clear()
    return True


async def async_remove_entry(hass: HomeAssistant, entry: RadarConfigEntry) -> None:
    await Store(hass, 1, f"{DOMAIN}.{entry.entry_id}.database").async_remove()
    await notification_store(hass, entry.entry_id).async_remove()
    await target_delivery_store(hass, entry.entry_id).async_remove()
