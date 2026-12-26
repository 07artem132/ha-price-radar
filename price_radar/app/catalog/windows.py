"""Нічний ліміт та окремі транзакції резервування фактичних відправок."""

from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from math import ceil
from typing import Protocol

import asyncpg

from ..clock import KYIV, Clock

_DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class Window:
    window_day: date
    starts_at: datetime
    ends_at: datetime

    def contains(self, now: datetime) -> bool:
        return self.starts_at <= now < self.ends_at


def _instant(local: datetime, *, end: bool) -> datetime:
    first, second = (local.replace(tzinfo=KYIV, fold=fold).astimezone(UTC) for fold in (0, 1))
    if first <= second:
        # У повтореній годині відкриваємося за першим, закриваємося за останнім входженням.
        return second if end else first
    # Неіснуюча місцева хвилина означає сам перехід, а не зсув на розмір пропуску.
    before, after = int(second.timestamp()), int(first.timestamp())
    offset = second.astimezone(KYIV).utcoffset()
    while after - before > 1:
        middle = (before + after) // 2
        if datetime.fromtimestamp(middle, KYIV).utcoffset() == offset:
            before = middle
        else:
            after = middle
    return datetime.fromtimestamp(after, UTC)


def window_bounds(day: date, global_hours: Sequence[str], chain_hours: Sequence[str] | None = None) -> Window:
    """Абсолютні межі; підвікно задано відносно початку глобального за календарем Києва."""
    start, end = map(time.fromisoformat, global_hours if chain_hours is None else chain_hours)
    global_start = time.fromisoformat(global_hours[0])
    if start < global_start:
        start_day = day + _DAY
    else:
        start_day = day
    end_day = start_day + _DAY if end < start else start_day
    return Window(day, _instant(datetime.combine(start_day, start), end=False),
                  _instant(datetime.combine(end_day, end), end=True))


def _live_day(now: datetime, hours: Sequence[str], saved: Window | None) -> date | None:
    local_day = now.astimezone(KYIV).date()
    if saved is None:
        for day in (local_day - _DAY, local_day):
            if window_bounds(day, hours).contains(now):
                return day
        return None
    # Прив'язуємо чинну редакцію до збереженої ночі за перетином абсолютних меж.
    # Це також працює, коли новий початок після півночі має іншу місцеву дату.
    origin = saved.starts_at.astimezone(KYIV).date()
    last_overlap = None
    for delta in (-1, 0, 1):
        day = origin + delta * _DAY
        live = window_bounds(day, hours)
        if max(live.starts_at, saved.starts_at) < min(live.ends_at, saved.ends_at):
            if now < live.ends_at:
                return day
            last_overlap = day
    return last_overlap


def _next_opening(now: datetime, global_hours: Sequence[str], chain_hours: Sequence[str],
                  saved: Window | None) -> datetime:
    day = now.astimezone(KYIV).date()
    if saved is not None:
        day = max(day, saved.window_day + _DAY)
    while True:
        night = window_bounds(day, global_hours)
        slot = window_bounds(day, global_hours, chain_hours)
        if ((saved is None or night.starts_at >= saved.ends_at)
                and now < slot.ends_at and slot.starts_at < slot.ends_at):
            return max(now, slot.starts_at)
        day += _DAY


@dataclass(frozen=True, slots=True)
class _ChainPolicy:
    enabled: bool
    hours: Sequence[str]
    attempt_limit: int | None
    interval_seconds: float


@dataclass(frozen=True, slots=True)
class _Policy:
    revision: int
    global_fields: Mapping
    chains: Mapping

    @property
    def hours(self) -> Sequence[str]:
        return self.global_fields["catalog_window"]["value"]

    @property
    def host_limit(self) -> int:
        return self.global_fields["catalog_host_budget"]["value"]

    @property
    def zakaz_host_limit(self) -> int:
        return self.global_fields["catalog_zakaz_host_budget"]["value"]

    def chain(self, chain: str) -> _ChainPolicy:
        fields = self.chains.get(chain, {})
        global_fields = self.global_fields
        enabled = fields.get("catalog_enabled", global_fields["catalog_enabled"])["value"]
        hours = fields.get("catalog_window", global_fields["catalog_window"])["value"]
        interval = fields.get("catalog_request_interval_seconds", global_fields["catalog_request_interval_seconds"])
        chain_limit = fields.get("catalog_host_budget")
        limit = chain_limit["value"] if chain_limit and chain_limit["source"] == "ha_chain" else None
        return _ChainPolicy(enabled, hours, limit, interval["value"])


