"""Позачергові й планові скани активного стеження."""

import asyncio
import logging
from collections import defaultdict
from collections.abc import Mapping, Sequence
from contextlib import nullcontext, suppress
from dataclasses import replace
from datetime import UTC, datetime, time, timedelta
from time import perf_counter

from .accounts.budget import RequestBudget
from .accounts.silpo_mcp import SilpoMcp
from .accounts.silpo_prices import overlay_price
from .accounts.store import AccountStore
from .accounts.sync import AccountSync, can_use_account
from .analysis import Evaluation, best_offer
from .catalog.capacity import measure_storage
from .catalog.enrichment import CatalogEnrichment
from .catalog.publication import prune_snapshots
from .catalog.runs import CollectionWork, StaleWork
from .catalog.worker import CatalogWorker
from .online.service import OnlineService
from .clock import KYIV, Clock
from .db import Database, DatabaseUnavailable
from .discovery import Discovery
from .geo import distance_km
from .http import http_attempt_budget
from .matching import Matching
from .messages import deal_id, messages
from .payloads import evaluation_payload, json_fields, offer_payload
from .price_targets import PRICE_TARGETS_KEY
from .providers.base import Offer, ProviderError, Stock, Store
from .purchases import Habit, PurchaseStats, purchase_stats
from .reference.collection import ReferenceSources
from .render_cache import RenderCache
from .settings import DEFAULT_SCAN_TIMES, NEED_CANDIDATE_LIMIT, NEED_MATCH_INTERVAL_DAYS, PROMOTION_EVIDENCE
from .target_scan import TargetScan

DEFAULT_TIMES = tuple(map(time.fromisoformat, DEFAULT_SCAN_TIMES))
_LOGGER = logging.getLogger(__name__)


def next_run(now: datetime, scan_times: Sequence[time] = DEFAULT_TIMES) -> datetime:
    day = now.astimezone(KYIV).date()
    times = sorted(scan_times or DEFAULT_TIMES)
    while True:
        for hour in times:
            local = datetime.combine(day, hour, KYIV)
            scheduled = local.astimezone(UTC)
            if scheduled > now and scheduled.astimezone(KYIV) == local:
                return scheduled
        day += timedelta(days=1)


def next_runs(now: datetime, schedules: Mapping[str, Sequence[time]]) -> dict[str, datetime]:
    return {chain: next_run(now, times) for chain, times in schedules.items()}


