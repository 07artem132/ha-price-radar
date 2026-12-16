"""Синхронізація невиконаних пунктів списку покупок."""

import hashlib
import json
import logging
from collections.abc import Awaitable, Callable

from homeassistant.components.todo.const import ATTR_DESCRIPTION, ATTR_STATUS, DOMAIN, TodoItemStatus, TodoServices
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.debounce import Debouncer
from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event

from .client import AddonClient
from .const import PLAN_MARKER

_LOGGER = logging.getLogger(__name__)


class ShoppingSync:
    def __init__(self, hass: HomeAssistant, client: AddonClient, entity_id: str) -> None:
        self._hass = hass
        self._client = client
        self._entity_id = entity_id
        self._sent_digest: bytes | None = None

    @callback
    def async_listen(self, refresh: Callable[[], Awaitable[None]]) -> Callable[[], None]:
        debounce = Debouncer(self._hass, _LOGGER, cooldown=5, immediate=False, function=refresh)

        @callback
        def on_update(_event) -> None:
            debounce.async_schedule_call()

        entity_ids = [self._entity_id]
        change = async_track_state_change_event(self._hass, entity_ids, on_update)
        # При перейменуванні пункту стан-лічильник може не змінитися.
        report = async_track_state_report_event(self._hass, entity_ids, on_update)

        @callback
        def stop() -> None:
            debounce.async_shutdown()
            change()
            report()

        return stop

    async def async_sync(self) -> None:
        state = self._hass.states.get(self._entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return  # Недоступний список не є порожнім знімком.
        try:
            response = await self._hass.services.async_call(
                DOMAIN, TodoServices.GET_ITEMS, {ATTR_STATUS: [TodoItemStatus.NEEDS_ACTION]},
                target={"entity_id": self._entity_id}, blocking=True, return_response=True,
            )
        except HomeAssistantError:
            _LOGGER.warning("Не вдалося прочитати список покупок Home Assistant")
            return
        if not response or self._entity_id not in response:
            return
        items = []
        for item in response[self._entity_id]["items"]:
            description = item.get(ATTR_DESCRIPTION)
            if not description or PLAN_MARKER not in description:
                items.append({"summary": item["summary"], "description": description})
        items.sort(key=lambda item: (item["summary"], item["description"] is not None, item["description"] or ""))
        digest = hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).digest()
        if digest != self._sent_digest:
            await self._client.async_sync_shopping(items)
            self._sent_digest = digest
