"""Зведення нових знижок, тихі години й дедуплікація."""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from homeassistant.components import persistent_notification
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .client import AddonClient
from .const import (
    CONF_NOTIFY_REPEAT_DAYS, CONF_NOTIFY_TARGET, CONF_QUIET_HOURS, DEFAULT_NOTIFY_REPEAT_DAYS,
    DEFAULT_QUIET_HOURS, DOMAIN, MAX_NOTIFY_REPEAT_DAYS, NAME,
)
from .media import async_sign_media_path, card_path, chart_path
from .notify_send import async_notify, render

_DEFAULT_TARGET = "notify.rozumnii_dim"
_NOTIFICATION_ID = "price_radar_deals"
_DEAL_EVENT = "price_radar_deal"
_KEEP_FOR = timedelta(days=MAX_NOTIFY_REPEAT_DAYS)
_MEDIA_LINK_TTL = timedelta(days=30)


def default_notify_target(hass: HomeAssistant) -> str:
    return _DEFAULT_TARGET if hass.states.get(_DEFAULT_TARGET) else ""


def notification_store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.{entry_id}.notifications")


def _summary_title(count: int) -> str:
    if not count:
        return f"{NAME}: Не ведіться"
    ending = "вигідних пропозицій"
    if not 11 <= count % 100 <= 14:
        match count % 10:
            case 1:
                ending = "вигідна пропозиція"
            case 2 | 3 | 4:
                ending = "вигідні пропозиції"
    return f"{NAME}: {count} {ending}"


class RadarNotifications:
    def __init__(self, hass: HomeAssistant, entry_id: str, options: dict, client: AddonClient) -> None:
        self._hass = hass
        self._client = client
        self._store = notification_store(hass, entry_id)
        self._state = {}
        self.apply_options(options)

    def apply_options(self, options: dict) -> None:
        self._target = options.get(CONF_NOTIFY_TARGET)
        self._renew_after = timedelta(days=options.get(CONF_NOTIFY_REPEAT_DAYS, DEFAULT_NOTIFY_REPEAT_DAYS))
        hours = {**DEFAULT_QUIET_HOURS, **options.get(CONF_QUIET_HOURS, {})}
        self._start = time.fromisoformat(hours["start"])
        self._end = time.fromisoformat(hours["end"])

    async def async_load(self) -> None:
        self._state = await self._store.async_load() or {}
        # У черзі тихих годин після оновлення можуть лишитися знімки без шляхів до медіа.
        for batch in self._state.values():
            for deal in batch["pending"].values():
                if "card_path" not in deal:
                    deal["card_path"] = card_path(deal["id"])
                if "chart_path" not in deal:
                    offer = deal["offer"]
                    deal["chart_path"] = chart_path(offer["product_key"], offer.get("store_id"))

    def is_quiet(self, now: datetime) -> bool:
        local = now.astimezone(ZoneInfo(self._hass.config.time_zone)).time()
        if self._start > self._end:
            return local >= self._start or local < self._end
        return self._start <= local < self._end

    @property
    def notify_target(self) -> str:
        return self._target if self._target is not None else default_notify_target(self._hass)

    async def async_update(self, last_scan: str | None, deals: list[dict], fakes: list[dict]) -> None:
        if last_scan is None or (scan := dt_util.parse_datetime(last_scan)) is None:
            return
        quiet = self.is_quiet(dt_util.utcnow())
        state = {}
        batches = {}
        for kind, offers in (("deals", deals), ("fakes", fakes)):
            previous = self._state.get(kind, {})
            visible = {deal["id"]: deal for deal in offers}
            pending = previous.get("pending", {}).copy()
            last_seen = previous.get("seen", {})
            seen = {
                deal_id: {"at": record["at"], "absent": True}
                for deal_id, record in last_seen.items()
                if deal_id not in visible and scan - datetime.fromisoformat(record["at"]) <= _KEEP_FOR
            }
            for deal_id, deal in visible.items():
                record = last_seen.get(deal_id)
                if (deal_id in pending or record is None
                        or record["absent"] and scan - datetime.fromisoformat(record["at"]) >= self._renew_after):
                    pending[deal_id] = deal
                seen[deal_id] = {"at": last_scan, "absent": False}
            state[kind] = {"seen": seen, "pending": pending if quiet else {}}
            batches[kind] = [] if quiet else sorted(
                pending.values(), key=lambda deal: deal["evaluation"].get("score", 0), reverse=True,
            )
        if state != self._state:
            await self._store.async_save(state)
            self._state = state
        if batches["deals"] or batches["fakes"]:
            await self._async_deliver(batches["deals"], batches["fakes"])

    async def _async_deliver(self, deals: list[dict], fakes: list[dict]) -> None:
        paragraphs = []
        for deal in deals:
            path = async_sign_media_path(self._hass, deal["card_path"], _MEDIA_LINK_TTL)
            paragraphs.append(f"![Картка пропозиції]({path})\n\n{render(deal, markdown=True)}")
        if fakes:
            paragraphs.append("**Не ведіться**")
            for fake in fakes:
                path = async_sign_media_path(self._hass, fake["chart_path"], _MEDIA_LINK_TTL)
                paragraphs.append(f"{render(fake, markdown=True)}\n\n[графік ціни]({path})")
        persistent_notification.async_create(
            self._hass, "\n\n".join(paragraphs), _summary_title(len(deals)), _NOTIFICATION_ID,
        )
        for deal in deals:
            self._hass.bus.async_fire(_DEAL_EVENT, deal)
        if deals and (target := self.notify_target):
            await async_notify(self._hass, self._client, target, deals)