class Scheduler:
    def __init__(self, database: Database, discovery: Discovery, matching: Matching, clock: Clock,
                 accounts: AccountStore, sync: AccountSync, silpo_prices: SilpoMcp, renders: RenderCache, *,
                 reference: ReferenceSources, online: OnlineService | None = None,
                 enrichment: CatalogEnrichment | None = None) -> None:
        self._db = database
        self._discovery = discovery
        self._matching = matching
        self._clock = clock
        self._renders = renders
        self._times: dict[str, tuple[time, ...]] = {}
        self._changed = asyncio.Event()
        self._schedule_start = clock.now()
        self._generation = 0
        self._pending: set[str] = set()
        self._pending_morning: set[str] = set()
        self._reference = reference
        self._accounts, self._sync, self._silpo_prices = accounts, sync, silpo_prices
        self.price_diagnostics: dict[str, dict] = {}
        self._lock = asyncio.Lock()
        self._scan_started = asyncio.Event()
        self._scan_idle = asyncio.Event()
        self._scan_idle.set()
        self._task: asyncio.Task[None] | None = None
        self._follow_up = False
        self.catalog = CatalogWorker(database, discovery, clock, scanning=lambda: self.running, online=online,
                                     enrichment=enrichment,
                                     scheduled=lambda: min(next_runs(clock.now(), self._times).values(), default=None))

    def apply_settings(self, discovery: dict, policy: dict, *, initial: bool = False) -> None:
        registry = self._discovery.policy
        enabled = (discovery["chains"] or registry.chains) if discovery else ()
        values = policy.get("values", {})
        self.catalog.configure(registry.resolve("catalog_enabled", values, discovery)["value"] or any(
            registry.resolve("catalog_enabled", values, discovery, chain)["value"] for chain in enabled
        ))
        schedules = {chain: tuple(map(time.fromisoformat,
                                      registry.resolve("scan_times", values, discovery, chain)["value"]))
                     for chain in enabled}
        if schedules != self._times:
            if not initial:
                self._schedule_start = self._clock.now()
            self._times = schedules
            self._generation += 1
            self._pending.clear()
            self._pending_morning.clear()
            self._changed.set()

    @property
    def running(self) -> bool:
        return self._lock.locked()

    async def wait_scan_started(self) -> None:
        await self._scan_started.wait()

    async def wait_scan_idle(self) -> None:
        await self._scan_idle.wait()

    async def start(self, *, follow_up: bool = False) -> bool:
        if self.running:
            self._follow_up |= follow_up
            return False
        await self._start_locked(manual=True)
        return True

    async def _start_locked(self, *, manual: bool) -> None:
        await self._lock.acquire()
        self._scan_idle.clear()
        self._scan_started.set()
        self.catalog.wake()
        self._task = asyncio.create_task(self._scan_locked(manual=manual))

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self._reference.close()

    async def run(self) -> None:
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self._run_scans())
            tasks.create_task(self._run_prune())
            tasks.create_task(self.catalog.run())

    async def _run_scans(self) -> None:
        while True:
            await self._db.wait_ready()
            generation = self._generation
            try:
                discovery, policy = await self._db.settings_state()
            except DatabaseUnavailable:
                continue
            if generation == self._generation:
                self.apply_settings(discovery, policy, initial=True)
            break
        generation = -1
        while True:
            if generation != self._generation:
                generation = self._generation
                self._changed.clear()
                runs = next_runs(self._schedule_start, self._times)
            now = self._clock.now()
            due = {chain for chain, scheduled in runs.items() if scheduled <= now}
            if due:
                self._pending.update(due)
                for chain in due:
                    times = self._times[chain] or DEFAULT_TIMES
                    day = runs[chain].astimezone(KYIV).date()
                    midnight = datetime.combine(day, time.min, KYIV).astimezone(UTC)
                    if runs[chain] == next_run(midnight - timedelta(microseconds=1), times):
                        self._pending_morning.add(chain)
                    runs[chain] = next_run(now, times)
                if not self.running:
                    await self._start_locked(manual=False)
            if not runs:
                await self._changed.wait()
            else:
                timer = asyncio.create_task(self._sleep_until(min(runs.values())))
                change = asyncio.create_task(self._changed.wait())
                try:
                    await asyncio.wait((timer, change), return_when=asyncio.FIRST_COMPLETED)
                finally:
                    timer.cancel()
                    change.cancel()
                    await asyncio.gather(timer, change, return_exceptions=True)

    async def _sleep_until(self, deadline: datetime) -> None:
        await self._clock.sleep((deadline - self._clock.now()).total_seconds())

    async def _run_prune(self) -> None:
        while True:
            await self._db.wait_ready()
            now = self._clock.now()
            try:
                await self._discovery.prune()
                await self._renders.prune_cards()
                if self._db.schema_version >= 46:
                    await self._db.maintain_history_storage()
                if self._db.schema_version >= 37:
                    while not self.running:
                        deleted = await self._db.prune_history_batch(now)
                        if max(deleted) < 256:
                            break
                        await asyncio.sleep(0)
                if self._db.schema_version >= 43:
                    async with self._db.acquire() as conn:
                        await measure_storage(conn, now=now)
                    while not self.running:
                        async with self._db.acquire() as conn:
                            if not await prune_snapshots(conn):
                                break
                        await asyncio.sleep(0)
            except DatabaseUnavailable:
                continue
            midnight = next_run(now, (time.min,))
            await self._sleep_until(midnight)

    async def _scan_locked(self, *, manual: bool) -> None:
        try:
            while manual or self._pending:
                if not manual:
                    await self._db.wait_ready()
                    if not self._pending:
                        manual, self._follow_up = self._follow_up, False
                        continue
                generation = self._generation
                if manual:
                    await self._scan_once(None)
                else:
                    chains, self._pending = self._pending, set()
                    morning, self._pending_morning = self._pending_morning, set()
                    succeeded = await self._scan_once(chains)
                    if succeeded is not None and morning and generation == self._generation:
                        self._reference.start()
                    if succeeded:
                        await self._sync.start_scheduled(succeeded, self._discovery.policy, self.catalog.runs)
                    elif succeeded is None and generation == self._generation:
                        self._pending.update(chains)
                        self._pending_morning.update(morning)
                manual, self._follow_up = self._follow_up, False
        finally:
            self._lock.release()
            self._scan_started.clear()
            self._scan_idle.set()
            self.catalog.wake()

    async def _scan_once(self, chains: set[str] | None) -> set[str] | None:
        started = perf_counter()
        _LOGGER.info("Початок скану")
        try:
            if not await self._db.check_ready():
                _LOGGER.warning("Скан пропущено: PostgreSQL недоступний")
                return None
            if await self._discovery.prune(activate=True):
                await self._renders.prune_cards()
            settings, policy = await self._db.settings_state()
            values = policy["values"]
            enabled = set(settings["chains"] or self._discovery.registry) if settings else set()
            scanned = enabled if chains is None else enabled & chains
            for chain in scanned:
                self.price_diagnostics.pop(chain, None)
            if not scanned:
                _LOGGER.info("Скан пропущено: немає увімкнених мереж")
                return scanned
            target_rows = await self._db.price_target_scan_rows() if values.get(PRICE_TARGETS_KEY) is True else ()
            targets = TargetScan(target_rows) if target_rows else None
            work = await self.catalog.runs.collection_work()
            active = await self._db.active_watch_products(work.scope)
            explicit = await self._db.manual_product_watches() if active else {}
            registry = self._discovery.policy
            interval = registry.resolve(NEED_MATCH_INTERVAL_DAYS.key, values, settings)["value"]
            observed = []
            stores = ()
            stores_scanned = 0
            failed = set()
            matching_failures = set()
            due = await self._matching.due_needs(scanned, interval, work)
            # Без обмежень шукаємо відповідник у кожній запланованій мережі,
            # навіть якщо первинне стеження належить іншій мережі.
            refresh = (scanned.copy() if active and not work.scope.restricted
                       else scanned & {chain for chain, *_ in active})
            refresh.update(chain for need in due for chain in need.chains)
            if refresh or active and not work.scope.empty:
                stores = []
                if refresh:
                    with work.requests():
                        stores = await self._discovery.selected_stores(refresh=True, chains=refresh)
                # Для збагачення також потрібні вже вибрані філії, яким не потрібен мережевий пошук.
                if not work.scope.empty and (remaining := scanned - refresh):
                    stores.extend(await self._discovery.selected_stores(chains=remaining))
                # Оновлення вибору магазину може заново зробити потребу доступною до підбору.
                if stores and (due := await self._matching.due_needs(scanned, interval, work)):
                    limits = {chain: registry.resolve(NEED_CANDIDATE_LIMIT.key, values, settings, chain)["value"]
                              for chain in scanned}
                    await self._matching.refresh_needs(stores, due, enabled=enabled, limits=limits, work=work,
                                                       matching_failures=matching_failures if targets is not None else None)
                    active = await self._db.active_watch_products(work.scope)
                products = defaultdict(list)
                for chain, key, ref, _ in active:
                    products[chain].append((key, ref))
                required = defaultdict(dict) if targets is not None else None
                if required is not None:
                    for chain, key, _, watch_ids in active:
                        required[chain][key] = watch_ids
                results = await asyncio.gather(*(
                    self._scan_store(store, products[store.chain], targets, required[store.chain] if required else None,
                                     work=work, explicit=explicit)
                    for store in stores if store.chain in products
                ), return_exceptions=True)
                stores_scanned = len(results)
                for result in results:
                    if isinstance(result, BaseException):
                        raise result
                    offers, failed_chain = result
                    observed.extend(offers)
                    if failed_chain is not None:
                        failed.add(failed_chain)
                if stores:
                    count = len(observed)
                    await self._matching.refresh(stores, observed, failed, work=work,
                                                 matching_failures=matching_failures if targets is not None else None)
                    active = await self._db.active_watch_products(work.scope)
                    if targets is not None and count < len(observed):
                        active_keys = {key: watch_ids for _, key, _, watch_ids in active}
                        for index in range(count, len(observed)):
                            offer, store = observed[index]
                            location = store.chain, store.store_id
                            if (offer.store_id == store.store_id and offer.chain == store.chain
                                    and (scope := targets.watches.get(location)) is not None
                                    and not scope.isdisjoint(active_keys.get(offer.product_key, ()))):
                                targets.public[location].setdefault(offer.product_key, (offer, offer.seen_at))
            elif targets is not None and not work.scope.empty:
                stores = await self._discovery.selected_stores(chains=scanned)
            now = self._clock.now()
            await self._discovery.prune()
            watches = {key: units for _, key, _, units in active}
            if watches and (unscanned := enabled - scanned):
                other_stores = await self._discovery.selected_stores(chains=unscanned)
                by_location = {(store.chain, store.store_id): store for store in other_stores}
                scopes = {store.chain: self._discovery.registry[store.chain].price_scope for store in other_stores}
                latest = await self._db.plan_offers(list(watches), other_stores, scopes)
                observed.extend((offer, by_location[chain, store_id]) for (chain, store_id, _), offer in latest.items())
            with work.requests():
                snapshots, best, best_habitual = (
                    await self._snapshots(observed, watches, scanned, settings, self._matching.discount_thresholds(values),
                                          registry.resolve(PROMOTION_EVIDENCE.key, values, settings)["value"], targets,
                                          work=work, explicit=explicit)
                    if observed else ([], {}, {})
                )
                target_results = ()
                if targets is not None:
                    refs = await self._db.price_target_matching(targets.definitions)
                    await targets.collect(stores, self._discovery, self._clock, refs)
                    target_results = await targets.results(
                        refs, stores, scanned, failed | matching_failures, self._clock.now())
            async with work.transaction():
                await self._db.finish_scan(now, snapshots, best, best_habitual, scanned=scanned, enabled=enabled,
                                           target_results=target_results)
        except StaleWork:
            _LOGGER.info("Збір перервано: змінено обсяг каталогу")
            return set()
        except DatabaseUnavailable:
            _LOGGER.warning("Скан перервано: PostgreSQL недоступний")
            return None
        if _LOGGER.isEnabledFor(logging.INFO):
            deals = sum(item["evaluation"]["verdict"] in ("good", "great") for item in snapshots)
            _LOGGER.info("Скан завершено за %.2f с: магазинів %d, товарів %d, вигідних пропозицій %d",
                         perf_counter() - started, stores_scanned, len(watches), deals)
        return scanned - failed if failed else scanned

    async def _snapshots(self, observed: list[tuple[Offer, Store]], watches: dict[str, dict[int, str | None]],
                         scanned: set[str], settings: dict,
                         thresholds: Mapping[str, int | float],
                         show_promotion_evidence: bool, targets: TargetScan | None = None, *, work: CollectionWork,
                         explicit: Mapping[str, set[int]],
                         ) -> tuple[list[dict], dict[int, dict], dict[int, dict]]:
        home = (settings["latitude"], settings["longitude"])
        candidates: dict[int, list[Offer]] = defaultdict(list)
        stores = {}
        needs = set()
        for offer, store in observed:
            if (units := watches.get(offer.product_key)) is None:
                continue
            manual = None
            if not work.scope.includes_native(offer.chain, offer.category):
                manual = explicit.get(offer.product_key)
                if manual is None:
                    continue
            for watch_id, unit in units.items():
                if manual is not None and watch_id not in manual:
                    continue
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
            return {**offer_payload(offer), "evaluation": evaluation_payload(evaluation, include_evidence=False),
                    "not_found_since": None}

        for watch_id, evaluated in (await self._confirm_deal_stock(
                candidates, stores, purchases, scanned, thresholds,
                show_promotion_evidence=show_promotion_evidence, targets=targets, work=work)).items():
            habit = Habit(bought.get(watch_id, ()), today) if watch_id in needs else None
            habitual = {offer.product_key for offer, _ in evaluated
                        if habit is not None and habit.matches(offer.title, offer.brand)}
            best = best_offer(evaluated)
            if best is not None:
                winners[watch_id] = winner(best)
                habitual_best = best_offer(item for item in evaluated if item[0].product_key in habitual)
                if habitual_best is not None and habitual_best != best:
                    habitual_winners[watch_id] = winner(habitual_best)
            refreshed = [item for item in evaluated if item[0].chain in scanned]
            fake = max((item for item in refreshed if item[1].verdict == "fake"),
                       key=lambda item: item[1].claimed_pct, default=None)
            selected = [fake] if fake else []
            deals = [item for item in refreshed if item[1].verdict in ("great", "good")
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
                                  purchases: dict[int, PurchaseStats],
                                  scanned: set[str],
                                  thresholds: Mapping[str, int | float], *,
                                  show_promotion_evidence: bool,
                                  targets: TargetScan | None = None,
                                  work: CollectionWork) -> dict[int, list[tuple[Offer, Evaluation]]]:
        evaluated = await self._matching.evaluate_groups(candidates, thresholds, purchases,
                                                        show_promotion_evidence=show_promotion_evidence)
        checked = set()

        async def check(store: Store, offers: list[Offer]) -> dict[str, Stock]:
            started = self._clock.now()
            provider = self._discovery.registry[store.chain].provider
            try:
                stocks = await provider.availability(store, offers)
            except ProviderError as exc:
                _LOGGER.warning("Перевірка наявності в мережі %s: помилка провайдера (%s)", store.chain, exc.kind)
                self._discovery.record_provider_result(store.chain, exc)
                if targets is not None:
                    targets.record_stock(store, offers, {}, started, provider)
                return {}
            stocks = {offer.product_key: stocks[offer.product_key] for offer in offers if offer.product_key in stocks}
            if targets is not None:
                targets.record_stock(store, offers, stocks, started, provider)
            async with work.transaction():
                await self._db.record_availability(store.store_id, {k: (s, None) for k, s in stocks.items()
                                                                    if s != "unknown"}, started)
            return stocks

        # Після вилучення відсутнього з порівняння інший товар може стати вигідним кандидатом.
        while True:
            pending: dict[tuple[str, str], list[Offer]] = defaultdict(list)
            for group in evaluated.values():
                for offer, evaluation in group:
                    key = offer.product_key
                    if (offer.chain in scanned and offer.stock == "unknown"
                            and evaluation.verdict in ("great", "good") and key not in checked):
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
            evaluated.update(await self._matching.evaluate_groups(changed, thresholds, purchases,
                                                                 show_promotion_evidence=show_promotion_evidence))

    async def _scan_store(self, store: Store, products: list[tuple[str, str]], targets: TargetScan | None = None,
                          target_watches: Mapping[str, Mapping[int, str | None]] | None = None,
                          *, work: CollectionWork, explicit: Mapping[str, set[int]],
                          ) -> tuple[list[tuple[Offer, Store]], str | None]:
        provider = self._discovery.registry[store.chain].provider
        location = store.chain, store.store_id
        required = targets.needed(location, target_watches) if targets is not None and target_watches else None
        facts = targets.public[location] if required else None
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
            manual = key in explicit
            requests = nullcontext if manual else work.requests
            transaction = nullcontext if manual else work.transaction
            offer = None
            failure = stop_provider
            if failure is None:
                try:
                    with requests():
                        offer = await provider.fetch_offer(store, ref)
                except ProviderError as exc:
                    failure = error = exc
                    if exc.kind not in warned:
                        _LOGGER.warning("Скан мережі %s: помилка провайдера (%s)", store.chain, exc.kind)
                        warned.add(exc.kind)
                    if exc.kind in ("blocked", "paused"):
                        stop_provider = exc
            in_scope = offer is None or work.scope.includes_native(offer.chain, offer.category)
            if not in_scope and not manual:
                answered = True
                continue
            if (in_scope and facts is not None and key in required and failure is None and
                    (offer is None or (offer.product_key == key and offer.store_id == store.store_id))):
                facts[key] = offer, self._clock.now()
            if budget is None and failure is not None:
                if stop_provider is not None:
                    break
                continue
            answered |= failure is None
            now = self._clock.now()
            from_mcp = False
            if budget is not None:
                product = catalog[key]
                if offer is None and not manual and not work.scope.includes_native(store.chain, product["category"]):
                    continue
                with requests(), http_attempt_budget(budget.charge):
                    result = await overlay_price(self._silpo_prices, store, key, offer, failure, now,
                                                 product_title=product["title"], product_url=product["url"])
                if result.personal is not None:
                    async with transaction():
                        await self._db.record_personal_offer(
                            store.chain, key, result.personal, now, silpo["connected_at"])
                offer, from_mcp = result.offer, result.from_mcp
                if from_mcp:
                    # MCP підтвердив той самий SKU, а категорію доводить збережена картка.
                    offer = replace(offer, category=product["category"])
                divergences += result.divergence
                used_fallback |= result.source == "mcp"
            if offer is not None:
                answered = True
                async with transaction():
                    observed_offer = await self._db.record_observation(offer, now, from_mcp=from_mcp)
                if from_mcp and abs(offer.price - observed_offer.price) > observed_offer.price / 100:
                    divergences += 1
                observed.append((observed_offer, store))
            elif failure is None:
                async with transaction():
                    await self._db.mark_not_found(key, store.store_id, now)
        if budget is not None:
            self.price_diagnostics[store.chain] = {
                "price_divergences": divergences, **({"source": "mcp"} if used_fallback else {}),
            }
        with work.requests():
            await self._discovery.report_scan(store, error, failed=not answered)
        _LOGGER.info("Скан мережі %s: товарів %d, пропозицій %d", store.chain, len(products), len(observed))
        return observed, store.chain if error is not None else None
