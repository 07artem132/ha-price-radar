"""Безпечний експорт чинної політики, без вмісту запису інтеграції."""

from homeassistant.const import CONF_URL

from .client import AddonError, async_get_client
from .settings import chain_rows, effective_rows, local_settings, pending_days, recipe_private_rows


async def async_get_config_entry_diagnostics(hass, entry) -> dict:
    local = local_settings(entry.options)
    coordinator = getattr(entry, "runtime_data", None)
    client = coordinator.client if coordinator else async_get_client(hass, entry.data[CONF_URL])
    try:
        policy = await client.async_settings()
    except AddonError:
        return {"local": local, "addon": {"available": False}}

    current = effective_rows(policy["global"])
    pending = policy.get("pending_retention")
    retention = None
    if isinstance(pending, dict) and type(pending.get("revision")) is int:
        fields = {key: {"active": current[key]["value"], "pending": days}
                  for key, days in pending_days(pending.get("shortenings")).items() if key in current}
        if fields:
            retention = {"revision": pending["revision"], "fields": fields}
    addon = {
        "available": True, "schema_version": policy["schema_version"], "revision": policy["revision"],
        "global": current, "chains": chain_rows(policy["chains"]), "pending_retention": retention,
    }
    if recipe_private := recipe_private_rows(policy.get("recipe_private")):
        addon["recipe_private"] = recipe_private
    return {"local": local, "addon": addon}
