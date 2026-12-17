"""Запис лише у явно налаштований Local to-do з перевіркою кожного пункту."""

from asyncio import Lock
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from fractions import Fraction
from typing import Literal
from uuid import uuid4

from homeassistant.components.todo.const import (
    ATTR_DESCRIPTION, ATTR_STATUS, DOMAIN, TodoItemStatus, TodoListEntityFeature, TodoServices,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_SUPPORTED_FEATURES, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry

from .const import CONF_PICKUP_TODO_ENTITY, CONF_TODO_ENTITY, PLAN_MARKER

type TodoKind = Literal["shopping", "pickup"]
type TodoOutcome = Literal["added", "present", "error", "uncertain", "cancelled"]
TODO_KINDS: tuple[TodoKind, ...] = ("shopping", "pickup")
_FEATURES = TodoListEntityFeature.CREATE_TODO_ITEM | TodoListEntityFeature.SET_DESCRIPTION_ON_ITEM
_SALE_UNITS = {"piece": "шт.", "pack": "уп.", "kg": "кг"}


@dataclass(frozen=True, slots=True)
class TodoTarget:
    entity_id: str | None
    name: str
    status: str
    registry_id: str | None = None


@dataclass(frozen=True, slots=True)
class TodoRow:
    id: str
    summary: str
    description: str


def todo_target(hass: HomeAssistant, options: Mapping, kind: TodoKind) -> TodoTarget:
    entity_id = options.get(CONF_TODO_ENTITY if kind == "shopping" else CONF_PICKUP_TODO_ENTITY)
    if not entity_id:
        return TodoTarget(None, "", "unconfigured")
    state = hass.states.get(entity_id)
    registered = entity_registry.async_get(hass).async_get(entity_id)
    name = (state.name if state else None) or (
        (registered.name or registered.original_name) if registered else None
    ) or entity_id
    if registered is None or registered.domain != DOMAIN or registered.platform != "local_todo":
        return TodoTarget(entity_id, name, "unsupported_platform")
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN) or registered.disabled:
        return TodoTarget(entity_id, name, "unavailable", registered.id)
    if state.attributes.get(ATTR_SUPPORTED_FEATURES, 0) & _FEATURES != _FEATURES:
        return TodoTarget(entity_id, name, "unsupported_features", registered.id)
    return TodoTarget(entity_id, name, "ready", registered.id)


def _exact_amount(value: str) -> str:
    fraction = Fraction(value)
    denominator = fraction.denominator
    twos = fives = 0
    while denominator % 2 == 0:
        twos += 1
        denominator //= 2
    while denominator % 5 == 0:
        fives += 1
        denominator //= 5
    if denominator != 1:
        return str(fraction)
    scale = max(twos, fives)
    if not scale:
        return str(fraction.numerator)
    digits = str(fraction.numerator * 2 ** (scale - twos) * 5 ** (scale - fives)).zfill(scale + 1)
    return f"{digits[:-scale]}.{digits[-scale:]}"


def pickup_rows(plan_id: str, plan: dict) -> Iterable[TodoRow]:
    marker = f"{PLAN_MARKER}{plan_id}"
    for group in plan["stores"]:
        name = group["store"]["name"]
        for item in group["items"]:
            if "recipe" in plan:
                quantity = f"{_exact_amount(item['confirmed_quantity'])} {_SALE_UNITS[item['sale_unit']]}"
                whole, cents = divmod(item["sum_cents"], 100)
                total = f"{whole}.{cents:02d}"
            else:
                quantity, total = f"{item['quantity']:g}", f"{item['sum']:.2f}"
            yield TodoRow("", f"{item['title']} × {quantity} — {name}, {total} ₴", marker)


class TodoWriter:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self._hass = hass
        self._entry = entry
        self._active = True
        self._locks: dict[str, Lock] = {}
        self._targets: dict[TodoKind, tuple[TodoTarget, str]] = {}

    @callback
    def target(self, kind: TodoKind) -> tuple[TodoTarget, str]:
        target = todo_target(self._hass, self._entry.options, kind)
        previous = self._targets.get(kind)
        if previous is None or previous[0] != target:
            previous = self._targets[kind] = (target, str(uuid4()))
        return previous

    @callback
    def async_options_changed(self) -> None:
        for kind in TODO_KINDS:
            self.target(kind)

    @callback
    def stop(self) -> None:
        self._active = False

    async def _existing(self, target: dict, context: Context | None) -> Counter:
        response = await self._hass.services.async_call(
            DOMAIN, TodoServices.GET_ITEMS, {ATTR_STATUS: [TodoItemStatus.NEEDS_ACTION]}, target=target,
            context=context, blocking=True, return_response=True,
        )
        if not response or target["entity_id"] not in response:
            raise HomeAssistantError("Список Home Assistant недоступний")
        return Counter((item["summary"], item.get(ATTR_DESCRIPTION)) for item in response[target["entity_id"]]["items"])

    async def async_write(
        self, kind: TodoKind, revision: str, rows: Iterable[TodoRow], *,
        report: Callable[[TodoRow, TodoOutcome], Awaitable[bool]],
        authorize: Callable[[TodoRow], Awaitable[bool]] | None = None,
        current: Callable[[], bool] | None = None, context: Context | None = None,
    ) -> bool:
        destination, current_revision = self.target(kind)
        entity_id = destination.entity_id

        def target_current() -> bool:
            return self._active and self.target(kind)[1] == revision

        if entity_id is None or destination.status != "ready" or revision != current_revision or not self._active:
            for row in rows:
                await report(row, "cancelled")
                break
            return False
        target = {"entity_id": entity_id}
        lock = self._locks.get(entity_id)
        if lock is None:
            lock = self._locks[entity_id] = Lock()
        async with lock:
            existing = None
            used: Counter = Counter()
            for row in rows:
                if not target_current() or (current is not None and not current()):
                    await report(row, "cancelled")
                    return False
                if existing is None:
                    try:
                        existing = await self._existing(target, context)
                    except (HomeAssistantError, TimeoutError):
                        await report(row, "error")
                        return False
                if not target_current() or (current is not None and not current()):
                    await report(row, "cancelled")
                    return False
                key = (row.summary, row.description)
                if used[key] < existing[key]:
                    used[key] += 1
                    if not await report(row, "present"):
                        return False
                    continue
                if authorize is not None and not await authorize(row):
                    await report(row, "cancelled")
                    return False
                if not target_current() or (current is not None and not current()):
                    await report(row, "cancelled")
                    return False
                try:
                    await self._hass.services.async_call(
                        DOMAIN, TodoServices.ADD_ITEM, {"item": row.summary, ATTR_DESCRIPTION: row.description},
                        target=target, context=context, blocking=True,
                    )
                except (HomeAssistantError, TimeoutError) as error:
                    outcome: TodoOutcome = "error" if isinstance(error, ServiceValidationError) else "uncertain"
                    if target_current():
                        try:
                            reconciled = await self._existing(target, context)
                        except (HomeAssistantError, TimeoutError):
                            pass
                        else:
                            if target_current() and reconciled[key] > used[key]:
                                outcome = "added"
                    if outcome != "added":
                        await report(row, outcome)
                        return False
                # A subsequent identical line needs its own occurrence, not the one just created.
                used[key] += 1
                if not await report(row, "added"):
                    return False
        return True
