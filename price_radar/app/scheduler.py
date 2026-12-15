"""Позачергові й планові скани активного стеження."""

import asyncio
from collections import defaultdict
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime, time, timedelta

from .clock import KYIV, Clock
from .db import Database, DatabaseUnavailable
from .discovery import Discovery
from .providers.base import ProviderError, Store

DEFAULT_TIMES = (time(8), time(18))


def next_run(now: datetime, scan_times: Sequence[time] = DEFAULT_TIMES) -> datetime:
    today = now.astimezone(KYIV).date()
    times = sorted(scan_times or DEFAULT_TIMES)
    for hour in times:
        scheduled = datetime.combine(today, hour, KYIV).astimezone(UTC)
        if scheduled > now:
            return scheduled
    return datetime.combine(today + timedelta(days=1), times[0], KYIV).astimezone(UTC)


class Scheduler:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock, scan_times: Sequence[str]) -> None:
        self._db = database
        self._discovery = discovery
        self._clock = clock
        self._times = tuple(time.fromisoformat(value) for value in scan_times)
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[bool] | None = None

    async def start(self) -> bool:
        if self._lock.locked():
            return False
        await self._lock.acquire()
        self._task = asyncio.create_task(self._scan_locked())
        return True

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._run_scans())
            tasks.create_task(self._run_prune())

    async def _run_scans(self) -> None:
        while True:
            now = self._clock.now()
            await self._clock.sleep((next_run(now, self._times) - now).total_seconds())
            # Один скан покриває всі планові запуски, пропущені до готовності БД.
            while True:
                await self._db.wait_ready()
                await self.start()
                if await asyncio.shield(self._task):
                    break

    async def _run_prune(self) -> None:
        while True:
            await self._db.wait_ready()
            now = self._clock.now()
            try:
                await self._db.prune(now)
            except DatabaseUnavailable:
                continue
            midnight = next_run(now, (time.min,))
            await self._clock.sleep((midnight - self._clock.now()).total_seconds())

    async def _scan_locked(self) -> bool:
        try:
            if not await self._db.check_ready():
                return False
            if not await self._discovery.enabled_chains():
                return True
            products = defaultdict(list)
            for chain, key, ref in await self._db.active_watch_products():
                products[chain].append((key, ref))
            if products:
                stores = await self._discovery.selected_stores(refresh=True)
                results = await asyncio.gather(*(self._scan_store(store, products[store.chain])
                                                 for store in stores if store.chain in products),
                                               return_exceptions=True)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
            now = self._clock.now()
            await self._db.prune(now)
            await self._db.finish_scan(now)
        except DatabaseUnavailable:
            return False
        finally:
            self._lock.release()
        return True

    async def _scan_store(self, store: Store, products: list[tuple[str, str]]) -> None:
        provider = self._discovery.registry[store.chain].provider
        error = None
        answered = False
        for key, ref in products:
            try:
                offer = await provider.fetch_offer(store, ref)
            except ProviderError as exc:
                error = exc
                if exc.kind in ("blocked", "paused"):
                    break
                continue
            answered = True
            now = self._clock.now()
            if offer is None:
                await self._db.mark_not_found(key, store.store_id, now)
            else:
                await self._db.record_observation(offer, now)
        await self._discovery.report_scan(store, error, failed=not answered)
