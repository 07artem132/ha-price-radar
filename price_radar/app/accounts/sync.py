"""Позачергова і планова синхронізація підключених кабінетів."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Collection
from datetime import datetime, timedelta
from time import perf_counter

from aiohttp import ClientError

from ..clock import Clock
from ..db import Database, DatabaseUnavailable
from ..http import HostBlocked, HostPaused, http_attempt_budget
from . import CHAINS, AccountReason
from .adapters import AccountFailure, SessionExpired, SyncAdapter
from .budget import BudgetExhausted, RequestBudget
from .store import AccountStore

_LOGGER = logging.getLogger(__name__)
_MANUAL_INTERVAL = timedelta(minutes=10)
_PURCHASE_LOOKBACK = timedelta(days=90)


def can_use_account(row: dict) -> bool:
    return row["state"] == "connected" or (row["state"] == "error" and row["connected_at"] is not None)


class AccountSync:
    def __init__(self, db: Database, store: AccountStore, clock: Clock) -> None:
        self._db, self._store, self._clock = db, store, clock
        self._adapters: dict[str, tuple[SyncAdapter, Callable[[], Awaitable[None]] | None]] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._manual = asyncio.Lock()

    def register_adapter(self, chain: str, adapter: SyncAdapter, *,
                         prepare: Callable[[], Awaitable[None]] | None = None) -> None:
        if chain not in CHAINS:
            raise ValueError("Невідома мережа")
        self._adapters[chain] = adapter, prepare

    def _start(self, row: dict) -> None:
        chain = row["chain"]
        if chain not in self._tasks:
            self._tasks[chain] = asyncio.create_task(self._run(row))

    async def start_connected(self, chains: Collection[str]) -> None:
        async with self._manual:
            try:
                for row in await self._store.list():
                    if row["chain"] in chains and row["chain"] in self._adapters and can_use_account(row):
                        self._start(row)
            except DatabaseUnavailable:
                _LOGGER.warning("Синхронізацію акаунтів пропущено: PostgreSQL недоступний")

    async def start_manual(self, chain: str) -> tuple[str, int]:
        if chain not in CHAINS:
            return "unknown_chain", 404
        if chain not in self._adapters:
            return "unsupported", 501
        async with self._manual:
            now = self._clock.now()
            row = next(row for row in await self._store.list() if row["chain"] == chain)
            if not can_use_account(row):
                return "account_not_connected", 409
            async with self._db.acquire() as connection:
                last = await connection.fetchval("SELECT manual_sync_at FROM chain_accounts WHERE chain = $1", chain)
                if last is not None and now - last < _MANUAL_INTERVAL:
                    return "sync_rate_limited", 429
                if chain in self._tasks:
                    return "sync_running", 409
                await connection.execute("UPDATE chain_accounts SET manual_sync_at = $2 WHERE chain = $1", chain, now)
            self._start(row)
            return "started", 202

    async def cancel(self, chain: str) -> None:
        async with self._manual:
            if (task := self._tasks.get(chain)) is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self._tasks.pop(chain, None)

    async def close(self) -> None:
        await asyncio.gather(*(self.cancel(chain) for chain in tuple(self._tasks)))

    async def _run(self, row: dict) -> None:
        chain = row["chain"]
        started = perf_counter()
        receipts = 0
        _LOGGER.info("Початок синхронізації акаунта мережі %s", chain)
        try:
            adapter, prepare = self._adapters[chain]
            began = self._clock.now()
            since = datetime.fromisoformat(row["last_sync"]) if row["last_sync"] else began - _PURCHASE_LOOKBACK
            budget = RequestBudget(self._db, self._clock, chain, "sync", 200)
            reasons: list[AccountReason] = []
            purchases_done = False
            with http_attempt_budget(budget.charge):
                if prepare is not None:
                    await prepare()
                try:
                    async for receipt in adapter.purchases(since):
                        await self._db.import_account_receipt(receipt)
                        receipts += 1
                    purchases_done = True
                except SessionExpired:
                    raise
                except AccountFailure as exc:
                    _LOGGER.warning("Синхронізація акаунта мережі %s: помилка (%s)", chain, exc.reason)
                    reasons.append(exc.reason)
                try:
                    await self._store.set_bonuses(chain, await adapter.bonuses())
                except SessionExpired:
                    raise
                except AccountFailure as exc:
                    _LOGGER.warning("Синхронізація акаунта мережі %s: помилка (%s)", chain, exc.reason)
                    reasons.append(exc.reason)
                tracked = {ref: key for owner, key, ref, _ in await self._db.active_watch_products() if owner == chain}
                try:
                    personal = await adapter.personal_prices(tuple(tracked)) if tracked else ()
                    await self._db.replace_personal_offers(chain, [(tracked[ref], offer) for ref, offer in personal],
                                                           self._clock.now(), row["connected_at"])
                except SessionExpired:
                    raise
                except AccountFailure as exc:
                    _LOGGER.warning("Синхронізація акаунта мережі %s: помилка (%s)", chain, exc.reason)
                    reasons.append(exc.reason)
            # Новий запуск має побачити завершену задачу після публікації результату.
            async with self._manual:
                if reasons:
                    await self._store.set_state(chain, "error", reasons[0])
                else:
                    await self._store.set_state(chain, "connected")
                if purchases_done:
                    await self._store.mark_synced(chain, began)
        except SessionExpired:
            _LOGGER.warning("Синхронізація акаунта мережі %s: сеанс завершився", chain)
            await self._store.set_state(chain, "expired")
        except AccountFailure as exc:
            _LOGGER.warning("Синхронізація акаунта мережі %s: помилка (%s)", chain, exc.reason)
            await self._store.set_state(chain, "error", exc.reason)
        except (HostPaused, HostBlocked):
            _LOGGER.warning("Синхронізація акаунта мережі %s: запити заблоковано", chain)
            await self._store.set_state(chain, "error", "blocked")
        except (ClientError, OSError):
            _LOGGER.warning("Синхронізація акаунта мережі %s: помилка з’єднання", chain)
            await self._store.set_state(chain, "error", "network")
        except DatabaseUnavailable:
            _LOGGER.warning("Синхронізація акаунта мережі %s перервана: PostgreSQL недоступний", chain)
        except BudgetExhausted:
            pass  # RequestBudget уже записав попередження.
        except Exception:
            _LOGGER.error("Не вдалося синхронізувати акаунт %s.", chain)
        finally:
            self._tasks.pop(chain, None)
            _LOGGER.info("Кінець синхронізації акаунта мережі %s за %.2f с: опрацьовано чеків %d",
                         chain, perf_counter() - started, receipts)
