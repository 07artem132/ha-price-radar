"""Короткочасний сеанс запису рецептів через внутрішній API add-on'а."""

from asyncio import CancelledError
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID, uuid4

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from .client import AddonClient, AddonError, AddonResponseError
from .todo_writer import TODO_KINDS, TodoKind, TodoOutcome, TodoRow, TodoWriter


@dataclass(frozen=True, slots=True)
class _Command:
    id: str
    kind: TodoKind
    revision: str
    expires: datetime
    rows: tuple[TodoRow, ...]

    @classmethod
    def parse(cls, payload: dict) -> "_Command":
        try:
            command_id = str(UUID(payload["id"]))
            kind, revision = payload["kind"], payload["revision"]
            expires = dt_util.parse_datetime(payload["expires_at"])
            rows = tuple(TodoRow(row["id"], row["summary"], row["description"]) for row in payload["rows"])
            if (kind not in TODO_KINDS or not isinstance(revision, str) or expires is None or expires.tzinfo is None
                    or not rows or any(not all(isinstance(text, str) and text for text in
                                               (row.id, row.summary, row.description)) for row in rows)
                    or len({row.id for row in rows}) != len(rows)):
                raise ValueError
        except (KeyError, TypeError, AttributeError, ValueError) as error:
            raise AddonError("invalid_recipe_command") from error
        return cls(command_id, kind, revision, expires, rows)


class RecipeCommandConsumer:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, client: AddonClient, writer: TodoWriter) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._writer = writer
        self._session = str(uuid4())
        self._active = True
        self._task = None
        self._timer = None

    @callback
    def async_start(self, _now: datetime | None = None) -> None:
        self._timer = None
        self._task = self._entry.async_create_background_task(
            self._hass, self._poll(), "price_radar_recipe_commands",
        )

    def _targets(self) -> dict:
        return {kind: {"revision": revision, "name": target.name, "status": target.status}
                for kind in TODO_KINDS for target, revision in (self._writer.target(kind),)}

    async def _poll(self) -> None:
        delay = 1
        try:
            payload = await self._client.async_claim_recipe_command(self._session, self._targets())
            if payload is not None:
                await self._write(_Command.parse(payload))
        except AddonError:
            delay = 5
        finally:
            if self._active:
                self._timer = async_call_later(self._hass, delay, self.async_start)

    async def _write(self, command: _Command) -> None:
        async def authorize(row: TodoRow) -> bool:
            try:
                await self._client.async_report_recipe_command(command.id, self._session, row.id, "ready")
            except AddonError:
                # Загублене підтвердження не дає права на запис або повтор запиту ready.
                return False
            return True

        async def report(row: TodoRow, status: TodoOutcome) -> bool:
            for _ in range(2):
                try:
                    await self._client.async_report_recipe_command(command.id, self._session, row.id, status)
                except AddonResponseError:
                    return False
                except AddonError:
                    continue
                return True
            return False

        await self._writer.async_write(
            command.kind, command.revision, command.rows, report=report, authorize=authorize,
            current=lambda: self._active and dt_util.utcnow() < command.expires,
        )

    async def async_stop(self) -> None:
        if not self._active:
            return
        self._active = False
        self._writer.stop()
        if self._timer is not None:
            self._timer()
        if self._task is not None:
            self._task.cancel()
            with suppress(CancelledError):
                await self._task
            with suppress(AddonError):
                await self._client.async_claim_recipe_command(self._session, self._targets(), close=True)