@dataclass(frozen=True, slots=True)
class BudgetState:
    window_day: date | None
    starts_at: datetime | None
    ends_at: datetime | None
    remaining: int | None
    host_remaining: int | None
    chain_remaining: int | None
    host_attempts: int | None
    chain_attempts: int
    reason: str | None
    next_at: datetime | None
    interval_seconds: float


class CatalogAttemptDenied(Exception):
    def __init__(self, state: BudgetState) -> None:
        super().__init__(state.reason)
        self.state = state


class _Database(Protocol):
    def acquire(self) -> AbstractAsyncContextManager[asyncpg.Connection]: ...


_SNAPSHOT = """
    SELECT w.*, c.allowed_from AS chain_from, c.allowed_until AS chain_until,
           c.attempt_limit, c.attempts AS chain_attempts,
           h.attempts AS host_attempts, h.last_attempt_at
    FROM (SELECT * FROM catalog_windows ORDER BY window_day DESC LIMIT 1) w
    LEFT JOIN catalog_chain_windows c ON c.window_day = w.window_day AND c.chain = $1
    LEFT JOIN catalog_host_attempts h ON h.window_day = w.window_day AND h.host = $2
"""

_TIGHTEN_CHAIN = """
    UPDATE catalog_chain_windows
    SET allowed_from = GREATEST(allowed_from, $3), allowed_until = LEAST(allowed_until, $4),
        attempt_limit = LEAST(attempt_limit, $5)
    WHERE window_day = $1 AND chain = $2
"""


def _inside_limits(window: Window, start: datetime, end: datetime) -> Window:
    return Window(window.window_day, max(window.starts_at, start), min(window.ends_at, end))


