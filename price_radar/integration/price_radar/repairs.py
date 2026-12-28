"""Проблеми сумісності, сховища та перезапуску HA."""

import json
from datetime import timedelta
from pathlib import Path

from homeassistant.components import persistent_notification
from homeassistant.components.repairs import ConfirmRepairFlow
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .accounts import ACCOUNT_CHAINS
from .const import API_VERSION, DOMAIN, RESTART_NOTIFICATION

DATABASE_GRACE = timedelta(minutes=30)


def _disk_version(path: Path) -> str | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["version"]
    except (OSError, ValueError, KeyError):
        return None


class RadarRepairs:
    def __init__(self, hass: HomeAssistant, entry_id: str, manifest: Path, version: str, panel_url: str) -> None:
        self.hass = hass
        self._manifest = manifest
        self._version = version
        # Repairs відкриває внутрішні посилання зі схемою homeassistant://.
        self._panel_link = f"homeassistant:/{panel_url}"
        self._store = Store(hass, 1, f"{DOMAIN}.{entry_id}.database")
        self._database_since = None

    async def async_load(self) -> None:
        stored = await self._store.async_load()
        if stored:
            self._database_since = dt_util.parse_datetime(stored["since"])

    @callback
    def _set_issue(self, issue: str, active: bool, *, fixable: bool = False) -> None:
        if active:
            ir.async_create_issue(
                self.hass, DOMAIN, issue, severity=ir.IssueSeverity.WARNING, is_fixable=fixable,
                translation_key=issue, is_persistent=False,
            )
        else:
            ir.async_delete_issue(self.hass, DOMAIN, issue)

    @callback
    def async_clear(self) -> None:
        for issue in ("restart_required", "api_version_unsupported", "addon_outdated",
                      "database_unavailable", "database_version_unsupported"):
            self._set_issue(issue, False)
        for chain in ACCOUNT_CHAINS:
            ir.async_delete_issue(self.hass, DOMAIN, f"account_expired_{chain}")

    @callback
    def async_check_accounts(self, accounts: dict[str, dict]) -> None:
        for chain, name in ACCOUNT_CHAINS.items():
            if chain not in accounts:
                continue
            issue_id = f"account_expired_{chain}"
            state = accounts[chain]["state"]
            if state == "expired":
                ir.async_create_issue(
                    self.hass, DOMAIN, issue_id, severity=ir.IssueSeverity.WARNING, is_fixable=False,
                    translation_key="account_expired", translation_placeholders={"chain": name},
                    learn_more_url=self._panel_link, is_persistent=False,
                )
            elif state in ("connected", "needs_login"):
                ir.async_delete_issue(self.hass, DOMAIN, issue_id)

    async def async_check_restart(self) -> None:
        installed = await self.hass.async_add_executor_job(_disk_version, self._manifest)
        if installed is None:
            return
        needs_restart = installed != self._version
        self._set_issue("restart_required", needs_restart, fixable=True)
        if not needs_restart:
            persistent_notification.async_dismiss(self.hass, RESTART_NOTIFICATION)

    async def async_check_health(self, health: dict) -> bool:
        version = health["api_version"]
        database = health.get("database")
        newer = version > API_VERSION
        outdated = version < API_VERSION or database == "schema_newer"
        self._set_issue("api_version_unsupported", newer)
        self._set_issue("addon_outdated", outdated and not newer)
        self._set_issue("database_version_unsupported", database == "version_unsupported")
        if database == "unavailable":
            now = dt_util.utcnow()
            if self._database_since is None:
                self._database_since = now
                await self._store.async_save({"since": now.isoformat()})
            self._set_issue("database_unavailable", now - self._database_since > DATABASE_GRACE)
        else:
            if self._database_since is not None:
                self._database_since = None
                await self._store.async_remove()
            self._set_issue("database_unavailable", False)
        return not (newer or outdated)


class RestartRepairFlow(ConfirmRepairFlow):
    """Перезапускає HA після підтвердження користувача."""

    async def async_step_confirm(self, user_input=None):
        if user_input is not None:
            await self.hass.services.async_call("homeassistant", "restart")
        return await super().async_step_confirm(user_input)


async def async_create_fix_flow(hass: HomeAssistant, issue_id: str, data: dict | None) -> RestartRepairFlow:
    return RestartRepairFlow()
