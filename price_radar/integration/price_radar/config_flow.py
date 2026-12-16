"""Виявлення add-on'а й налаштування підключення."""

from string import punctuation

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.todo.const import DOMAIN as TODO_DOMAIN
from homeassistant.const import CONF_URL
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector, translation
from homeassistant.helpers.service_info.hassio import HassioServiceInfo
from yarl import URL

from .accounts import ACCOUNT_CHAINS, CONF_ADDON_SLUG, account_panel_url
from .client import AddonClient, AddonError, addon_url, async_get_client
from .const import (
    CONF_CHAINS, CONF_CITY_OVERRIDE, CONF_MIN_REAL_DISCOUNT, CONF_NOTIFY_TARGET, CONF_PICKUP_TODO_ENTITY,
    CONF_QUIET_HOURS, CONF_RADIUS_KM, CONF_RADIUS_OVERRIDES, CONF_STORE_OVERRIDES, CONF_TODO_ENTITY,
    DEFAULT_QUIET_HOURS, DEFAULT_SETTINGS, DOMAIN, NAME,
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
    _addon_slug: str | None = None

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
        self._addon_slug = discovery_info.slug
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
            data = {CONF_URL: self._url}
            if self._addon_slug:
                data[CONF_ADDON_SLUG] = self._addon_slug
            return self.async_create_entry(title=NAME, data=data, options=user_input)
        return self.async_show_form(step_id="settings", data_schema=_settings_schema(self.hass, self._chains, {}))

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PriceRadarOptionsFlow()


_NEED = "need"
_NEAREST = "nearest"
_RECEIPT_TITLE_ESCAPE = str.maketrans({symbol: f"\\{symbol}" for symbol in punctuation})


def _choice(value: str, label: str) -> selector.SelectOptionDict:
    return {"value": value, "label": label}


def _alternatives(watch: dict) -> list[dict]:
    return watch.get("candidates" if watch["kind"] == "need" else "matches", [])


def _watch_choice(watch: dict) -> selector.SelectOptionDict:
    ref = "потреба" if watch["kind"] == "need" else watch["product_key"]
    return _choice(str(watch["id"]), f"{watch['title']} ({ref})")


class PriceRadarOptionsFlow(config_entries.OptionsFlowWithReload):
    """Керує стеженнями, магазинами й налаштуваннями."""

    @property
    def _client(self) -> AddonClient:
        if coordinator := getattr(self.config_entry, "runtime_data", None):
            return coordinator.client
        return async_get_client(self.hass, self.config_entry.data[CONF_URL])

    def _save_options(self, **options):
        return self.async_create_entry(data={**self.config_entry.options, **options})

    async def _refresh_data(self):
        if coordinator := getattr(self.config_entry, "runtime_data", None):
            await coordinator.async_refresh()

    async def _refresh_watches(self):
        await self._refresh_data()
        return self.async_create_entry(data=None)

    def _select(self, step, field, choices, *, default=vol.UNDEFINED, errors=None, description_placeholders=None):
        schema = vol.Schema({vol.Required(field, default=default): selector.SelectSelector(
            selector.SelectSelectorConfig(options=choices, mode=selector.SelectSelectorMode.DROPDOWN),
        )})
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors,
                                    description_placeholders=description_placeholders)

    async def async_step_init(self, user_input=None):
        return self.async_show_menu(
            step_id="init",
            menu_options=["add_watch", "remove_watch", "reject_match", "import_receipt", "stores", "accounts", "settings"],
        )

    async def async_step_accounts(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(data=None)
        try:
            states = {account["chain"]: account["state"] for account in await self._client.async_accounts()}
        except AddonError:
            return self.async_abort(reason="cannot_connect")

        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "entity", [DOMAIN])
        placeholders = {"panel_url": account_panel_url(self.config_entry)}
        for chain in ACCOUNT_CHAINS:
            state = states.get(chain, "needs_login")
            placeholders[chain] = strings[f"component.{DOMAIN}.entity.sensor.account.state.{state}"]
        return self.async_show_form(
            step_id="accounts", last_step=True,
            description_placeholders=placeholders,
        )

    async def async_step_settings(self, user_input=None):
        if user_input is not None:
            options = {key: value for key, value in self.config_entry.options.items()
                       if key not in (CONF_TODO_ENTITY, CONF_PICKUP_TODO_ENTITY)}
            return self.async_create_entry(data={**options, **user_input})
        try:
            chains = await self._client.async_chains()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        return self.async_show_form(
            step_id="settings", data_schema=_settings_schema(self.hass, chains, self.config_entry.options),
        )

    async def async_step_add_watch(self, user_input=None):
        errors = {}
        if user_input is not None:
            if query := user_input["query"].strip():
                try:
                    client = self._client
                    result = await client.async_search(query)
                    names = {chain["id"]: chain["name"] for chain in await client.async_chains()} if result["offers"] else {}
                except AddonError:
                    errors["base"] = "cannot_connect"
                else:
                    self._query = query
                    offers = {offer["product_key"]: offer for offer in result["offers"]}
                    self._offers = [_choice(_NEED, f"Будь-який товар: {query}")]
                    for key, offer in offers.items():
                        chain = names.get(offer["chain"], offer["chain"])
                        self._offers.append(_choice(key, f"{offer['title']} — {offer['price']:.2f} ₴ ({chain})"))
                    return await self.async_step_choose_product()
            else:
                errors["query"] = "invalid_query"
        schema = vol.Schema({vol.Required("query"): selector.TextSelector()})
        return self.async_show_form(step_id="add_watch", data_schema=schema, errors=errors)

    async def async_step_choose_product(self, user_input=None):
        errors = {}
        if user_input is not None:
            key = user_input["product_key"]
            payload = {"kind": "need", "query": self._query} if key == _NEED else {"kind": "product", "product_key": key}
            try:
                coordinator = getattr(self.config_entry, "runtime_data", None)
                await (coordinator or self._client).async_add_watch(payload)
            except AddonError:
                errors["base"] = "cannot_update_watch"
            else:
                return await self._refresh_watches()
        return self._select("choose_product", "product_key", self._offers, errors=errors)

    async def async_step_remove_watch(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                await self._client.async_remove_watch(int(user_input["watch_id"]))
            except AddonError:
                errors["base"] = "cannot_update_watch"
            else:
                return await self._refresh_watches()
        else:
            try:
                self._watches = await self._client.async_watchlist()
            except AddonError:
                return self.async_abort(reason="cannot_connect")
        if not self._watches:
            return self.async_abort(reason="no_watches")
        return self._select("remove_watch", "watch_id", [_watch_choice(watch) for watch in self._watches], errors=errors)

    async def async_step_reject_match(self, user_input=None):
        if user_input is not None:
            self._watch = self._with_alternatives[user_input["watch_id"]]
            return await self.async_step_choose_match()
        try:
            watches = await self._client.async_watchlist()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        self._with_alternatives = {str(watch["id"]): watch for watch in watches if _alternatives(watch)}
        if not self._with_alternatives:
            return self.async_abort(reason="no_matches")
        return self._select("reject_match", "watch_id", [_watch_choice(watch) for watch in self._with_alternatives.values()])

    async def async_step_choose_match(self, user_input=None):
        errors = {}
        if user_input is not None:
            try:
                await self._client.async_reject_match(self._watch["id"], user_input["product_key"])
            except AddonError:
                errors["base"] = "cannot_update_watch"
            else:
                return await self._refresh_watches()
        choices = [_choice(item["product_key"], f"{item['title']} ({item['product_key']})")
                   for item in _alternatives(self._watch)]
        return self._select("choose_match", "product_key", choices, errors=errors)

    async def async_step_import_receipt(self, user_input=None):
        errors = {}
        if user_input is not None:
            payload = {key: value for key in ("text", "url") if (value := user_input.get(key, "").strip())}
            if len(payload) != 1:
                errors["base"] = "invalid_receipt_input"
            else:
                try:
                    result = await self._client.async_import_receipt(payload)
                except AddonError:
                    errors["base"] = "cannot_import_receipt"
                else:
                    await self._refresh_data()
                    lines = []
                    for item in result["items"]:
                        title = " ".join(item["title"].splitlines()).translate(_RECEIPT_TITLE_ESCAPE)
                        qty = str(item["qty"]).removesuffix(".0")
                        lines.append(f"- {title} — {qty} × {item['price']:.2f} ₴ = {item['total']:.2f} ₴")
                    return self.async_show_form(
                        step_id="receipt_duplicate" if result["duplicate"] else "receipt_summary",
                        data_schema=vol.Schema({}),
                        description_placeholders={"items": "\n".join(lines)},
                        last_step=True,
                    )
        schema = vol.Schema({
            vol.Optional("text"): selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            vol.Optional("url"): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.URL)),
        })
        return self.async_show_form(step_id="import_receipt", data_schema=schema, errors=errors)

    async def async_step_receipt_summary(self, user_input=None):
        return self.async_create_entry(data=None)

    async def async_step_receipt_duplicate(self, user_input=None):
        return self.async_create_entry(data=None)

    async def async_step_stores(self, user_input=None):
        return self.async_show_menu(step_id="stores", menu_options=["city", "store_chain"])

    async def async_step_city(self, user_input=None):
        current = self.config_entry.options.get(CONF_CITY_OVERRIDE)
        if user_input is not None:
            city = user_input[CONF_CITY_OVERRIDE].strip() or None
            if city != current:
                return self._save_options(city_override=city, store_overrides={})
            return self.async_create_entry(data=None)
        schema = vol.Schema({vol.Optional(CONF_CITY_OVERRIDE, default=current or ""): selector.TextSelector()})
        return self.async_show_form(step_id="city", data_schema=schema)

    async def async_step_store_chain(self, user_input=None):
        if user_input is not None:
            self._chain = user_input["chain"]
            return await self.async_step_choose_store()
        try:
            chains = await self._client.async_chains()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        return self._select("store_chain", "chain", [_choice(chain["id"], chain["name"]) for chain in chains])

    async def async_step_choose_store(self, user_input=None):
        options = self.config_entry.options
        radius_overrides = options.get(CONF_RADIUS_OVERRIDES, {})
        if user_input is not None:
            overrides = options.get(CONF_STORE_OVERRIDES, {}).copy()
            store = user_input["store_id"]
            if store == _NEAREST:
                overrides.pop(self._chain, None)
            else:
                overrides[self._chain] = store.removeprefix("store:")
            changes = {CONF_STORE_OVERRIDES: overrides}
            radius = user_input.get("chain_radius_km")
            if radius is not None or self._chain in radius_overrides:
                updated_radii = radius_overrides.copy()
                if radius is None:
                    updated_radii.pop(self._chain)
                else:
                    updated_radii[self._chain] = radius
                changes[CONF_RADIUS_OVERRIDES] = updated_radii
            return self._save_options(**changes)
        try:
            stores = (await self._client.async_stores(chain=self._chain, all_stores=True))["stores"]
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        override = radius_overrides.get(self._chain)
        radius = override if override is not None else options.get(CONF_RADIUS_KM, DEFAULT_SETTINGS[CONF_RADIUS_KM])
        placeholders = {"radius_km": f"{radius:g}"}
        # `missing` не описує радіус: ручний вибір може бути поза ним, а `all=true` не заповнює це поле.
        label = "nearest" if any(store["distance_km"] <= radius for store in stores) else "nearest_unavailable"
        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
        auto_label = strings[f"component.{DOMAIN}.selector.store_selection.options.{label}"].format(**placeholders)
        choices = [_choice(_NEAREST, auto_label)]
        selected = _NEAREST
        for store in stores:
            store_id = f"store:{store['store_id']}"
            choices.append(_choice(store_id, f"{store['name']} — {store['address']} ({store['distance_km']:.2f} км)"))
            if store["manual"]:
                selected = store_id
        schema = vol.Schema({
            vol.Required("store_id", default=selected): selector.SelectSelector(
                selector.SelectSelectorConfig(options=choices, mode=selector.SelectSelectorMode.DROPDOWN),
            ),
            vol.Optional("chain_radius_km", description={"suggested_value": override} if override is not None else None):
                selector.NumberSelector(selector.NumberSelectorConfig(
                    min=1, max=50, step="any", mode=selector.NumberSelectorMode.BOX,
                )),
        })
        return self.async_show_form(step_id="choose_store", data_schema=schema, description_placeholders=placeholders)
