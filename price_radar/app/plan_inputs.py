"""Збір цін, залишків і умов видачі перед чистим розрахунком плану."""

import asyncio
from collections import defaultdict
from collections.abc import Collection, Coroutine
from dataclasses import dataclass, field, replace
from datetime import datetime
from itertools import chain
from urllib.parse import urlsplit

from .analysis import Evaluation
from .clock import Clock
from .db import Database
from .discovery import Discovery
from .geo import distance_km
from .matching import SEARCH_LIMIT, Matching
from .needs import NeedQuery
from .normalize import gtin13
from .planning import PlanCandidate, PlanCriteria, PlanInputs, PlanItem, PlanPosition, PlanStore, pickup_rate
from .providers.atb import AtbProvider
from .providers.avrora import AvroraProvider
from .providers.base import Offer, Provider, ProviderError, Store
from .providers.eva import EvaProvider, PickupTerms
from .recipe_inputs import CollectionStatus, InputReason, RecipeCandidate, RecipeInputs, RecipeNeed, RecipeStoreInput
from .recipe_inputs import PRICE_AGE as _PRICE_AGE, public_price_until

_PROVIDER_FAILURES = (ProviderError, TimeoutError)


@dataclass(slots=True)
class _Shop:
    store: Store
    distance_km: float
    offers: dict[str, Offer] = field(default_factory=dict)
    searches: dict[str, dict[str, Offer]] = field(default_factory=dict)
    terms: dict[str, PickupTerms | None] = field(default_factory=dict)

    def pickup_known(self, offer: Offer) -> bool:
        return self.store.chain != "eva" or self.terms.get(offer.product_key) is not None

    def plan_store(self) -> PlanStore | None:
        offers = (offer for offer in chain(self.offers.values(), chain.from_iterable(
            found.values() for found in self.searches.values()
        )) if self.pickup_known(offer))
        first = next(offers, None)
        if first is None:
            return None
        url = urlsplit(first.url)
        site = f"{url.scheme}://{url.netloc}"
        if self.store.chain != "eva":
            return PlanStore(self.store, self.distance_km, site)

        # Для одного тарифу магазину не занижуємо плату, якщо товари мають різні умови.
        terms = ((term.fee, term.free_from) for offer in chain((first,), offers) if offer.stock != "out_of_stock"
                 and (term := self.terms[offer.product_key]) is not None)
        fee, free_from = pickup_rate(terms)
        return PlanStore(self.store, self.distance_km, site, fee, free_from) if fee else PlanStore(
            self.store, self.distance_km, site)


async def _confirm_stock(provider: Provider, store: Store, offer: Offer) -> Offer:
    if offer.stock == "unknown":
        try:
            stock = (await provider.availability(store, [offer])).get(offer.product_key)
        except _PROVIDER_FAILURES:
            return offer
        if stock is not None and stock != "unknown":
            return replace(offer, stock=stock)
    return offer


async def _pickup(provider: Provider, shop: _Shop, offer: Offer) -> None:
    if isinstance(provider, EvaProvider) and offer.stock != "out_of_stock" and offer.product_key not in shop.terms:
        try:
            shop.terms[offer.product_key] = await provider.pickup_terms(shop.store, offer.product_id)
        except _PROVIDER_FAILURES:
            shop.terms[offer.product_key] = None


async def _search(provider: Provider, store: Store, need: NeedQuery, found: dict[str, Offer]) -> bool:
    if need.title.isdecimal():
        ean = gtin13(need.title)
        if ean is None:
            return True
        offers = await provider.search(store, ean, SEARCH_LIMIT)
        for offer in offers:
            if offer.ean is None and store.chain == "silpo":
                try:
                    detail = await provider.fetch_offer(store, offer.product_id)
                except _PROVIDER_FAILURES:
                    continue
                if detail is None:
                    continue
                offer = detail
            if offer.ean == ean:
                found.setdefault(offer.product_key, offer)
        return len(offers) < SEARCH_LIMIT
    offers = await provider.search(store, need.search_query, SEARCH_LIMIT)
    for offer in offers:
        if need.matches_offer(offer):
            found.setdefault(offer.product_key, offer)
    return len(offers) < SEARCH_LIMIT


