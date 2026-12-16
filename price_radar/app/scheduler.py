"""Позачергові й планові скани активного стеження."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from time import perf_counter

from .accounts.budget import RequestBudget
from .accounts.silpo_mcp import SilpoMcp
from .accounts.silpo_prices import overlay_price
from .accounts.store import AccountStore
from .accounts.sync import AccountSync, can_use_account
from .analysis import Evaluation, best_offer
from .clock import KYIV, Clock
from .db import Database, DatabaseUnavailable
from .discovery import Discovery
from .geo import distance_km
from .http import http_attempt_budget
from .matching import Matching
from .messages import deal_id, messages
from .payloads import evaluation_payload, json_fields, offer_payload
from .providers.base import Offer, ProviderError, Stock, Store
from .purchases import Habit, PurchaseStats, purchase_stats

DEFAULT_TIMES = (time(8), time(18))
_LOGGER = logging.getLogger(__name__)


def next_run(now: datetime, scan_times: Sequence[time] = DEFAULT_TIMES) -> datetime:
    today = now.astimezone(KYIV).date()
    times = sorted(scan_times or DEFAULT_TIMES)
    for hour in times:
        scheduled = datetime.combine(today, hour, KYIV).astimezone(UTC)
        if scheduled > now:
            return scheduled
    return datetime.combine(today + timedelta(days=1), times[0], KYIV).astimezone(UTC)


class Scheduler:
    def __init__(self, database: Database, discovery: Discovery, matching: Matching, clock: Clock,
                 scan_times: Sequence[str], accounts: AccountStore, sync: AccountSync, silpo_prices: SilpoMcp) -> None:
        self._db = database
        self._discovery = discovery
        self._matching = matching
        self._clock = clock
        self._times = tuple(time.fromisoformat(value) for value in scan_times) or DEFAULT_TIMES
        self._accounts, self._sync, self._silpo_prices = accounts, sync, silpo_prices
        self.price_diagnostics: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[bool] | None = None
        self._follow_up = False

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def start(self, *, follow_up: bool = False) -> bool:
        if self.running:
            self._follow_up |= follow_up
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
            scheduled = next_run(now, self._times)
            await self._clock.sleep((scheduled - now).total_seconds())
            # Один скан покриває всі планові запуски, пропущені до готовності БД.
            while True:
                await self._db.wait_ready()
                await self.start()
                if await asyncio.shield(self._task):
                    if scheduled.astimezone(KYIV).time() == min(self._times):
                        await self._sync.start_connected()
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
            while True:
                self._follow_up = False
                result = await self._scan_once()
                if not self._follow_up:
                    return result
        finally:
            self._lock.release()

    async def _scan_once(self) -> bool:
        started = perf_counter()
        _LOGGER.info("Початок скану")
        try:
            if not await self._db.check_ready():
                _LOGGER.warning("Скан пропущено: PostgreSQL недоступний")
                return False
            self.price_diagnostics.clear()
            if not await self._discovery.enabled_chains():
                _LOGGER.info("Скан пропущено: немає увімкнених мереж")
                return True
            active = await self._db.active_watch_products()
            due = await self._matching.due_needs()
            observed = []
            stores_scanned = 0
            if active or due:
                stores = await self._discovery.selected_stores(refresh=True)
                if stores and due:
                    await self._matching.refresh_needs(stores, due)
                    active = await self._db.active_watch_products()
                products = defaultdict(list)
                for chain, key, ref, _ in active:
                    products[chain].append((key, ref))
                results = await asyncio.gather(*(self._scan_store(store, products[store.chain])
                                                 for store in stores if store.chain in products),
                                               return_exceptions=True)
                stores_scanned = len(results)
                failed = set()
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                    offers, failed_chain = result
                    observed.extend(offers)
                    if failed_chain is not None:
                        failed.add(failed_chain)
                if stores:
                    await self._matching.refresh(stores, observed, failed)
                    active = await self._db.active_watch_products()
            now = self._clock.now()
            await self._db.prune(now)
            watches = {key: units for _, key, _, units in active}
            snapshots, best, best_habitual = await self._snapshots(observed, watches) if observed else ([], {}, {})
            await self._db.finish_scan(now, snapshots, best, best_habitual)
        except DatabaseUnavailable:
            _LOGGER.warning("Скан перервано: PostgreSQL недоступний")
            return False
        if _LOGGER.isEnabledFor(logging.INFO):
            deals = sum(item["evaluation"]["verdict"] in ("good", "great") for item in snapshots)
            _LOGGER.info("Скан завершено за %.2f с: магазинів %d, товарів %d, вигідних пропозицій %d",
                         perf_counter() - started, stores_scanned, len(watches), deals)
        return True

    async def _snapshots(self, observed: list[tuple[Offer, Store]], watches: dict[str, dict[int, str | None]]
                         ) -> tuple[list[dict], dict[int, dict], dict[int, dict]]:
        settings = await self._db.discovery_settings()
        home = (settings["latitude"], settings["longitude"])
        candidates: dict[int, list[Offer]] = defaultdict(list)
        stores = {}
        needs = set()
        for offer, store in observed:
            if (units := watches.get(offer.product_key)) is None:
                continue
            for watch_id, unit in units.items():
                if unit is None or (offer.unit_price is not None and offer.unit_price_unit == unit):
                    candidates[watch_id].append(offer)
                    if unit is not None:
                        needs.add(watch_id)
            stores[(offer.chain, offer.store_id)] = store

        today = self._clock.today()
        bought = await self._db.purchases_for(candidates.keys(), today)
        purchases = {watch_id: stats for watch_id, rows in bought.items()
                     if (stats := purchase_stats(rows, today)) is not None}
        snapshots = []
        winners, habitual_winners = {}, {}

        def winner(item):
            offer, evaluation = item
            return {**offer_payload(offer), "evaluation": evaluation_payload(evaluation), "not_found_since": None}

        for watch_id, evaluated in (await self._confirm_deal_stock(candidates, stores, purchases)).items():
            habit = Habit(bought.get(watch_id, ()), today) if watch_id in needs else None
            habitual = {offer.product_key for offer, _ in evaluated
                        if habit is not None and habit.matches(offer.title, offer.brand)}
            best = best_offer(evaluated)
            if best is not None:
                winners[watch_id] = winner(best)
                habitual_best = best_offer(item for item in evaluated if item[0].product_key in habitual)
                if habitual_best is not None and habitual_best != best:
                    habitual_winners[watch_id] = winner(habitual_best)
            fake = max((item for item in evaluated if item[1].verdict == "fake"),
                       key=lambda item: item[1].claimed_pct, default=None)
            selected = [fake] if fake else []
            deals = [item for item in evaluated if item[1].verdict in ("great", "good")
                     and item[0].stock in ("in_stock", "running_out")]
            available = best_offer(deals)
            if available is not None:
                selected.append(available)
                habitual_deal = best_offer(item for item in deals if item[0].product_key in habitual)
                if habitual_deal is not None and habitual_deal != available:
                    selected.append(habitual_deal)
            purchase = purchases.get(watch_id)
            purchase_payload = json_fields(purchase) if purchase is not None else None
            for offer, evaluation in selected:
                store = stores[(offer.chain, offer.store_id)]
                chain_name = self._discovery.registry[offer.chain].name
                distance = distance_km(home, (store.lat, store.lon))
                message, parts = messages(offer, evaluation, store, chain_name=chain_name,
                                          distance_km=distance, purchase=purchase)
                snapshots.append({"id": deal_id(offer), "watch_id": watch_id, "offer": offer_payload(offer),
                                  "evaluation": evaluation_payload(evaluation), "habitual": offer.product_key in habitual,
                                  "chain_name": chain_name, "store_address": store.address, "distance_km": distance,
                                  "purchase": purchase_payload, "message": message, "message_parts": parts})
        return snapshots, winners, habitual_winners

    async def _confirm_deal_stock(self, candidates: dict[int, list[Offer]], stores: dict[tuple[str, str], Store],
                                  purchases: dict[int, PurchaseStats]) -> dict[int, list[tuple[Offer, Evaluation]]]:
        evaluated = await self._matching.evaluate_groups(candidates, purchases)
        checked = set()

        async def check(store: Store, offers: list[Offer]) -> dict[str, Stock]:
            started = self._clock.now()
            provider = self._discovery.registry[store.chain].provider
            try:
                stocks = await provider.availability(store, offers)
            except ProviderError as exc:
                _LOGGER.warning("Перевірка наявності в мережі %s: помилка провайдера (%s)", store.chain, exc.kind)
                self._discovery.record_provider_result(store.chain, exc)
                return {}
            await self._db.record_availability(store.store_id, {k: (s, None) for k, s in stocks.items()
                                                                if s != "unknown"}, started)
            return stocks

        # Після вилучення відсутнього з порівняння інший товар може стати вигідним кандидатом.
        while True:
            pending: dict[tuple[str, str], list[Offer]] = defaultdict(list)
            for group in evaluated.values():
                for offer, evaluation in group:
                    key = offer.product_key
                    if offer.stock == "unknown" and evaluation.verdict in ("great", "good") and key not in checked:
                        pending[(offer.chain, offer.store_id)].append(offer)
                        checked.add(key)
            if not pending:
                return evaluated

            resolved = {key: stock for result in await asyncio.gather(
                *(check(stores[location], offers) for location, offers in pending.items())
            ) for key, stock in result.items() if stock != "unknown"}
            if not resolved:
                return evaluated
            changed = {watch_id: [replace(offer, stock=resolved[offer.product_key], stock_qty=None)
                                  if offer.product_key in resolved else offer for offer in offers]
                       for watch_id, offers in candidates.items() if any(o.product_key in resolved for o in offers)}
            candidates.update(changed)
            evaluated.update(await self._matching.evaluate_groups(changed, purchases))

    async def _scan_store(self, store: Store, products: list[tuple[str, str]]
                          ) -> tuple[list[tuple[Offer, Store]], str | None]:
        provider = self._discovery.registry[store.chain].provider
        observed = []
        error = None
        warned = set()
        answered = False
        stop_provider = None
        budget = None
        catalog = {}
        if store.chain == "silpo":
            silpo = next(row for row in await self._accounts.list() if row["chain"] == "silpo")
            if can_use_account(silpo) and silpo["reason"] in (None, "tools_changed"):
                budget = RequestBudget(self._db, self._clock, store.chain, "prices", len(products) + 20)
                catalog = await self._db.products_by_key([key for key, _ in products])
        divergences = 0
        used_fallback = False
        for key, ref in products:
            offer = None
            failure = stop_provider
            if failure is None:
                try:
                    offer = await provider.fetch_offer(store, ref)
                except ProviderError as exc:
                    failure = error = exc
                    if exc.kind not in warned:
                        _LOGGER.warning("Скан мережі %s: помилка провайдера (%s)", store.chain, exc.kind)
                        warned.add(exc.kind)
                    if exc.kind in ("blocked", "paused"):
                        stop_provider = exc
            if budget is None and failure is not None:
                if stop_provider is not None:
                    break
                continue
            answered |= failure is None
            now = self._clock.now()
            from_mcp = False
            if budget is not None:
                product = catalog[key]
                with http_attempt_budget(budget.charge):
                    result = await overlay_price(self._silpo_prices, store, key, offer, failure, now,
                                                 product_title=product["title"], product_url=product["url"])
                if result.personal is not None:
                    await self._db.record_personal_offer(store.chain, key, result.personal, now, silpo["connected_at"])
                offer, from_mcp = result.offer, result.from_mcp
                divergences += result.divergence
                used_fallback |= result.source == "mcp"
            if offer is not None:
                answered = True
                observed_offer = await self._db.record_observation(offer, now, from_mcp=from_mcp)
                if from_mcp and abs(offer.price - observed_offer.price) > observed_offer.price / 100:
                    divergences += 1
                observed.append((observed_offer, store))
            elif failure is None:
                await self._db.mark_not_found(key, store.store_id, now)
        if budget is not None:
            self.price_diagnostics[store.chain] = {
                "price_divergences": divergences, **({"source": "mcp"} if used_fallback else {}),
            }
        await self._discovery.report_scan(store, error, failed=not answered)
        _LOGGER.info("Скан мережі %s: товарів %d, пропозицій %d", store.chain, len(products), len(observed))
        return observed, store.chain if error is not None else None
