"""Виявлення add-on'а й налаштування підключення."""

import re
from math import isfinite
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

from . import bootstrap_options, catalog_options
from .accounts import ACCOUNT_CHAINS, CONF_ADDON_SLUG, account_panel_url
from .client import AddonClient, AddonError, AddonResponseError, addon_url, async_get_client
from .const import (
    CONF_CHAINS, CONF_CITY_OVERRIDE, CONF_MIN_REAL_DISCOUNT, CONF_NOTIFY_REPEAT_DAYS, CONF_NOTIFY_TARGET,
    CONF_PICKUP_TODO_ENTITY, CONF_POLL_INTERVAL, CONF_QUIET_HOURS, CONF_RADIUS_KM, CONF_RADIUS_OVERRIDES,
    CONF_RECIPE_SENSOR, CONF_STORE_OVERRIDES, CONF_TODO_ENTITY, DEFAULT_NOTIFY_REPEAT_DAYS, DEFAULT_POLL_MINUTES,
    DEFAULT_QUIET_HOURS, DEFAULT_SETTINGS, DISCOVERY_OPTIONS, DOMAIN, MAX_NOTIFY_REPEAT_DAYS, NAME,
)
from .notifications import default_notify_target
from .settings import (
    ADDON_FIELDS, CHAINS, HISTORY_RETENTION, LOCAL_FIELDS, RECIPE_CRITERIA, RECIPE_INTEGER_LIMITS, RECIPE_POLICY_FIELDS,
    RETENTION_LIMITS as _RETENTION_LIMITS, chain_rows, effective_rows, local_settings, pending_days,
)
from .todo_writer import TODO_KINDS, todo_target


def _todo_selection(key: str, value: str | None) -> vol.Optional:
    return vol.Optional(key, description={"suggested_value": value} if value else None)


def _notification_fields(hass: HomeAssistant, options: dict) -> dict:
    target = options.get(CONF_NOTIFY_TARGET, default_notify_target(hass))
    targets = set(hass.states.async_entity_ids("notify"))
    targets.update(f"notify.{service}" for service in hass.services.async_services_for_domain("notify")
                   if service != "send_message")
    targets.add(target)
    target_choices = [{"value": item, "label": item or "—"} for item in sorted(targets | {""})]
    hours = {**DEFAULT_QUIET_HOURS, **options.get(CONF_QUIET_HOURS, {})}
    return {
        vol.Optional(CONF_NOTIFY_TARGET, default=target): selector.SelectSelector(
            selector.SelectSelectorConfig(options=target_choices, mode=selector.SelectSelectorMode.DROPDOWN)
        ),
        vol.Optional(CONF_QUIET_HOURS, default=hours): section(vol.Schema({
            vol.Required(key, default=value): selector.TimeSelector() for key, value in hours.items()
        })),
    }


