"""Дії Цінового радара для автоматизацій Home Assistant."""

import voluptuous as vol
from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse, SupportsResponse, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .client import AddonError, AddonResponseError, safe_archive_text, valid_archive_filename, valid_archive_id
from .const import DOMAIN

_TEXT = vol.All(str, str.strip, vol.Length(min=1))
_WATCH_ID = vol.All(vol.Coerce(int), vol.Range(min=1, max=2**63 - 1))


def _archive_filename(name: object) -> str:
    if not valid_archive_filename(name):
        raise vol.Invalid("Потрібне базове ім’я файлу .jsonl.gz або .csv.")
    return name


def _archive_id(value: object) -> str:
    if not valid_archive_id(value):
        raise vol.Invalid("Потрібен дійсний ідентифікатор операції архіву.")
    return value


@callback
def async_register_services(hass: HomeAssistant) -> None:
    def loaded_entry():
        entries = hass.config_entries.async_loaded_entries(DOMAIN)
        if not entries:
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="integration_not_loaded")
        return entries[0]

    async def handle_archive(call: ServiceCall) -> ServiceResponse:
        entry = loaded_entry()
        coordinator = entry.runtime_data
        background = call.data.get("background", False)
        if background and not call.return_response:
            raise ServiceValidationError("Для фонової операції архіву потрібна змінна відповіді.")
        try:
            match call.service:
                case "archive_status":
                    result = await coordinator.client.async_archive_status(call.data["id"])
                case "archive_cancel":
                    result = await coordinator.client.async_cancel_archive(call.data["id"])
                case "import_archive":
                    result = await coordinator.client.async_import_archive(call.data["file"], background=background)
                case "export_archive":
                    result = await coordinator.client.async_export_archive(background=background)
        except AddonError as error:
            if isinstance(error, AddonResponseError) and safe_archive_text(error.reason):
                raise HomeAssistantError(error.reason) from None
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="action_failed") from None
        if call.service == "import_archive" and result.get("state") == "running":
            async def refresh_after_import() -> None:
                try:
                    await coordinator.client.async_wait_archive(result)
                except AddonError:
                    return  # Адміністратор може перевірити підсумок за ID.
                await coordinator.async_request_refresh()

            entry.async_create_background_task(hass, refresh_after_import(), "price-radar-archive-import")
        if ((call.service == "import_archive" and "state" not in result)
                or (result.get("action"), result.get("state")) == ("import", "completed")):
            await coordinator.async_request_refresh()
        return result if call.return_response else None

    async def handle(call: ServiceCall) -> ServiceResponse:
        coordinator = loaded_entry().runtime_data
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
        hass, DOMAIN, "export_archive", handle_archive, schema=vol.Schema({vol.Optional("background"): bool}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    async_register_admin_service(
        hass, DOMAIN, "import_archive", handle_archive,
        schema=vol.Schema({vol.Required("file"): _archive_filename, vol.Optional("background"): bool}),
        supports_response=SupportsResponse.OPTIONAL,
    )
    operation_schema = vol.Schema({vol.Required("id"): _archive_id})
    for action in ("archive_status", "archive_cancel"):
        async_register_admin_service(
            hass, DOMAIN, action, handle_archive, schema=operation_schema, supports_response=SupportsResponse.ONLY,
        )