async def _refresh_prices(shop: _Shop, provider: Provider, keys: dict[str, None], started: datetime,
                          changed: asyncio.Event) -> None:
    for key in keys:
        offer = shop.offers.get(key)
        if offer is None or started - offer.seen_at > _PRICE_AGE:
            if offer is not None:
                # Умови видачі потрібні також для кешованої ціни, якщо запит нової не встигне.
                await _pickup(provider, shop, offer)
            try:
                offer = await provider.fetch_offer(shop.store, key.partition(":")[2])
                if offer is not None and offer.product_key != key:
                    raise ProviderError("format_changed")
            except _PROVIDER_FAILURES:
                offer = shop.offers.get(key)
            if offer is None:
                if shop.offers.pop(key, None) is not None:
                    changed.set()
                continue
            shop.offers[key] = offer
            changed.set()
        offer = await _confirm_stock(provider, shop.store, offer)
        shop.offers[key] = offer
        await _pickup(provider, shop, offer)
        changed.set()


async def _search_shop(shop: _Shop, provider: Provider, searches: dict[str, NeedQuery]) -> None:
    for query, need in searches.items():
        found: dict[str, Offer] = {}
        shop.searches[query] = found
        try:
            await _search(provider, shop.store, need, found)
        except _PROVIDER_FAILURES:
            continue
        for key, offer in found.items():
            found[key] = offer = await _confirm_stock(provider, shop.store, offer)
            await _pickup(provider, shop, offer)


def _known_offers(shops: list[_Shop]) -> dict[str, list[Offer]]:
    offers = defaultdict(list)
    for shop in shops:
        for key, offer in shop.offers.items():
            if shop.pickup_known(offer):
                offers[key].append(offer)
    return offers


