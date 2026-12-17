"""Доставка перетинів цінових цілей окремо від зведення знижок."""

import asyncio
import logging
import re
from datetime import datetime

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .accounts import account_panel_url
from .client import PRICE_TARGET_LIFETIME, AddonClient, AddonError
from .const import DOMAIN
from .notifications import RadarNotifications
from .notify_send import async_notify_text

_LOGGER = logging.getLogger(__name__)
_TITLE = "Ціновий радар: досягнуто цілей ціни"
_NOTIFICATION_ID = "price_radar_price_targets"
_EVENT = "price_radar_price_target"
_UNITS = {"kg": " за кг", "l": " за л", "pcs": " за шт.", "list": " за список"}
_MARKDOWN = re.compile(r"([\\*~\[\]|`_<>#!])")


def target_delivery_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.price_target_delivery", private=True, atomic_writes=True)


class PriceTargetDelivery:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: AddonClient,
                 notifications: RadarNotifications) -> None:
        self._hass = hass
        self._client = client
        self._notifications = notifications
        self._panel = account_panel_url(entry)
        self._store = target_delivery_store(hass, entry.entry_id)
        self._lock = asyncio.Lock()
        self._state: dict | None = None

    async def async_poll(self) -> None:
        async with self._lock:
            if self._hass.is_stopping:
                return
            try:
                candidates = await self._client.async_price_target_candidates()
            except AddonError:
                return
            now = dt_util.utcnow()
            try:
                if self._state is None:
                    self._state = await self._store.async_load() or {}
                previous = self._state
                raw_baseline = previous.get("baseline")
                baseline = datetime.fromisoformat(raw_baseline) if raw_baseline else now
                consumed = {
                    key: expiry for key, expiry in previous.get("consumed", {}).items()
                    if now < datetime.fromisoformat(expiry)
                }
                batch = []
                if not self._notifications.is_quiet(now):
                    for candidate in sorted(candidates, key=lambda row: (row.crossed_at, row.key)):
                        if (candidate.key not in consumed and baseline < candidate.crossed_at <= now
                                and now < candidate.valid_until):
                            consumed[candidate.key] = (candidate.crossed_at + PRICE_TARGET_LIFETIME).isoformat()
                            batch.append(candidate)
                state = {"baseline": baseline.isoformat(), "consumed": consumed}
                if state != previous:
                    if self._hass.is_stopping:
                        return
                    await self._store.async_save(state)
                    # HA Store логує помилки запису без винятку; не доставляємо до підтвердження.
                    if await self._store.async_load() != state:
                        return
                    self._state = state
            except (HomeAssistantError, OSError):
                _LOGGER.warning("Не вдалося зберегти стан доставки цілей ціни", exc_info=True)
                return

            if not batch:
                return
            paragraphs, lines = [], []
            for candidate in batch:
                link = self._panel + candidate.link
                name = " ".join(candidate.name.split())
                price = (f"{candidate.amount_uah} ₴{_UNITS[candidate.unit]} "
                         f"(ціль: {candidate.threshold_uah} ₴)")
                label = _MARKDOWN.sub(r"\\\1", name)
                paragraphs.append(f"{label} — {price}\n[Відкрити ціль]({link})")
                lines.append(f"{name} — {price}\n{link}")
            persistent_notification.async_create(self._hass, "\n\n".join(paragraphs), _TITLE, _NOTIFICATION_ID)
            for candidate in batch:
                self._hass.bus.async_fire(_EVENT, {
                    "key": candidate.key, "kind": candidate.kind, "amount_uah": candidate.amount_uah,
                    "threshold_uah": candidate.threshold_uah, "unit": candidate.unit,
                    "crossed_at": candidate.crossed_at.isoformat(), "link": self._panel + candidate.link,
                })
            if target := self._notifications.notify_target:
                await async_notify_text(self._hass, target, f"{_TITLE}\n\n" + "\n\n".join(lines))
