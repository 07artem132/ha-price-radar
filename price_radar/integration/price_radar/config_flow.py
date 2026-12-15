"""Виявлення add-on'а й налаштування підключення."""

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.todo.const import DOMAIN as TODO_DOMAIN
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from yarl import URL

from .client import AddonError, addon_url, async_get_client
from .const import (
    CONF_CHAINS, CONF_MIN_REAL_DISCOUNT, CONF_NOTIFY_TARGET, CONF_PICKUP_TODO_ENTITY, CONF_QUIET_HOURS,
    CONF_RADIUS_KM, CONF_TODO_ENTITY, DEFAULT_QUIET_HOURS, DEFAULT_SETTINGS, DOMAIN, NAME,
)
from .notifications import default_notify_target


def _todo_selection(key: str, value: str | None) -> vol.Optional:
    return vol.Optional(key, description={"suggested_value": value} if value else None)


def _settings_schema(hass: HomeAssistant, chains: list[dict], options: dict) -> vol.Schema:
    defaults = {**DEFAULT_SETTINGS, **options}
    target = options.get(CONF_NOTIFY_TARGET, default_notify_target(hass))
    targets = set(hass.states.async_entity_ids("notify"))
    targets.update(f"notify.{service}" for service in hass.services.async_services_for_domain("notify")
                   if service != "send_message")
    targets.add(target)
    target_choices = [{"value": item, "label": item or "—"} for item in sorted(targets | {""})]
    hours = {**DEFAULT_QUIET_HOURS, **options.get(CONF_QUIET_HOURS, {})}
    return vol.Schema({
        vol.Required(CONF_RADIUS_KM, default=defaults[CONF_RADIUS_KM]): selector.NumberSelector(
            selector.NumberSelectorConfig(min=1, max=50, step=0.5, unit_of_measurement="км",
                                          mode=selector.NumberSelectorMode.BOX)
        ),
        vol.Optional(CONF_CHAINS, default=defaults[CONF_CHAINS]): selector.SelectSelector(
            selector.SelectSelectorConfig(
                options=[{"value": chain["id"], "label": chain["name"]} for chain in chains], multiple=True,
            )
        ),
        vol.Required(CONF_MIN_REAL_DISCOUNT, default=defaults[CONF_MIN_REAL_DISCOUNT]): selector.NumberSelector(
            selector.NumberSelectorConfig(min=0, max=100, step=1, unit_of_measurement="%",
                                          mode=selector.NumberSelectorMode.BOX)
        ),
        vol.Optional(CONF_NOTIFY_TARGET, default=target): selector.SelectSelector(
            selector.SelectSelectorConfig(options=target_choices, mode=selector.SelectSelectorMode.DROPDOWN)
        ),
        vol.Optional(CONF_QUIET_HOURS, default=hours): section(vol.Schema({
            vol.Required(key, default=value): selector.TimeSelector() for key, value in hours.items()
        })),
        _todo_selection(CONF_TODO_ENTITY, options.get(CONF_TODO_ENTITY)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=TODO_DOMAIN),
        ),
        _todo_selection(CONF_PICKUP_TODO_ENTITY, options.get(CONF_PICKUP_TODO_ENTITY)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=TODO_DOMAIN),
        ),
    })


class PriceRadarConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Налаштовує один екземпляр Цінового радара."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        errors = {}
        if user_input is not None:
            try:
                self._url = addon_url(user_input[CONF_URL])
            except AddonError:
                errors[CONF_URL] = "invalid_url"
            else:
                try:
                    self._chains = await self._async_probe()
                except AddonError:
                    errors["base"] = "cannot_connect"
                else:
                    await self.async_set_unique_id(DOMAIN)
                    self._abort_if_unique_id_configured()
                    return await self.async_step_settings()
        return self.async_show_form(
            step_id="user", data_schema=vol.Schema({vol.Required(CONF_URL): str}), errors=errors,
        )

    async def async_step_hassio(self, discovery_info: HassioServiceInfo):
        if self._async_current_entries():
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        self._url = str(URL.build(scheme="http", host=discovery_info.config["host"], port=discovery_info.config["port"]))
        self.context["title_placeholders"] = {"name": NAME}
        return await self.async_step_hassio_confirm()

    async def async_step_hassio_confirm(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                self._chains = await self._async_probe()
            except AddonError:
                errors["base"] = "cannot_connect"
            else:
                return await self.async_step_settings()
        return self.async_show_form(step_id="hassio_confirm", errors=errors)

    async def _async_probe(self) -> list[dict]:
        client = async_get_client(self.hass, self._url)
        await client.async_health()
        return await client.async_chains()

    async def async_step_settings(self, user_input=None):
        if user_input is not None:
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=NAME, data={CONF_URL: self._url}, options=user_input)
        return self.async_show_form(step_id="settings", data_schema=_settings_schema(self.hass, self._chains, {}))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PriceRadarOptionsFlow()


class PriceRadarOptionsFlow(config_entries.OptionsFlowWithReload):
    """Дозволяє змінити параметри пошуку та сповіщень."""

    async def async_step_init(self, user_input=None):
        entry = self.config_entry
        if user_input is not None:
            options = {key: value for key, value in entry.options.items()
                       if key not in (CONF_TODO_ENTITY, CONF_PICKUP_TODO_ENTITY)}
            return self.async_create_entry(data={**options, **user_input})
        try:
            chains = await async_get_client(self.hass, entry.data[CONF_URL]).async_chains()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        return self.async_show_form(
            step_id="init", data_schema=_settings_schema(self.hass, chains, entry.options),
        )