async def _within_budget(collect: Coroutine, clock: Clock, budget: float) -> bool:
    deadline = asyncio.create_task(clock.sleep(budget))
    work = asyncio.create_task(collect)
    try:
        done, _ = await asyncio.wait((deadline, work), return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            work.result()
            return True
        deadline.result()
        return False
    finally:
        for task in (deadline, work):
            if not task.done():
                task.cancel()
        await asyncio.gather(deadline, work, return_exceptions=True)


@dataclass(slots=True)
class _RecipeRow:
    need: RecipeNeed
    query: NeedQuery
    shop: _Shop
    known: tuple[str, ...]
    excluded: frozenset[str]
    offers: dict[str, Offer] = field(default_factory=dict)
    status: CollectionStatus = "incomplete"
    stock_until: dict[str, datetime] = field(default_factory=dict)

    def accepts(self, offer: Offer) -> bool:
        if self.need.fixed_store is not None:
            return offer.product_key in self.known
        ean = gtin13(self.query.title) if self.query.title.isdecimal() else None
        return (offer.product_key not in self.excluded
                and (offer.ean == ean if ean else self.query.matches_offer(offer)))


async def _recipe_shop(shop: _Shop, rows: list[_RecipeRow], provider: Provider, clock: Clock) -> None:
    checked: dict[str, tuple[Offer | None, bool, datetime | None]] = {}
    cached_availability = isinstance(provider, (AtbProvider, AvroraProvider))
    searched: dict[str, tuple[dict[str, Offer], CollectionStatus]] = {}
    fixed_keys = set()
    for row in rows:
        status: CollectionStatus = "complete"
        if row.need.fixed_store is not None:
            fixed_keys.update(row.known)
        else:
            if row.query.normalized not in searched:
                found: dict[str, Offer] = {}
                try:
                    complete = await _search(provider, shop.store, row.query, found)
                except _PROVIDER_FAILURES:
                    status = "error"
                else:
                    status = "complete" if complete else "incomplete"
                searched[row.query.normalized] = found, status
            found, status = searched[row.query.normalized]
            for offer in found.values():
                if row.accepts(offer):
                    row.offers[offer.product_key] = offer
        for key in dict.fromkeys(chain(row.offers, row.known)):
            if key in checked and (offer := row.offers.get(key)) is not None:
                previous, _, _ = checked[key]
                if previous is None or (offer.stock != previous.stock and previous.stock == "unknown"):
                    checked.pop(key)
            if key not in checked:
                offer = row.offers.get(key)
                failed = False
                until = None
                if offer is None or clock.now() >= public_price_until(offer):
                    try:
                        live = await provider.fetch_offer(shop.store, key.partition(":")[2])
                        if live is not None and live.product_key != key:
                            raise ProviderError("format_changed")
                    except _PROVIDER_FAILURES:
                        failed = True
                    else:
                        if live is not None:
                            offer = live
                if offer is not None and clock.now() < public_price_until(offer):
                    if offer.stock == "unknown" or cached_availability:
                        try:
                            stock = (await provider.availability(shop.store, [offer])).get(key, "unknown")
                        except _PROVIDER_FAILURES:
                            failed = True
                            stock = "unknown"
                        offer = replace(offer, stock=stock, stock_qty=offer.stock_qty if stock == offer.stock else None)
                        if stock != "unknown" and cached_availability:
                            until = provider.availability_until(shop.store, offer.product_id)
                    if offer.stock in ("in_stock", "running_out"):
                        await _pickup(provider, shop, offer)
                        failed = failed or not shop.pickup_known(offer)
                checked[key] = offer, failed, until
            offer, failed, until = checked[key]
            if offer is not None and row.accepts(offer):
                row.offers[key] = offer
                if until is not None:
                    row.stock_until[key] = until
            else:
                row.offers.pop(key, None)
            if failed:
                status = "error"
        row.status = status
    # Точний SKU іноді відсутній у видачі пошуку, але є чинним відповідником потреби.
    for row in rows:
        if row.need.fixed_store is not None:
            continue
        for key in fixed_keys:
            offer, _, until = checked[key]
            if offer is not None and row.accepts(offer):
                row.offers[key] = offer
                if until is not None:
                    row.stock_until[key] = until


async def _prepare_recipe_inputs(
    needs: tuple[RecipeNeed, ...], criteria: PlanCriteria, *, database: Database, discovery: Discovery,
    clock: Clock, budget: float, selected_chains: Collection[str] | None, revision: object,
) -> RecipeInputs:
    queries = tuple(NeedQuery(need.query) for need in needs)
    normalized = tuple(dict.fromkeys(query.normalized for need, query in zip(needs, queries, strict=True)
                                    if need.fixed_store is None))
    by_shop: list[tuple[_Shop, list[_RecipeRow]]] = []
    known_keys: tuple[str, ...] = ()
    chains: tuple[str, ...] = ()
    initial_context: tuple[str, ...] = ()
    initial_offers: tuple[str, ...] = ()

    async def collect() -> None:
        nonlocal chains, known_keys, initial_context, initial_offers
        allowed = set(criteria.chains or discovery.registry)
        if selected_chains is not None:
            allowed.intersection_update(selected_chains)
        chains = tuple(sorted(allowed))
        initial_context = await database.recipe_input_revision((), chains, normalized)
        if not allowed or not needs:
            return
        settings = await database.discovery_settings()
        if not settings:
            return
        home = settings["latitude"], settings["longitude"]
        stores = []
        for store in await discovery.selected_stores(chains=allowed):
            distance = distance_km(home, (store.lat, store.lon))
            if criteria.max_distance_km is None or distance <= criteria.max_distance_km:
                stores.append(store)
                by_shop.append((_Shop(store, distance), []))
        if not stores:
            return
        scopes = {store.chain: discovery.registry[store.chain].price_scope for store in stores}
        watch = await database.recipe_watch_products(normalized)
        known = set()
        for need, query in zip(needs, queries, strict=True):
            if need.fixed_store is not None:
                for shop, rows in by_shop:
                    if need.fixed_store == (shop.store.chain, shop.store.store_id):
                        known.update(need.known_keys)
                        rows.append(_RecipeRow(need, query, shop, need.known_keys, frozenset()))
                continue
            roles = watch.get(query.normalized, {})
            excluded = need.excluded.union(key for key, role in roles.items() if role == "excluded")
            keys = tuple(dict.fromkeys(chain(need.known_keys, roles)))
            for shop, rows in by_shop:
                wanted = tuple(key for key in keys if key not in excluded and key.partition(":")[0] == shop.store.chain)
                known.update(wanted)
                rows.append(_RecipeRow(need, query, shop, wanted, excluded))
        known_keys = tuple(known)
        initial_offers = await database.recipe_input_revision(known_keys, chains, normalized) if known_keys else initial_context
        cached = await database.plan_offers(known_keys, stores, scopes)
        async with asyncio.TaskGroup() as group:
            for shop, rows in by_shop:
                store = shop.store
                for row in rows:
                    for key in row.known:
                        if (offer := cached.get((store.chain, store.store_id, key))) is not None and row.accepts(offer):
                            row.offers[key] = offer
                group.create_task(_recipe_shop(shop, rows, discovery.registry[store.chain].provider, clock))

    finished = await _within_budget(collect(), clock, budget)
    candidates = {key for _, rows in by_shop for row in rows for key in row.offers}
    keys = tuple(candidates.union(known_keys))
    observed_revision = await database.recipe_input_revision(keys, chains, normalized) if by_shop else initial_context
    personal = await database.personal_offers(candidates, for_recipe=True)
    coherent = (initial_context == await database.recipe_input_revision((), chains, normalized)
                and (not by_shop or observed_revision == await database.recipe_input_revision(keys, chains, normalized))
                and (not known_keys or initial_offers == await database.recipe_input_revision(known_keys, chains, normalized)))
    now = clock.now()
    rows = []
    stores = []
    expires = []
    for shop, shop_rows in by_shop:
        for row in shop_rows:
            candidates = []
            reasons: set[InputReason] = set()
            for offer in row.offers.values():
                until = row.stock_until.get(offer.product_key)
                if until is not None and now >= until:
                    offer = replace(offer, stock="unknown", stock_qty=None)
                options = personal.for_offer(offer.product_key, offer.store_id, offer.seen_at, offer.card_price)
                candidate = RecipeCandidate.from_offer(replace(offer, personal=options), now)
                candidate = replace(candidate, valid_until=min(candidate.valid_until, until)
                                    if until is not None and now < until else candidate.valid_until,
                                    pickup_known=shop.pickup_known(offer))
                candidates.append(candidate)
                if candidate.price is not None:
                    expires.append(candidate.valid_until)
                elif now >= candidate.valid_until:
                    reasons.add("stale")
                else:
                    reasons.add("no_price")
                if offer.stock == "unknown":
                    reasons.add("unknown_stock")
                elif offer.stock == "out_of_stock" or offer.stock_qty == 0:
                    reasons.add("no_product")
                if offer.stock in ("in_stock", "running_out") and not candidate.pickup_known:
                    reasons.add("pickup_unknown")
                if candidate.purchasable:
                    shop.offers[offer.product_key] = offer
            if row.status == "complete":
                if any(key not in row.offers for key in row.known):
                    reasons.add("no_price")
                elif not candidates:
                    reasons.add("no_product")
            rows.append(RecipeStoreInput(row.need.key, row.shop.store, row.status, frozenset(reasons), tuple(candidates)))
        if (store := shop.plan_store()) is not None:
            stores.append(store)
    status = ("incomplete" if not finished or not coherent or any(row.status == "incomplete" for row in rows)
              else "error" if any(row.status == "error" for row in rows) else "complete")
    return RecipeInputs(now, tuple(rows), tuple(stores), status, min(expires, default=None),
                        revision, observed_revision, keys, chains, normalized, coherent)


async def prepare_plan_inputs(
    items: tuple[PlanItem, ...], criteria: PlanCriteria, *, database: Database,
    discovery: Discovery, matching: Matching, clock: Clock, budget: float = 20,
    recipes: tuple[RecipeNeed, ...] | None = None, recipe_chains: Collection[str] | None = None,
    recipe_revision: object = None, state: tuple[dict, dict] | None = None,
) -> PlanInputs | RecipeInputs:
    if recipes is not None:
        return await _prepare_recipe_inputs(recipes, criteria, database=database, discovery=discovery, clock=clock,
                                            budget=budget, selected_chains=recipe_chains, revision=recipe_revision)
    started = clock.now()
    if not items:
        return PlanInputs(started, (), ())
    settings, policy = await database.settings_state() if state is None else state
    thresholds = matching.discount_thresholds(policy["values"])
    shops: list[_Shop] = []
    tracked: dict[int, tuple[str, ...]] = {}
    evaluated: dict[int, dict[tuple[str, str], tuple[Offer, Evaluation]]] = {}

    async def evaluate(groups: dict[int, list[Offer]]) -> None:
        if groups:
            for index, group in (await matching.evaluate_groups(groups, thresholds)).items():
                evaluated[index] = {(offer.store_id, offer.product_key): (offer, result) for offer, result in group}

    def tracked_groups() -> dict[int, list[Offer]]:
        offers = _known_offers(shops)
        return {index: [offer for key in keys for offer in offers.get(key, ())] for index, keys in tracked.items()}

    async def collect() -> None:
        if not settings:
            return
        chains = [chain for chain in settings["chains"] or discovery.registry
                  if not criteria.chains or chain in criteria.chains]
        home = settings["latitude"], settings["longitude"]
        for store in await database.selected_stores(chains):
            distance = distance_km(home, (store.lat, store.lon))
            if criteria.max_distance_km is None or distance <= criteria.max_distance_km:
                shops.append(_Shop(store, distance))

        watches = await database.plan_watch_keys(tuple(needs), tuple(keys))
        requested = defaultdict(dict)
        searches = {}
        for index, (kind, value) in enumerate(selectors):
            selector = kind, value
            if selector in watches:
                tracked[index] = watches[selector]
                product_keys = tracked[index]
            elif kind == "query":
                searches[value] = needs[value]
                continue
            else:
                product_keys = (value,)
            for key in product_keys:
                requested[key.partition(":")[0]][key] = None
        stores = [shop.store for shop in shops]
        scopes = {store.chain: discovery.registry[store.chain].price_scope for store in stores}
        wanted = tuple(key for chain in scopes for key in requested[chain])
        if wanted:
            cached = await database.plan_offers(wanted, stores, scopes)
            for shop in shops:
                chain, store_id = shop.store.chain, shop.store.store_id
                for key in requested[chain]:
                    if (offer := cached.get((chain, store_id, key))) is not None:
                        shop.offers[key] = offer

        changed = asyncio.Event()
        changed.set()
        refreshed = False

        async def refresh_one(shop: _Shop, shop_keys: dict[str, None]) -> None:
            provider = discovery.registry[shop.store.chain].provider
            if shop_keys:
                await _refresh_prices(shop, provider, shop_keys, started, changed)
            await _search_shop(shop, provider, searches)

        async def refresh() -> None:
            nonlocal refreshed
            async with asyncio.TaskGroup() as group:
                for shop in shops:
                    shop_keys = requested[shop.store.chain]
                    if shop_keys or searches:
                        group.create_task(refresh_one(shop, shop_keys))
            refreshed = True
            changed.set()

        async def evaluate_available() -> None:
            if not tracked:
                return
            previous = {}
            # Не чекаємо повільної мережі, щоб оцінити вже доступні пропозиції.
            while True:
                await changed.wait()
                changed.clear()
                groups = tracked_groups()
                await evaluate({index: offers for index, offers in groups.items()
                                if offers and offers != previous.get(index)})
                previous = groups
                if refreshed and not changed.is_set():
                    return

        work = (asyncio.create_task(evaluate_available()), asyncio.create_task(refresh()))
        try:
            await asyncio.gather(*work)
        finally:
            for task in work:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*work, return_exceptions=True)

    needs: dict[str, NeedQuery] = {}
    keys: dict[str, None] = {}
    selectors: list[tuple[str, str]] = []
    for item in items:
        if item.product_key is not None:
            keys[item.product_key] = None
            selectors.append(("product_key", item.product_key))
        else:
            need = NeedQuery(item.query or "")
            needs.setdefault(need.normalized, need)
            selectors.append(("query", need.normalized))

    await _within_budget(collect(), clock, budget)

    offers_by_key = _known_offers(shops)
    keys = set(offers_by_key)
    keys.update(key for shop in shops for found in shop.searches.values() for key in found)
    personal = await database.personal_offers(keys)
    positions = []
    for index, (item, (kind, value)) in enumerate(zip(items, selectors, strict=True)):
        is_tracked = index in tracked
        if is_tracked or kind == "product_key":
            offers = (offer for key in tracked.get(index, (value,)) for offer in offers_by_key.get(key, ()))
        else:
            offers = (offer for shop in shops for offer in shop.searches.get(value, {}).values()
                      if shop.pickup_known(offer))
        candidates = []
        for offer in offers:
            previous = evaluated.get(index, {}).get((offer.store_id, offer.product_key))
            result = previous[1] if previous is not None and previous[0] == offer else None
            if rows := personal.for_offer(offer.product_key, offer.store_id, offer.seen_at, offer.card_price):
                offer = replace(offer, personal=rows)
            candidates.append(PlanCandidate(offer, result.verdict, result.ref_price) if result else PlanCandidate(offer))
        positions.append(PlanPosition(item, tuple(candidates), is_tracked))
    return PlanInputs(clock.now(), tuple(positions), tuple(store for shop in shops if (store := shop.plan_store()) is not None))
