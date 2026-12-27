"""Дії Цінового радара для автоматизацій Home Assistant."""

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .client import AddonError, AddonResponseError, safe_archive_text, valid_archive_filename
from .const import DOMAIN

_TEXT = vol.All(str, str.strip, vol.Length(min=1))
_WATCH_ID = vol.All(vol.Coerce(int), vol.Range(min=1, max=2**63 - 1))


def _archive_filename(name: object) -> str:
    if not valid_archive_filename(name):
        raise vol.Invalid("Потрібне базове ім’я файлу .jsonl.gz або .csv.")
    return name


@callback
def async_register_services(hass: HomeAssistant) -> None:
    def loaded_coordinator():
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="integration_not_loaded")
        return entries[0].runtime_data

    async def handle_archive(call: ServiceCall) -> ServiceResponse:
        coordinator = loaded_coordinator()
        importing = call.service == "import_archive"
        try:
            if importing:
                result = await coordinator.client.async_import_archive(call.data["file"])
            else:
                result = await coordinator.client.async_export_archive()
        except AddonError as error:
            if isinstance(error, AddonResponseError) and safe_archive_text(error.reason):
                raise HomeAssistantError(error.reason) from None
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="action_failed") from None
        if importing:
            await coordinator.async_request_refresh()
        return result if call.return_response else None

    async def handle(call: ServiceCall) -> ServiceResponse:
        coordinator = loaded_coordinator()
        client = coordinator.client
        data = call.data
        result = None
        try:
            match call.service:
                case "search":
                    return await client.async_search(data["query"], data.get("chain"))
                case "scan_now":
                    await client.async_scan_now()
                    coordinator.async_refresh_after_scan()
                    return None
                case "add_watch":
                    payload = ({"kind": "product", "product_key": data["product_key"]} if "product_key" in data
                               else {"kind": "need", "query": data["query"]})
                    await coordinator.async_add_watch(payload)
                case "remove_watch":
                    await client.async_remove_watch(data["watch_id"])
                case "reject_match":
                    await client.async_reject_match(data["watch_id"], data["product_key"])
                case "import_receipt":
                    result = await client.async_import_receipt(data)
        except AddonError as error:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="action_failed") from error
        await coordinator.async_request_refresh()
        return result if call.return_response else None

    hass.services.async_register(
        DOMAIN, "search", handle, schema=vol.Schema({vol.Required("query"): _TEXT, vol.Optional("chain"): _TEXT}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(DOMAIN, "add_watch", handle, schema=vol.All(
        vol.Schema({vol.Exclusive("query", "watch"): _TEXT, vol.Exclusive("product_key", "watch"): _TEXT}),
        cv.has_at_least_one_key("query", "product_key"),
    ))
    hass.services.async_register(DOMAIN, "remove_watch", handle, schema=vol.Schema({vol.Required("watch_id"): _WATCH_ID}))
    hass.services.async_register(DOMAIN, "reject_match", handle, schema=vol.Schema({
        vol.Required("watch_id"): _WATCH_ID, vol.Required("product_key"): _TEXT,
    }))
    hass.services.async_register(
        DOMAIN, "import_receipt", handle, schema=vol.All(
            vol.Schema({vol.Exclusive("text", "receipt"): _TEXT, vol.Exclusive("url", "receipt"): _TEXT}),
            cv.has_at_least_one_key("text", "url"),
        ),
        supports_response=SupportsResponse.OPTIONAL,
    )
    hass.services.async_register(DOMAIN, "scan_now", handle, schema=vol.Schema({}))
    async_register_admin_service(
        hass, DOMAIN, "export_archive", handle_archive, schema=vol.Schema({}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass, DOMAIN, "import_archive", handle_archive, schema=vol.Schema({vol.Required("file"): _archive_filename}),
        supports_response=SupportsResponse.OPTIONAL,
    )
