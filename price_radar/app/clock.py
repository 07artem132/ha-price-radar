"""Єдине джерело часу для операцій застосунку і тестів."""

import asyncio
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

KYIV = ZoneInfo("Europe/Kyiv")


class Clock:
    def now(self) -> datetime:
        return datetime.now(UTC)

    def today(self) -> date:
        return self.now().astimezone(KYIV).date()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class ManualClock(Clock):
    def __init__(self, now: datetime) -> None:
        self._now = now.astimezone(UTC)
        self._waiters: dict[asyncio.Future[None], datetime] = {}

    def now(self) -> datetime:
        return self._now

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future = asyncio.get_running_loop().create_future()
        self._waiters[future] = self._now + timedelta(seconds=seconds)
        try:
            await future
        finally:
            self._waiters.pop(future)

    def advance(self, delta: timedelta) -> None:
        self._now += delta
        for future, deadline in self._waiters.items():
            if deadline <= self._now and not future.done():
                future.set_result(None)