class CatalogWindows:
    def __init__(
        self, clock: Clock, pool: _Database, load_policy: Callable[[asyncpg.Connection], Awaitable[Mapping]],
    ) -> None:
        """`load_policy(conn)` повертає `PolicyRegistry.response` (не сирі значення PATCH)."""
        self._clock = clock
        self._pool = pool
        self._load_policy = load_policy

    async def acquire(self, chain: str, host: str | None = None) -> BudgetState:
        """Зафіксувати/відновити ніч перед роботою, не списуючи спроби."""
        async with self._pool.acquire() as conn, conn.transaction():
            return await self._evaluate(conn, chain, host, write=True)

    async def state(self, chain: str, host: str | None = None) -> BudgetState:
        """Читання для розкладу, health і журналу; без запису або резервування."""
        async with self._pool.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
            return await self._evaluate(conn, chain, host)

    async def permits_commit(self, conn: asyncpg.Connection, chain: str, day: date) -> bool:
        """Нуль залишку після оплати сторінки не скасовує її запису."""
        state = await self._evaluate(conn, chain, None)
        return state.window_day == day and state.reason in (None, "chain_budget_exhausted")

    def charge_for(self, chain: str, window_day: date) -> Callable[[str], Awaitable[None]]:
        """Callback `catalog_attempt_budget`; один успішний виклик дозволяє одну відправку."""
        if window_day is None:
            raise ValueError("Потрібна зафіксована дата вікна каталогу")

        async def charge(host: str) -> None:
            while True:
                async with self._pool.acquire() as conn, conn.transaction():
                    state = await self._evaluate(conn, chain, host, write=True, expected_day=window_day)
                if state.reason is None:
                    # Не відправляти, якщо commit завершився вже поза вікном;
                    # зарезервовану спробу не повертаємо.
                    if state.starts_at <= self._clock.now() < state.ends_at:
                        return
                    state = replace(state, reason="outside_window", next_at=None)
                if state.reason != "interval":
                    raise CatalogAttemptDenied(state)
                await self._clock.sleep((state.next_at - self._clock.now()).total_seconds())

        return charge

    async def _evaluate(
        self, conn: asyncpg.Connection, chain: str, host: str | None, *,
        write: bool = False, expected_day: date | None = None,
    ) -> BudgetState:
        if host is not None:
            host = host.lower().rstrip(".")
        if write:
            # PATCH записує політики і ревізію однією транзакцією. За відсутності
            # рядка ревізії блокування таблиці також захищає від його першої вставки.
            if await conn.fetchval("SELECT 1 FROM settings WHERE key = 'policy_revision' FOR SHARE") is None:
                await conn.execute("LOCK TABLE settings IN SHARE MODE")
            # Резервування всіх ланцюгів і створення ночі мають єдиного серіалізатора.
            await conn.execute("LOCK TABLE catalog_windows IN SHARE ROW EXCLUSIVE MODE")
        response = await self._load_policy(conn)
        policy = _Policy(response["revision"], response["global"], response["chains"])
        row = await conn.fetchrow(_SNAPSHOT, chain, host)
        now = self._clock.now()
        chain_policy = policy.chain(chain)
        saved = Window(row["window_day"], row["starts_at"], row["ends_at"]) if row is not None else None
        active = saved is not None and saved.contains(now)
        live_day = _live_day(now, policy.hours, saved if active else None)
        host_limit = policy.host_limit
        zakaz_limit = policy.zakaz_host_limit
        interval = chain_policy.interval_seconds
        chain_limit = chain_policy.attempt_limit
        chain_attempts = host_attempts = 0
        if active:
            if live_day is None:
                live = slot = Window(saved.window_day, saved.ends_at, saved.ends_at)
            else:
                live = window_bounds(live_day, policy.hours)
                slot = window_bounds(live_day, policy.hours, chain_policy.hours)
            night = _inside_limits(saved, max(row["allowed_from"], live.starts_at),
                                   min(row["allowed_until"], live.ends_at))
            slot = _inside_limits(night, slot.starts_at, slot.ends_at)
            host_limit = min(host_limit, row["host_limit"])
            zakaz_limit = min(zakaz_limit, row["zakaz_host_limit"])
            if row["chain_from"] is not None:
                slot = _inside_limits(slot, row["chain_from"], row["chain_until"])
                if (previous_limit := row["attempt_limit"]) is not None:
                    chain_limit = previous_limit if chain_limit is None else min(chain_limit, previous_limit)
                chain_attempts = row["chain_attempts"]
            host_attempts = row["host_attempts"] or 0
            if write:
                if (night.starts_at, night.ends_at, host_limit, zakaz_limit, policy.revision) != (
                    row["allowed_from"], row["allowed_until"], row["host_limit"], row["zakaz_host_limit"],
                    row["policy_revision"],
                ):
                    await conn.execute("""
                        UPDATE catalog_windows SET allowed_from = $2, allowed_until = $3, host_limit = $4,
                            zakaz_host_limit = $5, policy_revision = $6 WHERE window_day = $1
                    """, saved.window_day, night.starts_at, night.ends_at, host_limit, zakaz_limit, policy.revision)
                if row["policy_revision"] != policy.revision:
                    await conn.executemany(_TIGHTEN_CHAIN, self._chain_params(policy, night, live_day))
                elif row["chain_from"] is not None and (slot.starts_at, slot.ends_at, chain_limit) != (
                    row["chain_from"], row["chain_until"], row["attempt_limit"],
                ):
                    await conn.execute(_TIGHTEN_CHAIN, saved.window_day, chain, slot.starts_at, slot.ends_at, chain_limit)
        elif live_day is not None:
            night = window_bounds(live_day, policy.hours)
            slot = window_bounds(live_day, policy.hours, chain_policy.hours)
            if saved is not None and (live_day <= saved.window_day or night.starts_at < saved.ends_at):
                slot = None
        else:
            slot = None
        if not active and slot is None and row is not None:
            # Поза вікном журнал показує витрати останньої збереженої ночі,
            # а не неіснуючий новий бюджет для політики, що її перекриває.
            host_limit = min(host_limit, row["host_limit"])
            zakaz_limit = min(zakaz_limit, row["zakaz_host_limit"])
            host_attempts = row["host_attempts"] or 0
            chain_attempts = row["chain_attempts"] or 0
            if (previous_limit := row["attempt_limit"]) is not None:
                chain_limit = previous_limit if chain_limit is None else min(chain_limit, previous_limit)

        cap = zakaz_limit if host and (host == "zakaz.ua" or host.endswith(".zakaz.ua")) else host_limit
        host_left = max(0, int(cap) - host_attempts) if host is not None else None
        chain_left = max(0, int(chain_limit) - chain_attempts) if chain_limit is not None else None
        left = host_left if chain_left is None else chain_left if host_left is None else min(chain_left, host_left)
        reason, next_at = None, None
        now = self._clock.now()
        if not chain_policy.enabled or chain not in policy.chains or (active and row["chain_from"] is None):
            reason = "disabled"
        elif expected_day is not None and (saved is None or expected_day != saved.window_day):
            reason = "night_changed"
        elif slot is None or not slot.contains(now) or (expected_day is not None and not active):
            reason = "outside_window"
            if slot is not None and now < slot.starts_at < slot.ends_at and left != 0:
                next_at = slot.starts_at
        elif host_left == 0:
            reason = "host_budget_exhausted"
        elif chain_left == 0:
            reason = "chain_budget_exhausted"
        elif row is not None and (last := row["last_attempt_at"]) is not None:
            if (now - last).total_seconds() < interval:
                if interval < (slot.ends_at - last).total_seconds():
                    next_at = last + timedelta(microseconds=ceil(interval * 1_000_000))
                if next_at is not None and next_at < slot.ends_at:
                    reason = "interval"
                else:
                    reason, next_at = "outside_window", None
        if reason is None:
            next_at = now
            if write and expected_day is not None:
                await conn.execute("""
                    WITH host_attempt AS (
                        INSERT INTO catalog_host_attempts (window_day, host, attempts, last_attempt_at)
                        VALUES ($1, $2, 1, $3) ON CONFLICT (window_day, host) DO UPDATE
                        SET attempts = catalog_host_attempts.attempts + 1, last_attempt_at = EXCLUDED.last_attempt_at
                    )
                    UPDATE catalog_chain_windows SET attempts = attempts + 1 WHERE window_day = $1 AND chain = $4
                """, saved.window_day, host, now, chain)
                host_attempts += 1
                chain_attempts += 1
                host_left -= 1
                if chain_left is not None:
                    chain_left -= 1
                left -= 1
            elif write and not active:
                await self._create(conn, policy, night)
        elif reason != "disabled" and next_at is None:
            next_at = _next_opening(now, policy.hours, chain_policy.hours, saved)
        return BudgetState(
            window_day=slot.window_day if slot is not None else saved.window_day if saved is not None else None,
            starts_at=slot.starts_at if slot is not None else None,
            ends_at=slot.ends_at if slot is not None else None,
            remaining=left,
            host_remaining=host_left,
            chain_remaining=chain_left,
            host_attempts=host_attempts if host is not None else None,
            chain_attempts=chain_attempts,
            reason=reason,
            next_at=next_at,
            interval_seconds=interval,
        )

    @staticmethod
    def _chain_params(policy: _Policy, night: Window, live_day: date | None):
        for chain in policy.chains:
            rules = policy.chain(chain)
            slot = night if live_day is None else window_bounds(live_day, policy.hours, rules.hours)
            slot = _inside_limits(night, slot.starts_at, slot.ends_at)
            yield night.window_day, chain, slot.starts_at, slot.ends_at, rules.attempt_limit

    async def _create(self, conn: asyncpg.Connection, policy: _Policy, night: Window) -> None:
        await conn.execute("""
            INSERT INTO catalog_windows (window_day, starts_at, ends_at, allowed_from, allowed_until,
                                         host_limit, zakaz_host_limit, policy_revision)
            VALUES ($1, $2, $3, $2, $3, $4, $5, $6)
        """, night.window_day, night.starts_at, night.ends_at, policy.host_limit, policy.zakaz_host_limit,
                           policy.revision)
        await conn.executemany("""
            INSERT INTO catalog_chain_windows (window_day, chain, allowed_from, allowed_until, attempt_limit)
            VALUES ($1, $2, $3, $4, $5)
        """, self._chain_params(policy, night, night.window_day))