def _settings_schema(hass: HomeAssistant, chains: list[dict], options: dict) -> vol.Schema:
    defaults = {**DEFAULT_SETTINGS, **options}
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
        **_notification_fields(hass, options),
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
        health = await client.async_health()
        self._bootstrap_supported = isinstance(health.get("bootstrap"), dict)
        return await client.async_chains()

    async def async_step_settings(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="settings", data_schema=_settings_schema(self.hass, self._chains, {}))
        self._initial_settings = user_input
        if not self._bootstrap_supported:
            return self._finish_settings()
        self._archive_since = None
        await self._preview_archive()
        return await self.async_step_bootstrap_archive()

    async def _preview_archive(self) -> None:
        client = async_get_client(self.hass, self._url)
        chains = self._initial_settings.get(CONF_CHAINS) or [row["id"] for row in self._chains]
        try:
            self._archive_preview = await client.async_bootstrap_preview(chains, since=self._archive_since)
        except AddonError:
            self._archive_preview = {**bootstrap_options.UNAVAILABLE, "since": self._archive_since}

    def _finish_settings(self, archive: dict | None = None):
        self._abort_if_unique_id_configured()
        data = {CONF_URL: self._url}
        if self._addon_slug:
            data[CONF_ADDON_SLUG] = self._addon_slug
        if archive is not None:
            data[bootstrap_options.PENDING] = archive
        return self.async_create_entry(title=NAME, data=data, options=self._initial_settings)

    async def async_step_bootstrap_archive(self, user_input=None):
        errors = {}
        if user_input is not None:
            download = user_input.get("download", True)
            since = user_input.get("since") or None
            if not download:
                return self._finish_settings({"download": False, "since": None})
            if not bootstrap_options.valid_since(since):
                errors["since"] = "invalid_bootstrap_since"
            elif since != self._archive_since:
                self._archive_since = since
                await self._preview_archive()
            else:
                return self._finish_settings({"download": True, "since": since})
        return self.async_show_form(
            step_id=bootstrap_options.STEP, data_schema=bootstrap_options.first_schema(user_input or {}),
            description_placeholders=await bootstrap_options.placeholders(self.hass, self._archive_preview), errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return PriceRadarOptionsFlow()


_NEED = "need"
_NEAREST = "nearest"
_RECEIPT_TITLE_ESCAPE = str.maketrans({symbol: f"\\{symbol}" for symbol in punctuation})
_SCAN_TIME = re.compile(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]")
_ACCOUNT_SYNC_DAYS = "account_sync_days"
_ACCOUNT_SYNC_OVERRIDES = f"{_ACCOUNT_SYNC_DAYS}_overrides"
_PLAN_STEPS = ("plan_mode", "plan_max_stores", "plan_max_distance_km", "plan_store_penalty_uah",
               "plan_deals_premium_pct", "plan_max_overbuy_ratio", "conditional_explanations_enabled")
SETTINGS_GROUPS = {
    "scanning": ("scan_global", "scan_chain", "poll_interval", "need_interval", "candidate_global", "candidate_chain",
                 "scan_networks", "stores", "local_lists"),
    "discounts": ("discount_global", "discount_chain", "promotion_evidence", "package_history"),
    "pickup_plan": _PLAN_STEPS,
    "notifications": (),
    "retention": (),
    "catalog": ("catalog_global", "catalog_chain", "catalog_scope"),
    "account_settings": ("account_sync_global", "account_sync_chain", "accounts"),
    "recipes": (*RECIPE_POLICY_FIELDS, CONF_RECIPE_SENSOR, "recipe_panel"),
}
_POLICY_NUMBERS = {
    "min_real_discount": (0, 100, "any", "%"),
    "need_match_interval_days": (7, 30, 1, "днів"),
    "need_candidate_limit": (1, 5, 1, ""),
    "plan_max_stores": (1, 3, 1, ""),
    "plan_max_distance_km": (0, 100, "any", "км"),
    "plan_store_penalty_uah": (0, 1000, "any", "грн"),
    "plan_deals_premium_pct": (0, 100, "any", "%"),
    "plan_max_overbuy_ratio": (1, 5, "any", "×"),
}


def _choice(value: str, label: str) -> selector.SelectOptionDict:
    return {"value": value, "label": label}


def _days_selector(maximum: int) -> selector.NumberSelector:
    return selector.NumberSelector(selector.NumberSelectorConfig(
        min=1, max=maximum, step=1, mode=selector.NumberSelectorMode.BOX,
    ))


def _whole_days(value: object, maximum: int) -> bool:
    return type(value) in (int, float) and 1 <= value <= maximum and int(value) == value


def _feature_display(key, value, selectors):
    if type(value) is bool:
        label = "on" if value else "off"
    elif key == "recipe_chains":
        if value:
            return ", ".join(value)
        label = "inherit_chains" if value is None else "no_chains"
    elif key == "recipe_criterion":
        label = value
    else:
        return str(value)
    return selectors[f"component.{DOMAIN}.selector.recipe_value.options.{label}"]


def _alternatives(watch: dict) -> list[dict]:
    return watch.get("candidates" if watch["kind"] == "need" else "matches", [])


def _watch_choice(watch: dict) -> selector.SelectOptionDict:
    ref = "потреба" if watch["kind"] == "need" else watch["product_key"]
    return _choice(str(watch["id"]), f"{watch['title']} ({ref})")


class PriceRadarOptionsFlow(config_entries.OptionsFlow):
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
        placeholders = {"panel_url": f"{account_panel_url(self.config_entry)}/accounts"}
        for chain in ACCOUNT_CHAINS:
            state = states.get(chain, "needs_login")
            placeholders[chain] = strings[f"component.{DOMAIN}.entity.sensor.account.state.{state}"]
        return self.async_show_form(
            step_id="accounts", last_step=True,
            description_placeholders=placeholders,
        )

    async def async_step_settings(self, user_input=None):
        return self.async_show_menu(step_id="settings", menu_options=[
            *SETTINGS_GROUPS, bootstrap_options.STEP, "products_enabled", "price_targets_enabled",
            "reset_settings", "settings_back",
        ])

    async def async_step_bootstrap_archive(self, user_input=None):
        submitted = user_input or {}
        action = submitted.get("action")
        if action == "keep":
            return self.async_create_entry(data=None)
        since = submitted.get("since") or None
        errors = {}
        try:
            if action == "start" and not bootstrap_options.valid_since(since):
                errors["since"] = "invalid_bootstrap_since"
                status = await self._client.async_bootstrap_status()
            elif action == "start":
                status = await self._client.async_bootstrap_start(since)
            elif action == "stop":
                status = await self._client.async_bootstrap_stop()
            elif action == "resume":
                status = await self._client.async_bootstrap_resume()
            elif action == "refresh":
                status = await self._client.async_bootstrap_refresh()
            else:
                status = await self._client.async_bootstrap_status()
        except AddonError as error:
            if isinstance(error, AddonResponseError) and error.reason == "invalid_since":
                errors["since"] = "invalid_bootstrap_since"
            else:
                errors["base"] = "cannot_connect"
            status = bootstrap_options.UNAVAILABLE
        return self.async_show_form(
            step_id=bootstrap_options.STEP,
            data_schema=bootstrap_options.options_schema(status.get("since"), submitted if errors else {}),
            description_placeholders=await bootstrap_options.placeholders(self.hass, status), errors=errors,
        )

    _catalog_policy = None

    async def async_step_catalog(self, user_input=None):
        return self.async_show_menu(step_id="catalog", menu_options=[*SETTINGS_GROUPS["catalog"], "settings"])

    async def async_step_catalog_scope(self, user_input=None):
        if user_input is not None:
            return await self.async_step_catalog()
        return self.async_show_form(
            step_id="catalog_scope", description_placeholders={"panel_url": account_panel_url(self.config_entry)},
        )

    async def async_step_catalog_chain(self, user_input=None):
        if user_input is not None:
            self._catalog_chain = user_input["chain"]
            return await self.async_step_catalog_chain_field()
        try:
            chains = await self._client.async_chains()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        return self._select("catalog_chain", "chain", [_choice(chain["id"], chain["name"]) for chain in chains])

    async def async_step_catalog_chain_field(self, user_input=None):
        return await self._catalog_choose_field(
            "catalog_chain_field", catalog_options.CATALOG_CHAIN_FIELDS, self._catalog_chain, user_input,
        )

    async def async_step_catalog_global(self, user_input=None):
        return await self._catalog_choose_field("catalog_global", catalog_options.CATALOG_FIELDS, None, user_input)

    async def _catalog_choose_field(self, step, keys, chain, user_input):
        if user_input is None:
            return self.async_show_form(step_id=step, data_schema=vol.Schema({
                vol.Required("field"): selector.SelectSelector(selector.SelectSelectorConfig(
                    options=list(keys), translation_key="catalog_field", mode=selector.SelectSelectorMode.DROPDOWN,
                )),
            }))
        self._catalog_field = user_input["field"]
        self._catalog_chain = chain
        return await self._catalog_edit_form()

    def _catalog_current(self):
        policy = self._catalog_policy
        if policy is None:
            return None
        owner = policy["global"] if self._catalog_chain is None else policy["chains"].get(self._catalog_chain, {})
        return owner.get(self._catalog_field)

    async def _catalog_edit_form(self, errors=None, *, submitted=None, rejection=None, refresh=True):
        errors = dict(errors or {})
        if refresh:
            try:
                self._catalog_policy = await self._client.async_settings()
            except AddonError as error:
                self._catalog_policy = None
                errors.setdefault("base", ("unsupported_settings" if str(error) == "unsupported_settings"
                                           else "cannot_confirm_settings"))
        key, chain = self._catalog_field, self._catalog_chain
        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
        prefix = f"component.{DOMAIN}.selector"
        schema = None
        current, source = "—", "—"
        if effective := self._catalog_current():
            values = self._catalog_policy["values"]
            explicit = values.get(key) if chain is None else values.get(f"{key}_overrides", {}).get(chain)
            value = effective["value"]
            inherit = explicit is None if submitted is None else submitted.get("inherit", False)
            schema = catalog_options.edit_schema(key, value, inherit, submitted)
            source = strings[f"{prefix}.settings_source.options.{effective['source']}"]
            if key == catalog_options.WINDOW:
                current = "–".join(value)
            elif type(value) is bool:
                current = strings[f"{prefix}.recipe_value.options.{'on' if value else 'off'}"]
            elif key == catalog_options.RETENTION:
                current = self._retention_display(value)
            else:
                current = str(value)
        else:
            errors.setdefault("base", "unsupported_settings")
        refusal = ""
        if rejection:
            reason = strings.get(f"{prefix}.catalog_refusal.options.{rejection.reason}", rejection.reason)
            label = strings.get(f"{prefix}.catalog_field.options.{rejection.field.removesuffix('_overrides')}",
                                rejection.field)
            refusal = ": ".join(part for part in (label, reason) if part)
        return self.async_show_form(
            step_id="catalog_edit", data_schema=schema, errors=errors,
            description_placeholders={
                "field": strings[f"{prefix}.catalog_field.options.{key}"], "chain": chain or "—",
                "current": current, "source": source, "refusal": refusal,
            },
        )

    async def async_step_catalog_edit(self, user_input=None):
        if user_input is None:
            return await self._catalog_edit_form()
        if not (effective := self._catalog_current()):
            return await self.async_step_catalog()
        key = self._catalog_field
        try:
            value = catalog_options.edit_value(key, user_input)
        except ValueError as error:
            return await self._catalog_edit_form({"base": str(error)}, submitted=user_input, refresh=False)
        changes = catalog_options.policy_patch(self._catalog_policy, key, self._catalog_chain, value)
        if not changes:
            return self.async_create_entry(data=None)
        current = effective["value"]
        if key == catalog_options.RETENTION and type(value) is int and (current == "unlimited" or value < current):
            self._catalog_preview = (changes, current, value, user_input)
            return await self.async_step_catalog_retention_confirm()
        return await self._save_catalog(changes, user_input)

    async def async_step_catalog_retention_confirm(self, user_input=None):
        changes, current, target, submitted = self._catalog_preview
        if user_input is not None:
            self._catalog_preview = None
            if user_input["confirm"]:
                return await self._save_catalog(changes, submitted, {catalog_options.RETENTION: target})
            return await self._catalog_edit_form(submitted=submitted, refresh=False)
        return self.async_show_form(
            step_id="catalog_retention_confirm",
            data_schema=vol.Schema({vol.Required("confirm", default=False): selector.BooleanSelector()}),
            description_placeholders={"current": self._retention_display(current), "target": str(target)},
        )

    async def _save_catalog(self, changes, submitted, confirmation=None):
        try:
            confirmed = await self._client.async_write_policy(self._catalog_policy, changes,
                                                              confirm_retention=confirmation)
        except AddonResponseError as error:
            if error.status == 409:
                return await self._catalog_edit_form({"base": "stale_settings"})
            if error.status == 400 and (error.reason or error.field):
                return await self._catalog_edit_form(
                    {"base": "catalog_rejected"}, submitted=submitted, rejection=error, refresh=False,
                )
            return await self._catalog_edit_form({"base": "cannot_confirm_settings"})
        except AddonError:
            return await self._catalog_edit_form({"base": "cannot_confirm_settings"})
        if self._catalog_field in ("catalog_enabled", "catalog_show_enabled", "catalog_analysis_enabled",
                                   "catalog_publication_hours", "catalog_sensor_limit"):
            if coordinator := getattr(self.config_entry, "runtime_data", None):
                if confirmed["revision"] != self._catalog_policy["revision"]:
                    coordinator.async_catalog_selection_changed(policy_revision=confirmed["revision"])
                await coordinator.async_refresh()
        return self.async_create_entry(data=None)

    async def async_step_products_enabled(self, user_input=None):
        return await self._policy_form("products_enabled", "products_enabled", user_input)

    async def async_step_price_targets_enabled(self, user_input=None):
        return await self._policy_form("price_targets_enabled", "price_targets_enabled", user_input)

    async def async_step_settings_back(self, user_input=None):
        return await self.async_step_init()

    _reset_policy = None

    def _reset_local_options(self):
        return {key: self.config_entry.options[key] for key, field in LOCAL_FIELDS.items()
                if field.resettable and key in self.config_entry.options}

    async def async_step_reset_settings(self, user_input=None):
        if user_input is None:
            return await self._reset_form()
        if user_input.get("back") or user_input.get("confirm") is False:
            return await self.async_step_settings()
        if self._reset_policy is None or not user_input.get("confirm"):
            return await self._reset_form()
        if self._reset_local_options() != self._reset_local:
            return await self._reset_form("stale_settings")
        try:
            confirmed = await self._client.async_reset_policy(self._reset_policy)
        except AddonError as error:
            status = error.status if isinstance(error, AddonResponseError) else None
            return await self._reset_form({403: "reset_requires_ingress", 409: "stale_settings"}.get(
                status, "cannot_confirm_settings",
            ))
        if (confirmed["revision"] != self._reset_policy["revision"]
                and (coordinator := getattr(self.config_entry, "runtime_data", None)) is not None):
            coordinator.async_catalog_selection_changed(policy_revision=confirmed["revision"])
            await coordinator.async_refresh()
        if self._reset_local_options() != self._reset_local:
            return await self._reset_form("reset_local_stale", addon_confirmed=True)
        if not self._reset_local:
            return self.async_create_entry(data=None)
        return self.async_create_entry(data={key: value for key, value in self.config_entry.options.items()
                                             if key not in self._reset_local})

    async def _reset_form(self, error=None, *, addon_confirmed=False):
        self._reset_policy = None
        self._reset_local = self._reset_local_options()
        try:
            policy = await self._client.async_settings()
        except AddonError:
            error = error or "cannot_confirm_settings"
        else:
            forecast = policy.get("reset")
            if (isinstance(forecast, dict) and type(forecast.get("changed")) is bool
                    and type(forecast.get("private")) is bool
                    and all(isinstance(forecast.get(key), dict) for key in ("global", "chains", "shortenings"))
                    and pending_days(forecast["shortenings"]) == forecast["shortenings"]):
                if forecast.get("admin_required") is True:
                    error = "reset_requires_ingress"
                else:
                    self._reset_policy = policy
            else:
                error = "unsupported_settings"

        language = self.hass.config.language
        strings = await translation.async_get_translations(self.hass, language, "options", [DOMAIN])
        selectors = await translation.async_get_translations(self.hass, language, "selector", [DOMAIN])
        prefix = f"component.{DOMAIN}.options.step."
        base = f"component.{DOMAIN}.options.error."
        source_prefix = f"component.{DOMAIN}.selector."
        labels = {key: strings.get(f"{prefix}{field.step}.data.{key}", key)
                  for key, field in ADDON_FIELDS.items()}

        def display(value, *, key):
            if key == CONF_QUIET_HOURS:
                return f"{value['start']}–{value['end']}"
            if type(value) is bool or key in RECIPE_POLICY_FIELDS:
                return _feature_display(key, value, selectors)
            if key == "plan_mode" or (key == "plan_max_distance_km" and value is None):
                return selectors[f"{source_prefix}pickup_plan_value.options.{value or 'unlimited'}"]
            if key == "account_sync_days" and value == "off":
                return selectors[f"{source_prefix}account_sync_mode.options.off"]
            if isinstance(value, list):
                return ", ".join(map(str, value))
            if key == HISTORY_RETENTION and value is not None:
                return self._retention_display(value)
            return "—" if value is None else str(value)

        local_changes = []
        current = local_settings(self._reset_local)
        for key in self._reset_local:
            field = LOCAL_FIELDS[key]
            step = key if key in (CONF_POLL_INTERVAL, CONF_RECIPE_SENSOR) else field.group
            label = strings.get(f"{prefix}{step}.data.{key}",
                                strings.get(f"{prefix}{step}.sections.{key}.name", key))
            before = display(current[key]["value"], key=key) if key in current else "—"
            local_changes.append(f"- {label}: {before} → {display(field.default, key=key)}")

        addon_changes, reductions, queued = [], [], []
        fields = {vol.Optional("back", default=False): selector.BooleanSelector()}
        if self._reset_policy is not None:
            fields[vol.Required("confirm", default=False)] = selector.BooleanSelector()
            current = effective_rows(policy["global"])
            pending = policy.get("pending_retention")
            pending = pending_days(pending.get("shortenings") if isinstance(pending, dict) else None)
            global_changes = effective_rows(forecast["global"])
            chain_changes = chain_rows(forecast["chains"])
            chains = chain_rows(policy["chains"])
            names = {}
            if chain_changes:
                try:
                    names = {chain["id"]: chain["name"] for chain in await self._client.async_chains()}
                except AddonError:
                    pass

            def line(label, key, old, new):
                before = display(old["value"], key=key) if old is not None else "—"
                after = display(new["value"], key=key)
                source = selectors[f"{source_prefix}settings_source.options.{new['source']}"]
                return f"- {label}: {before} → {after} ({source})"

            for key, row in global_changes.items():
                addon_changes.append(line(labels[key], key, current.get(key), row))
            for slug, changes in chain_changes.items():
                for key, row in changes.items():
                    addon_changes.append(line(f"{names.get(slug, slug)} — {labels[key]}", key,
                                              chains.get(slug, {}).get(key), row))
            if (forecast["private"] or global_changes.keys() != forecast["global"].keys()
                    or any(chain_changes.get(slug, {}).keys() != rows.keys()
                           for slug, rows in forecast["chains"].items() if isinstance(rows, dict))
                    or (forecast["changed"] and not addon_changes)):
                addon_changes.append(strings[f"{base}reset_hidden"])
            reductions = [f"- {labels[key]}: {current[key]['value']} → {days}"
                          for key, days in forecast["shortenings"].items() if key in current]
            queued = [f"- {labels[key]}: {current[key]['value']} → {days}"
                      for key, days in pending.items() if key in current]
        addon_state = ("reset_addon_done" if addon_confirmed else "reset_addon_unknown"
                       if error == "cannot_confirm_settings" or self._reset_policy is None else "reset_addon_ready")
        return self.async_show_form(
            step_id="reset_settings", data_schema=vol.Schema(fields), errors={"base": error} if error else None,
            description_placeholders={
                "local_changes": "\n".join(local_changes) or "—",
                "addon_changes": "\n".join(addon_changes) or "—",
                "addon_state": (strings[f"{base}reset_open_panel"].format(panel_url=f"{account_panel_url(self.config_entry)}/")
                                if error == "reset_requires_ingress" else strings[f"{base}{addon_state}"]),
                "reductions": "\n".join(reductions) or "—",
                "pending": "\n".join(queued) or "—",
            },
        )

    async def async_step_scanning(self, user_input=None):
        return self.async_show_menu(step_id="scanning", menu_options=[*SETTINGS_GROUPS["scanning"], "settings"])

    async def async_step_retention(self, user_input=None):
        if user_input is not None and user_input.get("back"):
            return await self.async_step_settings()
        if user_input is None or self._retention_policy is None:
            return await self._retention_form()
        policy = self._retention_policy
        current = {key: policy["global"][key]["value"] for key in _RETENTION_LIMITS}
        pending = pending_days((policy.get("pending_retention") or {}).get("shortenings"))
        errors, changes = {}, {}
        for key in _RETENTION_LIMITS:
            days = user_input[key]
            if key == HISTORY_RETENTION and type(days) in (int, float) and days == 0:
                value = "unlimited"
            elif not ADDON_FIELDS[key].accepts(days) or type(days) not in (int, float):
                errors[key] = "invalid_retention_days"
                continue
            else:
                value = int(days)
            if value != pending.get(key, current[key]):
                changes[key] = value
        if errors:
            return await self._retention_form(errors, policy=policy, submitted=user_input)
        if not changes:
            return self.async_create_entry(data=None)
        shortenings = {key: days for key, days in changes.items()
                       if days != "unlimited" and (current[key] == "unlimited" or days < current[key])}
        if not shortenings:
            return await self._save_retention(changes)
        self._retention_preview = (changes, shortenings)
        return await self.async_step_retention_confirm()

    async def async_step_retention_confirm(self, user_input=None):
        changes, shortenings = self._retention_preview
        if user_input is not None:
            if user_input["confirm"]:
                return await self._save_retention(changes, shortenings)
            return await self._retention_form()
        current = self._retention_policy["global"]
        labels = await self._retention_labels()
        return self.async_show_form(
            step_id="retention_confirm",
            data_schema=vol.Schema({vol.Required("confirm", default=False): selector.BooleanSelector()}),
            description_placeholders={"reductions": "\n".join(
                f"- {labels[key]}: {self._retention_display(current[key]['value'])} → {days}"
                for key, days in shortenings.items()
            )},
        )

    @staticmethod
    def _retention_display(value):
        return "∞" if value == "unlimited" else str(value)

    async def _retention_labels(self):
        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "options", [DOMAIN])
        return {key: strings[f"component.{DOMAIN}.options.step.retention.data.{key}"] for key in _RETENTION_LIMITS}

    async def _save_retention(self, changes, shortenings=None):
        try:
            await self._client.async_write_policy(self._retention_policy, changes, confirm_retention=shortenings)
        except AddonError as error:
            stale = isinstance(error, AddonResponseError) and error.status == 409
            return await self._retention_form({"base": "stale_settings" if stale else "cannot_confirm_settings"})
        return self.async_create_entry(data=None)

    async def _retention_form(self, errors=None, *, policy=None, submitted=None):
        if policy is None:
            try:
                policy = await self._client.async_settings()
            except AddonError:
                policy = None
                errors = {"base": "cannot_confirm_settings"}
        fields = {vol.Optional("back", default=False): selector.BooleanSelector()}
        placeholders = dict.fromkeys((*_RETENTION_LIMITS, "pending"), "—")
        if policy is not None:
            if all(key in policy["global"] for key in _RETENTION_LIMITS):
                pending = pending_days((policy.get("pending_retention") or {}).get("shortenings"))
                if pending:
                    labels = await self._retention_labels()
                    placeholders["pending"] = ", ".join(f"{labels[key]}: {days}" for key, days in pending.items())
                for key, (minimum, maximum) in _RETENTION_LIMITS.items():
                    current = policy["global"][key]["value"]
                    placeholders[key] = self._retention_display(current)
                    default = submitted[key] if submitted is not None and key not in (errors or {}) else (
                        pending.get(key, current)
                    )
                    fields[vol.Required(key, default=0 if default == "unlimited" else default)] = selector.NumberSelector(
                        selector.NumberSelectorConfig(min=0 if key == HISTORY_RETENTION else minimum,
                                                      max=maximum, step=1,
                                                      mode=selector.NumberSelectorMode.BOX),
                    )
            else:
                policy = None
                errors = {"base": "unsupported_settings"}
        self._retention_policy = policy
        return self.async_show_form(step_id="retention", data_schema=vol.Schema(fields), errors=errors,
                                    description_placeholders=placeholders)

    async def async_step_discounts(self, user_input=None):
        return self.async_show_menu(step_id="discounts", menu_options=[*SETTINGS_GROUPS["discounts"], "settings"])

    async def async_step_pickup_plan(self, user_input=None):
        return self.async_show_menu(step_id="pickup_plan", menu_options=[*_PLAN_STEPS, "settings"])

    async def async_step_recipes(self, user_input=None):
        return self.async_show_menu(step_id="recipes", menu_options=[*SETTINGS_GROUPS["recipes"], "settings"])

    async def async_step_recipe_panel(self, user_input=None):
        if user_input is not None:
            return await self.async_step_recipes()
        return self.async_show_form(
            step_id="recipe_panel", description_placeholders={
                "panel_url": f"{account_panel_url(self.config_entry)}/recipe-settings",
            },
        )

    async def async_step_recipe_sensor(self, user_input=None):
        errors = {}
        field = LOCAL_FIELDS[CONF_RECIPE_SENSOR]
        if user_input is not None:
            value = user_input.get(CONF_RECIPE_SENSOR)
            if field.accepts(value):
                return self._save_options(**{CONF_RECIPE_SENSOR: value})
            errors[CONF_RECIPE_SENSOR] = "invalid_recipe_value"
        current = local_settings(self.config_entry.options).get(CONF_RECIPE_SENSOR)
        default = current["value"] if current is not None else field.default
        return self.async_show_form(
            step_id=CONF_RECIPE_SENSOR,
            data_schema=vol.Schema({vol.Required(CONF_RECIPE_SENSOR, default=default): selector.BooleanSelector()}),
            errors=errors,
        )

    async def async_step_recipes_enabled(self, user_input=None):
        return await self._recipe_policy_form("recipes_enabled", user_input)

    async def async_step_recipe_robots_ttl_hours(self, user_input=None):
        return await self._recipe_policy_form("recipe_robots_ttl_hours", user_input)

    async def async_step_recipe_sitemap_refresh_days(self, user_input=None):
        return await self._recipe_policy_form("recipe_sitemap_refresh_days", user_input)

    async def async_step_recipe_servings(self, user_input=None):
        return await self._recipe_policy_form("recipe_servings", user_input)

    async def async_step_recipe_suggestion_count(self, user_input=None):
        return await self._recipe_policy_form("recipe_suggestion_count", user_input)

    async def async_step_recipe_menu_preview_enabled(self, user_input=None):
        return await self._recipe_policy_form("recipe_menu_preview_enabled", user_input)

    async def async_step_recipe_round_packages(self, user_input=None):
        return await self._recipe_policy_form("recipe_round_packages", user_input)

    async def async_step_recipe_criterion(self, user_input=None):
        return await self._recipe_policy_form("recipe_criterion", user_input)

    async def async_step_recipe_chains(self, user_input=None):
        return await self._recipe_policy_form("recipe_chains", user_input)

    async def async_step_recipe_pantry_enabled(self, user_input=None):
        return await self._recipe_policy_form("recipe_pantry_enabled", user_input)

    async def async_step_recipe_pantry_lots_enabled(self, user_input=None):
        return await self._recipe_policy_form("recipe_pantry_lots_enabled", user_input)

    async def async_step_recipe_pantry_reminders_enabled(self, user_input=None):
        return await self._recipe_policy_form("recipe_pantry_reminders_enabled", user_input)

    async def async_step_recipe_pantry_reminder_days(self, user_input=None):
        return await self._recipe_policy_form("recipe_pantry_reminder_days", user_input)

    _recipe_policy = None

    async def _recipe_policy_form(self, key, user_input):
        errors = {}
        field = RECIPE_POLICY_FIELDS[key]
        limits = RECIPE_INTEGER_LIMITS.get(key)

        async def read():
            try:
                policy = await self._client.async_settings()
                effective = effective_rows(policy["global"]).get(key)
                if effective is None:
                    raise AddonError("unsupported_settings")
                return key, policy, effective
            except AddonError as error:
                unsupported = str(error) == "unsupported_settings" or (
                    isinstance(error, AddonResponseError) and error.status in (404, 405)
                )
                errors.setdefault("base", "unsupported_settings" if unsupported else "cannot_confirm_settings")
                return None

        previous = self._recipe_policy
        cached = user_input is not None and previous is not None and previous[0] == key
        self._recipe_policy = previous if cached else await read()
        if self._recipe_policy is None:
            return self.async_show_form(step_id=key, errors=errors,
                                        description_placeholders={"current": "—", "source": "—"})

        _, policy, effective = self._recipe_policy
        inherit = policy["values"].get(key) is None
        suggested = effective["value"]
        if cached:
            proposed_inherit = user_input.get("inherit", False)
            value = user_input.get(key)
            if (limits is not None and type(value) is float and limits[0] <= value <= limits[1]
                    and value.is_integer()):
                value = int(value)
            if type(proposed_inherit) is not bool:
                errors["inherit"] = "invalid_recipe_value"
            else:
                inherit = proposed_inherit
                if not inherit and (value is None or not field.accepts(value)):
                    errors[key] = "invalid_recipe_value"
                else:
                    if inherit:
                        value = None
                    elif key == "recipe_chains":
                        value = sorted(value)
                    try:
                        await self._client.async_write_policy(policy, {key: value})
                    except AddonError as error:
                        status = error.status if isinstance(error, AddonResponseError) else None
                        if status == 400:
                            errors[key] = "invalid_recipe_value"
                        else:
                            errors["base"] = ("stale_settings" if status == 409 else "unsupported_settings"
                                              if status in (404, 405) else "cannot_confirm_settings")
                            self._recipe_policy = await read()
                            if self._recipe_policy is None:
                                return self.async_show_form(
                                    step_id=key, errors=errors,
                                    description_placeholders={"current": "—", "source": "—"},
                                )
                            _, policy, effective = self._recipe_policy
                            inherit = policy["values"].get(key) is None
                            suggested = effective["value"]
                    else:
                        return self.async_create_entry(data=None)

        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
        if limits is not None:
            control = selector.NumberSelector(selector.NumberSelectorConfig(
                min=limits[0], max=limits[1], step=1, mode=selector.NumberSelectorMode.BOX,
            ))
        elif key == "recipe_criterion":
            control = selector.SelectSelector(selector.SelectSelectorConfig(
                options=list(RECIPE_CRITERIA), translation_key="recipe_value", mode=selector.SelectSelectorMode.DROPDOWN,
            ))
        elif key == "recipe_chains":
            control = selector.SelectSelector(selector.SelectSelectorConfig(
                options=sorted(CHAINS), multiple=True, mode=selector.SelectSelectorMode.DROPDOWN,
            ))
            if suggested is None:
                suggested = []
        else:
            control = selector.BooleanSelector()
        fields = vol.Schema({
            vol.Optional(key, description={"suggested_value": suggested}): control,
            vol.Optional("inherit", default=inherit): selector.BooleanSelector(),
        })
        return self.async_show_form(
            step_id=key, data_schema=fields, errors=errors, description_placeholders={
                "current": _feature_display(key, effective["value"], strings),
                "source": strings[f"component.{DOMAIN}.selector.settings_source.options.{effective['source']}"],
            },
        )

    async def async_step_promotion_evidence(self, user_input=None):
        return await self._policy_form("promotion_evidence", "promotion_evidence_enabled", user_input)

    async def async_step_discount_global(self, user_input=None):
        return await self._policy_form("discount_global", "min_real_discount", user_input, legacy=True)

    async def async_step_package_history(self, user_input=None):
        return await self._policy_form("package_history", "package_history_enabled", user_input)

    async def async_step_discount_chain(self, user_input=None):
        return await self._choose_policy_chain("discount_chain", "discount_chain_value", user_input)

    async def async_step_discount_chain_value(self, user_input=None):
        return await self._policy_form("discount_chain_value", "min_real_discount", user_input, chain=self._policy_chain)

    async def async_step_need_interval(self, user_input=None):
        return await self._policy_form("need_interval", "need_match_interval_days", user_input)

    async def async_step_candidate_global(self, user_input=None):
        return await self._policy_form("candidate_global", "need_candidate_limit", user_input)

    async def async_step_candidate_chain(self, user_input=None):
        return await self._choose_policy_chain("candidate_chain", "candidate_chain_value", user_input)

    async def async_step_candidate_chain_value(self, user_input=None):
        return await self._policy_form("candidate_chain_value", "need_candidate_limit", user_input,
                                       chain=self._policy_chain)

    async def async_step_plan_mode(self, user_input=None):
        return await self._policy_form("plan_mode", "plan_mode", user_input)

    async def async_step_plan_max_stores(self, user_input=None):
        return await self._policy_form("plan_max_stores", "plan_max_stores", user_input)

    async def async_step_plan_max_distance_km(self, user_input=None):
        return await self._policy_form("plan_max_distance_km", "plan_max_distance_km", user_input)

    async def async_step_plan_store_penalty_uah(self, user_input=None):
        return await self._policy_form("plan_store_penalty_uah", "plan_store_penalty_uah", user_input)

    async def async_step_plan_deals_premium_pct(self, user_input=None):
        return await self._policy_form("plan_deals_premium_pct", "plan_deals_premium_pct", user_input)

    async def async_step_plan_max_overbuy_ratio(self, user_input=None):
        return await self._policy_form("plan_max_overbuy_ratio", "plan_max_overbuy_ratio", user_input)

    async def async_step_conditional_explanations_enabled(self, user_input=None):
        return await self._policy_form("conditional_explanations_enabled", "conditional_explanations_enabled",
                                       user_input)

    async def _choose_policy_chain(self, step, next_step, user_input):
        if user_input is not None:
            self._policy_chain = user_input["chain"]
            return await getattr(self, f"async_step_{next_step}")()
        try:
            chains = await self._client.async_chains()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        return self._select(step, "chain", [_choice(chain["id"], chain["name"]) for chain in chains])

    async def _policy_form(self, step, key, user_input, *, chain=None, legacy=False):
        errors = {}

        async def read_policy():
            try:
                return await self._read_discovery()
            except AddonError as error:
                errors.setdefault("base", "unsupported_settings" if str(error) == "unsupported_settings"
                                  else "cannot_confirm_settings")
                return None

        previous = self._field_policy if user_input is not None else None
        policy = previous or await read_policy()
        owner = (policy["chains"].get(chain, {}) if chain else policy["global"]) if policy is not None else {}
        effective = owner.get(key)
        if effective is None:
            if legacy and policy is None and not errors and user_input is None:
                return await self.async_step_legacy_discount()
            errors.setdefault("base", "unsupported_settings")
        boolean = key in ("products_enabled", "price_targets_enabled", "promotion_evidence_enabled",
                          "package_history_enabled", "conditional_explanations_enabled")
        distance = key == "plan_max_distance_km"
        unlimited = distance and user_input is not None and user_input.get("unlimited", False)
        value = user_input.get(key) if user_input is not None else None
        inherit = user_input is not None and user_input.get("inherit", False)
        if effective is not None and previous is not None and user_input is not None:
            if inherit:
                value = None
            elif unlimited:
                value = "unlimited"
            elif key in _POLICY_NUMBERS:
                lower, upper, step_size, _ = _POLICY_NUMBERS[key]
                if (type(value) not in (int, float) or not lower <= value <= upper or not isfinite(value)
                        or (step_size == 1 and int(value) != value)):
                    errors[key] = "invalid_policy_value"
                elif step_size == 1:
                    value = int(value)
            elif boolean:
                if not ADDON_FIELDS[key].accepts(value):
                    errors[key] = "invalid_policy_value"
            elif value not in ("cheapest", "deals_first"):
                errors[key] = "invalid_policy_value"
            if not errors:
                if chain:
                    map_key = f"{key}_overrides"
                    overrides = policy["values"].get(map_key, {}).copy()
                    if inherit:
                        overrides.pop(chain, None)
                    else:
                        overrides[chain] = value
                    changes = {map_key: overrides}
                else:
                    changes = {key: value}
                try:
                    await self._client.async_write_policy(policy, changes)
                except AddonError as error:
                    errors["base"] = ("stale_settings" if isinstance(error, AddonResponseError) and error.status == 409
                                      else "cannot_confirm_settings")
                    policy = await read_policy()
                    owner = (policy["chains"].get(chain, {}) if chain else policy["global"]) if policy is not None else {}
                    effective = owner.get(key)
                else:
                    if boolean:
                        await self._refresh_data()
                    return self.async_create_entry(data=None)
        self._field_policy = policy
        explicit = (policy["values"].get(f"{key}_overrides", {}).get(chain) if chain
                    else policy["values"].get(key)) if policy is not None else None
        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
        prefix = f"component.{DOMAIN}.selector"
        source = "—"
        current = "—"
        if effective is not None:
            source = strings[f"{prefix}.settings_source.options.{effective['source']}"]
            current = effective["value"]
            if boolean:
                current = _feature_display(key, current, strings)
            elif key == "plan_mode" or (distance and current is None):
                current = strings[f"{prefix}.pickup_plan_value.options.{current or 'unlimited'}"]
        suggested = user_input.get(key) if user_input is not None else (effective or {}).get("value")
        if key in _POLICY_NUMBERS:
            lower, upper, step_size, unit = _POLICY_NUMBERS[key]
            control = selector.NumberSelector(selector.NumberSelectorConfig(
                min=lower, max=upper, step=step_size, unit_of_measurement=unit, mode=selector.NumberSelectorMode.BOX,
            ))
        elif boolean:
            control = selector.BooleanSelector()
        else:
            control = selector.SelectSelector(selector.SelectSelectorConfig(
                options=["cheapest", "deals_first"], translation_key="pickup_plan_value",
                mode=selector.SelectSelectorMode.DROPDOWN,
            ))
        schema = {
            vol.Optional(key, description={"suggested_value": suggested} if suggested is not None else None): control,
            vol.Optional("inherit", default=inherit if user_input is not None else explicit is None):
                selector.BooleanSelector(),
        }
        if distance:
            schema[vol.Optional("unlimited", default=unlimited if user_input is not None else explicit == "unlimited")] = (
                selector.BooleanSelector()
            )
        return self.async_show_form(step_id=step, data_schema=vol.Schema(schema), errors=errors,
                                    description_placeholders={"current": str(current), "source": source,
                                                               "chain": chain or ""})

    async def async_step_local_lists(self, user_input=None):
        fields = (CONF_TODO_ENTITY, CONF_PICKUP_TODO_ENTITY)
        options = self.config_entry.options
        if user_input is not None:
            return self.async_create_entry(data={**{key: value for key, value in options.items() if key not in fields},
                                                 **user_input})
        schema = vol.Schema({_todo_selection(key, options.get(key)): selector.EntitySelector(
            selector.EntitySelectorConfig(domain=TODO_DOMAIN),
        ) for key in fields})
        strings = await translation.async_get_translations(self.hass, self.hass.config.language, "options", [DOMAIN])
        statuses = {kind: strings[f"component.{DOMAIN}.options.error.todo_{todo_target(self.hass, options, kind).status}"]
                    for kind in TODO_KINDS}
        return self.async_show_form(step_id="local_lists", data_schema=schema, description_placeholders=statuses)

    async def async_step_poll_interval(self, user_input=None):
        errors = {}
        value = self.config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_MINUTES)
        if user_input is not None:
            value = user_input[CONF_POLL_INTERVAL]
            if type(value) in (int, float) and 5 <= value <= 120 and int(value) == value:
                return self._save_options(**{CONF_POLL_INTERVAL: int(value)})
            errors[CONF_POLL_INTERVAL] = "invalid_poll_interval"
        schema = vol.Schema({vol.Required(CONF_POLL_INTERVAL, default=value): selector.NumberSelector(
            selector.NumberSelectorConfig(min=5, max=120, step=1, mode=selector.NumberSelectorMode.BOX,
                                          unit_of_measurement="хв"),
        )})
        return self.async_show_form(step_id="poll_interval", data_schema=schema, errors=errors)

    async def async_step_scan_global(self, user_input=None):
        return await self._scan_schedule("scan_global", None, user_input)

    async def async_step_scan_chain(self, user_input=None):
        if user_input is not None:
            self._scan_chain = user_input["chain"]
            return await self.async_step_scan_chain_times()
        try:
            chains = await self._client.async_chains()
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        return self._select("scan_chain", "chain", [_choice(chain["id"], chain["name"]) for chain in chains])

    async def async_step_scan_chain_times(self, user_input=None):
        return await self._scan_schedule("scan_chain_times", self._scan_chain, user_input)

    async def _scan_schedule(self, step, chain, user_input):
        errors = {}
        policy = getattr(self, "_scan_policy", None)
        try:
            if user_input is None or policy is None:
                policy = await self._client.async_settings()
        except AddonResponseError as error:
            errors["base"] = "unsupported_settings" if error.status in (404, 405) else "cannot_confirm_settings"
        except AddonError as error:
            errors["base"] = "unsupported_settings" if str(error) == "unsupported_settings" else "cannot_confirm_settings"
        proposed = [] if user_input is None else user_input.get("scan_times", "").split()
        inherit = user_input is not None and user_input.get("inherit", False)
        if policy is not None and user_input is not None and not errors:
            if not inherit and (not 1 <= len(proposed) <= 12 or len(proposed) != len(set(proposed))
                                or not all(_SCAN_TIME.fullmatch(value) for value in proposed)):
                errors["scan_times"] = "invalid_scan_times"
            else:
                values = sorted(proposed) if not inherit else None
                if chain:
                    overrides = policy["values"].get("scan_times_overrides", {}).copy()
                    if inherit:
                        overrides.pop(chain, None)
                    else:
                        overrides[chain] = values
                    changes = {"scan_times_overrides": overrides}
                else:
                    changes = {"scan_times": values}
                try:
                    await self._client.async_write_policy(policy, changes)
                except AddonError as error:
                    errors["base"] = ("stale_settings" if isinstance(error, AddonResponseError) and error.status == 409
                                      else "cannot_confirm_settings")
                    # Наступна явна спроба використовує чинну версію та останню мапу мереж.
                    try:
                        policy = await self._client.async_settings()
                    except AddonError:
                        policy = None
                else:
                    return self.async_create_entry(data=None)
        self._scan_policy = policy
        if policy is not None:
            effective = (policy["chains"][chain] if chain else policy["global"])["scan_times"]
            explicit = (policy["values"].get("scan_times_overrides", {}).get(chain) if chain
                        else policy["values"].get("scan_times"))
            strings = await translation.async_get_translations(self.hass, self.hass.config.language,
                                                                "selector", [DOMAIN])
            source = strings[f"component.{DOMAIN}.selector.settings_source.options.{effective['source']}"]
            current = ", ".join(effective["value"])
        else:
            explicit, source, current = None, "—", "—"
        schema = vol.Schema({
            vol.Optional("scan_times", default=" ".join(proposed if user_input is not None else explicit or ())):
                selector.TextSelector(selector.TextSelectorConfig(multiline=True)),
            vol.Optional("inherit", default=inherit if user_input is not None else explicit is None):
                selector.BooleanSelector(),
        })
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors,
                                    description_placeholders={"current": current, "source": source, "chain": chain or ""})

    async def _read_discovery(self):
        try:
            return await self._client.async_settings()
        except AddonResponseError as error:
            if error.status in (404, 405):
                return None
            raise

    def _legacy_discovery(self, changes):
        options = self.config_entry.options
        return {**DEFAULT_SETTINGS, **{key: options[key] for key in DISCOVERY_OPTIONS if key in options}, **changes}

    async def _write_discovery(self, changes, legacy=None):
        payload = changes if legacy is None else {
            **legacy, "latitude": self.hass.config.latitude, "longitude": self.hass.config.longitude,
        }
        pending = await self._client.async_set_settings(payload)
        if coordinator := getattr(self.config_entry, "runtime_data", None):
            if changes.keys() - {CONF_MIN_REAL_DISCOUNT}:
                coordinator.async_catalog_selection_changed()
            if pending:
                coordinator.async_refresh_after_scan()
            if legacy is not None:
                coordinator.accept_legacy_discovery(legacy)
            await coordinator.async_refresh()

    async def async_step_scan_networks(self, user_input=None):
        return await self._discovery_form("scan_networks", (CONF_RADIUS_KM, CONF_CHAINS), user_input)

    async def async_step_legacy_discount(self, user_input=None):
        if user_input is not None:
            try:
                # Поки форма відкрита, add-on могли оновити.
                if await self._read_discovery() is not None:
                    return await self.async_step_discount_global()
                await self._write_discovery(user_input, self._legacy_discovery(user_input))
            except AddonError:
                errors = {"base": "cannot_confirm_settings"}
            else:
                return self._save_options(**user_input)
        else:
            errors = {}
        schema = _settings_schema(self.hass, [], self.config_entry.options)
        return self.async_show_form(step_id="legacy_discount", errors=errors, data_schema=vol.Schema({
            key: validator for key, validator in schema.schema.items() if key.schema == CONF_MIN_REAL_DISCOUNT
        }))

    async def async_step_notifications(self, user_input=None):
        options = self.config_entry.options
        days = options.get(CONF_NOTIFY_REPEAT_DAYS, DEFAULT_NOTIFY_REPEAT_DAYS)
        errors = {}
        if user_input is not None:
            repeat = user_input.get(CONF_NOTIFY_REPEAT_DAYS, days)
            if _whole_days(repeat, MAX_NOTIFY_REPEAT_DAYS):
                return self._save_options(**{**user_input, CONF_NOTIFY_REPEAT_DAYS: int(repeat)})
            errors[CONF_NOTIFY_REPEAT_DAYS] = "invalid_notify_repeat_days"
        fields = _notification_fields(self.hass, {**options, **(user_input or {})})
        fields[vol.Required(CONF_NOTIFY_REPEAT_DAYS, default=days)] = _days_selector(MAX_NOTIFY_REPEAT_DAYS)
        return self.async_show_form(step_id="notifications", data_schema=vol.Schema(fields), errors=errors)

    async def async_step_account_settings(self, user_input=None):
        return self.async_show_menu(step_id="account_settings",
                                    menu_options=[*SETTINGS_GROUPS["account_settings"], "settings"])

    async def _read_account_policy(self):
        policy = await self._client.async_settings()
        if _ACCOUNT_SYNC_DAYS not in policy["global"]:
            raise AddonError("unsupported_settings")
        return policy

    @staticmethod
    def _account_policy_error(error):
        if isinstance(error, AddonResponseError):
            if error.status == 409:
                return "stale_settings"
            if error.status in (404, 405):
                return "unsupported_account_settings"
        if str(error) == "unsupported_settings":
            return "unsupported_account_settings"
        return "cannot_confirm_settings"

    async def async_step_account_sync_global(self, user_input=None):
        return await self._account_sync_form("account_sync_global", None, user_input)

    async def async_step_account_sync_chain(self, user_input=None):
        try:
            policy = await self._read_account_policy()
            names = {chain["id"]: chain["name"] for chain in await self._client.async_chains()
                     if _ACCOUNT_SYNC_DAYS in policy["chains"].get(chain["id"], {})}
        except AddonError as error:
            return self.async_show_form(step_id="account_sync_chain",
                                        errors={"base": self._account_policy_error(error)})
        if user_input is not None and user_input.get("chain") in names:
            chain = user_input["chain"]
            self._account_sync_chain = chain, names[chain]
            return await self.async_step_account_sync_chain_days()
        if not names:
            return self.async_show_form(step_id="account_sync_chain", errors={"base": "unsupported_account_settings"})
        return self._select("account_sync_chain", "chain", [_choice(chain, name) for chain, name in names.items()])

    async def async_step_account_sync_chain_days(self, user_input=None):
        return await self._account_sync_form("account_sync_chain_days", self._account_sync_chain, user_input)

    async def _account_sync_form(self, step, selection, user_input):
        chain, name = selection or (None, "")
        policy = getattr(self, "_account_sync_policy", None) if user_input is not None else None
        errors = {}
        mode = user_input.get("sync_mode") if user_input else None
        days = user_input.get(_ACCOUNT_SYNC_DAYS) if user_input else None
        try:
            if policy is None:
                policy = await self._read_account_policy()
            if mode == "interval" and not _whole_days(days, 30):
                errors[_ACCOUNT_SYNC_DAYS] = "invalid_account_sync_days"
            elif mode is not None:
                value = int(days) if mode == "interval" else "off" if mode == "off" else None
                if chain is None:
                    changes = {_ACCOUNT_SYNC_DAYS: value}
                else:
                    overrides = policy["values"].get(_ACCOUNT_SYNC_OVERRIDES, {}).copy()
                    if value is None:
                        overrides.pop(chain, None)
                    else:
                        overrides[chain] = value
                    changes = {_ACCOUNT_SYNC_OVERRIDES: overrides}
                await self._client.async_write_policy(policy, changes)
                return self.async_create_entry(data=None)
        except AddonError as error:
            errors["base"] = self._account_policy_error(error)
            if policy is not None:
                try:
                    policy = await self._read_account_policy()
                except AddonError:
                    policy = None
        self._account_sync_policy = policy

        effective = None if policy is None else (
            policy["chains"].get(chain, {}) if chain is not None else policy["global"]
        ).get(_ACCOUNT_SYNC_DAYS)
        if policy is not None and effective is None:
            errors["base"] = "unsupported_account_settings"
        current, source, explicit = "—", "—", None
        if effective is not None:
            strings = await translation.async_get_translations(self.hass, self.hass.config.language, "selector", [DOMAIN])
            source = strings[f"component.{DOMAIN}.selector.settings_source.options.{effective['source']}"]
            current = (strings[f"component.{DOMAIN}.selector.account_sync_mode.options.off"]
                       if effective["value"] == "off" else str(effective["value"]))
            values = policy["values"]
            explicit = (values.get(_ACCOUNT_SYNC_OVERRIDES, {}).get(chain)
                        if chain is not None else values.get(_ACCOUNT_SYNC_DAYS))
        if mode is None:
            mode = "inherit" if explicit is None else "off" if explicit == "off" else "interval"
        if days is None:
            days = effective["value"] if effective and type(effective["value"]) is int else 1
        schema = vol.Schema({
            vol.Required("sync_mode", default=mode): selector.SelectSelector(selector.SelectSelectorConfig(
                options=["inherit", "interval", "off"], translation_key="account_sync_mode",
                mode=selector.SelectSelectorMode.DROPDOWN,
            )),
            vol.Optional(_ACCOUNT_SYNC_DAYS, default=days): _days_selector(30),
        })
        return self.async_show_form(step_id=step, data_schema=schema, errors=errors,
                                    description_placeholders={"current": current, "source": source, "chain": name})

    async def _discovery_form(self, step, fields, user_input):
        options = self.config_entry.options
        current, chains, errors = options, [], {}
        policy = None
        try:
            chains = await self._client.async_chains()
            policy = await self._read_discovery()
            if user_input is not None:
                if policy is None:
                    await self._write_discovery(user_input, self._legacy_discovery(user_input))
                    return self._save_options(**user_input)
                await self._write_discovery(user_input)
                return self.async_create_entry(data=None)
        except AddonError:
            errors["base"] = "cannot_confirm_settings"
        if policy is not None:
            current = {key: policy["global"][key]["value"] for key in fields}
        schema = _settings_schema(self.hass, chains, current)
        return self.async_show_form(step_id=step, errors=errors,
                                    data_schema=vol.Schema({key: validator for key, validator in schema.schema.items()
                                                            if key.schema in fields}))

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
        options = self.config_entry.options
        current = options.get(CONF_CITY_OVERRIDE)
        errors = {}
        try:
            policy = await self._read_discovery()
            if policy is not None:
                current = await self._client.async_city_override()
            if user_input is not None:
                city = user_input[CONF_CITY_OVERRIDE].strip() or None
                if city != current:
                    changes = {CONF_CITY_OVERRIDE: city, CONF_STORE_OVERRIDES: {}}
                    if policy is not None:
                        await self._write_discovery(changes)
                        return self.async_create_entry(data=None)
                    await self._write_discovery(changes, self._legacy_discovery(changes))
                    return self._save_options(**changes)
                return self.async_create_entry(data=None)
        except AddonError:
            errors["base"] = "cannot_confirm_settings"
        schema = vol.Schema({vol.Optional(CONF_CITY_OVERRIDE, default=current or ""): selector.TextSelector()})
        return self.async_show_form(step_id="city", data_schema=schema, errors=errors)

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
        errors = {}
        try:
            policy = await self._read_discovery()
            if policy is not None and user_input is not None:
                store = user_input["store_id"]
                radius = user_input.get("chain_radius_km")
                await self._write_discovery({"store_choice": {"chain": self._chain, "radius_km": radius,
                                                              "store_id": None if store == _NEAREST
                                                              else store.removeprefix("store:")}})
                return self.async_create_entry(data=None)
        except AddonError:
            errors["base"] = "cannot_confirm_settings"
            policy = None
        if user_input is not None and not errors:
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
            try:
                await self._write_discovery(changes, self._legacy_discovery(changes))
            except AddonError:
                errors["base"] = "cannot_confirm_settings"
            else:
                return self._save_options(**changes)
        try:
            stores = (await self._client.async_stores(chain=self._chain, all_stores=True))["stores"]
        except AddonError:
            return self.async_abort(reason="cannot_connect")
        if policy is not None:
            effective = policy["chains"][self._chain][CONF_RADIUS_KM]
            radius = effective["value"]
            override = radius if effective["source"] == "ha_chain" else None
        else:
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
        return self.async_show_form(step_id="choose_store", data_schema=schema, description_placeholders=placeholders,
                                    errors=errors)
