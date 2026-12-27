"""Лише локальні ціни, доступність і чинні оцінки знижок."""

import asyncio
import json
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from threading import Event
from urllib.parse import urlsplit

from aiohttp import web

from .clock import KYIV, Clock
from .db import Database
from .discovery import Discovery
from .geo import distance_km
from .needs import NeedQuery
from .normalize import gtin13
from .planning import PlanStore, pickup_rate
from .providers.base import Offer, Store
from .providers.eva import EvaProvider
from .recipe_calculator import _criteria, recipe_revision
from .recipe_costing import DishPortions, cents, costing_payload, shared_inputs
from .recipe_inputs import PRICE_AGE, RecipeCandidate, RecipeInputs, RecipeStoreInput
from .recipe_library import RecipeLibraryError
from .recipe_optimizer import optimize_recipes
from .recipe_pantry import RecipePantry
from .recipe_search import RecipeSearch, RecipeSearchDisabled
from .recipe_settings import RecipePolicies, RecipePolicy

_SECONDS = 2
_RESPONSE_BYTES = 16 * 1024
_EMPTY = "Збережіть рецепт у панелі «Ціновий радар», щоб отримати поради."
_NO_DEALS = "Серед збережених рецептів немає повністю оцінених страв із підтвердженою вигодою для покупки."
_NO_SEASONAL = "Немає страв із підтвердженим сезонним збігом серед вибраних покупок."
_UNFINISHED = "Локальний підбір не завершено. Найдешевшу страву не визначено."
_CHANGED = "Дані змінилися під час підбору. Спробуйте ще раз."
_DISABLED = "Рецепти вимкнено."
_DEAL_PRIORITY = {"good": 1, "great": 2, "fake": 3}

# Назва чи альтернатива не є ключем сезонної знахідки.
type ScopeSKU = tuple[str, str, str]  # product_key, price_scope, scope_id


@dataclass(frozen=True, slots=True)
class SeasonalSnapshot:
    """Опублікований публічний сезонний знімок, якщо є його виробник."""

    expires_at: datetime
    keys: frozenset[ScopeSKU]


@dataclass(frozen=True, slots=True)
class _Advice:
    id: str
    checkout: Fraction
    deal_groups: int
    payload: dict
    seasonal: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Ranked:
    rows: tuple[_Advice, ...] = ()
    expires_at: datetime | None = None
    reason: str | None = None
    seasonal: SeasonalSnapshot | None = None


def _scope(offer: Offer) -> ScopeSKU:
    return offer.product_key, offer.price_scope, offer.scope_id


def _deal_index(entries: list[dict], now: datetime) -> dict:
    result = {}
    for row in entries:
        offer, verdict = row["offer"], row["evaluation"]["verdict"]
        seen = datetime.fromisoformat(offer["seen_at"])
        until = seen + PRICE_AGE
        if end := offer.get("promotion_ends_at"):
            until = min(until, datetime.fromisoformat(end))
        if not seen <= now < until:
            continue
        scope = offer["price_scope"]
        key = ((offer["product_key"], scope, offer["store_id"] if scope == "store" else "*"),
               Decimal(str(offer["price"])))
        # Якщо різні стеження дали конфліктні вердикти, не видаємо сумнів за вигоду.
        previous = result.get(key)
        if verdict in _DEAL_PRIORITY and (previous is None or _DEAL_PRIORITY[verdict] > _DEAL_PRIORITY[previous[0]]):
            result[key] = verdict, until
    return result


def _solve(recipes: list[dict], servings: int, policy: RecipePolicy, pantry, criteria, stores: tuple[PlanStore, ...],
           candidates: dict[tuple[str, str, str], RecipeCandidate], watch: dict, deals: dict,
           seasonal: SeasonalSnapshot | None, pickup: dict, now: datetime, cancelled: Event) -> _Ranked:
    # Індекс потрібних відповідників перетинається з локальними знімками до калькуляції.
    queries = {query: NeedQuery(query) for r in recipes for i in r["ingredients"]
               if (query := i["correspondence"]["query"])}
    deal_keys = {key: (verdict, until) for key, candidate in candidates.items()
                 if (deal := deals.get((_scope(candidate.offer), candidate.offer.price))) is not None
                 for verdict, until in (deal,) if verdict in ("great", "good")}
    by_query = {}
    discounted = set()
    expires_at = now + PRICE_AGE
    for text, query in queries.items():
        roles = watch.get(query.normalized, {})
        gtin = gtin13(query.title) if query.title.isdecimal() else None
        rows = defaultdict(list)
        for key, candidate in candidates.items():
            if cancelled.is_set():
                return _Ranked(reason=_UNFINISHED)
            if (roles.get(key[2]) != "excluded" and
                    (candidate.offer.ean == gtin if gtin else query.matches_offer(candidate.offer))):
                rows[key[:2]].append(candidate)
                expires_at = min(expires_at, candidate.valid_until)
                if deal := deals.get((_scope(candidate.offer), candidate.offer.price)):
                    expires_at = min(expires_at, deal[1])
                    if key in deal_keys:
                        discounted.add(text)
        by_query[text] = tuple(RecipeStoreInput(text, store.store, "complete", frozenset(), tuple(found))
                               for store in stores if (found := rows.get((store.store.chain, store.store.store_id))))

    ranking = []
    for recipe in recipes:
        if cancelled.is_set():
            return _Ranked(reason=_UNFINISHED)
        needs = {i["correspondence"]["query"] for i in recipe["ingredients"]}
        if needs.isdisjoint(discounted):
            continue
        rows = tuple(row for query in sorted(needs - {None}) for row in by_query[query])
        portions = (DishPortions(recipe["id"], servings),)
        rates = defaultdict(list)
        for row in rows:
            location = row.store.chain, row.store.store_id
            for candidate in row.candidates:
                if terms := pickup.get((*location, candidate.offer.product_key)):
                    rates[location].append((terms.fee, terms.free_from))
        dish_stores = tuple(replace(store, fee=fee, free_from=free_from)
                            for store in stores
                            for fee, free_from in (pickup_rate(rates[store.store.chain, store.store.store_id]),))
        snapshot = RecipeInputs(now, rows, dish_stores, "complete", None, None, (), (), (), ())
        groups, _, priced_snapshot, inputs, _ = shared_inputs(
            (recipe,), portions, (), (), policy, pantry, snapshot, criteria.max_stores)
        result = optimize_recipes(
            *inputs, criterion=policy.criterion, pantry_enabled=policy.pantry_enabled,
            max_stores=criteria.max_stores, store_penalty_cents=cents(criteria.store_penalty_uah * 100),
            measure_overrides=policy.measure_overrides, produce_weight_overrides=policy.produce_weight_overrides,
            cancelled=cancelled.is_set,
        ).combined
        if result.selection is None:
            return _Ranked(reason=_UNFINISHED)
        if not result.selection.complete:
            continue
        names = {group.key: group.product for group in groups}
        explanations = []
        seasonal_hits = set()
        deal_groups = 0
        for group in result.selection.groups:
            verdicts = set()
            for purchase in group.purchases:
                candidate = candidates[purchase.key]
                if seasonal is not None and _scope(candidate.offer) in seasonal.keys:
                    seasonal_hits.add(names[group.key])
                if deal := deal_keys.get(purchase.key):
                    verdicts.add(deal[0])
            if verdicts:
                deal_groups += 1
                explanations.extend({"ingredient": names[group.key], "verdict": verdict}
                                    for verdict in sorted(verdicts))
        if not deal_groups:
            continue
        view = costing_payload(groups, portions, priced_snapshot, result, chain=None, round_packages=policy.round_packages)
        if not view["checkout_complete"] or not view["used_complete"]:
            continue
        checkout, used = view["checkout_cents"], view["used_cents"]
        ranking.append(_Advice(recipe["id"], Fraction(checkout, servings), deal_groups, {
            "title": recipe["title"], "servings": servings, "checkout_uah": checkout / 100, "used_uah": used / 100,
            "checkout_per_serving_uah": cents(Fraction(checkout, servings)) / 100,
            "used_per_serving_uah": cents(Fraction(used, servings)) / 100,
            "stores": [{"chain": store["chain"], "name": store["name"]} for store in view["stores"]],
            "deals": explanations, "source": {"name": recipe["site_name"], "url": recipe["source_url"]},
        }, tuple(sorted(seasonal_hits))))
    ranking.sort(key=lambda row: (row.checkout, -row.deal_groups, row.id))
    if not ranking:
        return _Ranked(reason=_NO_DEALS, seasonal=seasonal)
    return _Ranked(tuple(ranking), expires_at, seasonal=seasonal)


class RecipeSuggestions:
    def __init__(self, database: Database, discovery: Discovery, clock: Clock, search: RecipeSearch,
                 policies: RecipePolicies, *, seasonal: Callable[[], SeasonalSnapshot | None] | None = None):
        self._db, self._discovery, self._clock, self._search, self._policies = database, discovery, clock, search, policies
        self._pantry = RecipePantry(database)
        self._seasonal = seasonal
        self._slot = asyncio.Lock()
        self._cache = None

    def _public_seasonal(self, now: datetime) -> SeasonalSnapshot | None:
        result = self._seasonal() if self._seasonal is not None else None
        return result if result is not None and now < result.expires_at else None

    async def _collect(self, servings: int, policy: RecipePolicy, generation: int) -> _Ranked:
        async with self._slot:
            return await self._read(servings, policy, generation)

    async def _watch_deals(self) -> list[dict]:
        async with self._db.acquire() as connection:
            return await self._db.deal_entries(connection, self._clock.now())

    async def _read(self, servings: int, policy: RecipePolicy, generation: int) -> _Ranked:
        now = self._clock.now()
        earliest = now - PRICE_AGE
        library = self._search.library
        ids = tuple(row["id"] for row in await library.list())
        if not ids:
            return _Ranked(reason=_EMPTY)
        try:
            recipes = await library.get_many(ids)
        except RecipeLibraryError as error:
            if error.status == 404:
                return _Ranked(reason=_CHANGED)
            raise
        settings, values = await self._db.settings_state()
        criteria, chains = _criteria({}, self._discovery, settings, values["values"], policy)
        if not settings or not chains:
            return _Ranked(reason=_NO_DEALS)
        distances = {}
        for store in await self._db.selected_stores(chains):
            distance = distance_km((settings["latitude"], settings["longitude"]), (store.lat, store.lon))
            if criteria.max_distance_km is None or distance <= criteria.max_distance_km:
                distances[store] = distance
        locations = tuple(distances)
        keys = await self._db.recipe_offer_keys(locations, earliest)
        queries = tuple({NeedQuery(i["correspondence"]["query"]).normalized for row in recipes
                         for i in row["ingredients"] if i["correspondence"]["query"]})
        revision = await self._db.recipe_input_revision(keys, chains, queries)
        entries = await self._watch_deals()
        deals = _deal_index(entries, now)
        if not any(verdict in ("great", "good") for verdict, _ in deals.values()):
            return _Ranked(reason=_NO_DEALS)
        pantry = await self._pantry.snapshot() if policy.pantry_enabled else None
        seasonal = self._public_seasonal(now)
        registry = self._discovery.registry
        offers = await self._db.plan_offers(keys, locations, {chain: registry[chain].price_scope for chain in chains})
        watches = await self._db.recipe_watch_products(queries)
        personal = await self._db.personal_offers(keys, for_recipe=True)
        candidates = {}
        stores = []
        pickup = {}
        tomorrow = datetime.combine(now.astimezone(KYIV).date() + timedelta(days=1), time.min, KYIV)
        for store in locations:
            site = ""
            provider = registry[store.chain].provider
            for key, offer in offers.items():
                if key[:2] != (store.chain, store.store_id):
                    continue
                options = personal.for_offer(offer.product_key, offer.store_id, offer.seen_at, offer.card_price)
                candidate = RecipeCandidate.from_offer(replace(offer, personal=options), now)
                if not candidate.purchasable or offer.seen_at > now:
                    continue
                if isinstance(provider, EvaProvider):
                    term = provider.cached_pickup_terms(store, offer.product_id)
                    if term is None:
                        continue
                    pickup[key] = term
                    candidate = replace(candidate, valid_until=min(candidate.valid_until, tomorrow))
                candidates[key] = candidate
                if not site:
                    url = urlsplit(offer.url)
                    site = f"{url.scheme}://{url.netloc}"
            if site:
                stores.append(PlanStore(store, distances[store], site))

        library_revision = recipe_revision(recipes)
        pantry_revision = pantry.revision if pantry is not None else None
        stamp = (generation, servings, library_revision, tuple(distances.items()), criteria, revision, pantry_revision,
                 deals, pickup, seasonal, tuple((key, row.price, row.valid_until) for key, row in candidates.items()))
        cache = self._cache
        if cache is not None and cache[0] is policy and cache[1] == stamp and now < cache[2].expires_at:
            ranked = cache[2]
        else:
            cancelled = Event()
            try:
                ranked = await asyncio.to_thread(_solve, recipes, servings, policy, pantry.entries if pantry else (),
                                                 criteria, tuple(stores), candidates, watches, deals, seasonal, pickup, now,
                                                 cancelled)
            finally:
                cancelled.set()
        if not ranked.rows:
            return ranked
        if (revision != await self._db.recipe_input_revision(keys, chains, queries)
                or keys != await self._db.recipe_offer_keys(locations, earliest)
                or entries != await self._watch_deals()
                or (settings, values) != await self._db.settings_state()
                or (pantry_revision is not None and pantry_revision != await self._pantry.revision())
                or ids != tuple(row["id"] for row in await library.list())):
            return _Ranked(reason=_CHANGED)
        try:
            if library_revision != recipe_revision(await library.get_many(ids)):
                return _Ranked(reason=_CHANGED)
        except RecipeLibraryError as error:
            if error.status == 404:
                return _Ranked(reason=_CHANGED)
            raise
        self._cache = policy, stamp, ranked
        return ranked

    async def _rank(self, servings: int, policy: RecipePolicy, generation: int) -> _Ranked:
        work = asyncio.create_task(self._search.while_enabled(lambda: self._collect(servings, policy, generation), generation))
        timeout = asyncio.create_task(self._clock.sleep(_SECONDS))
        try:
            async with asyncio.timeout(_SECONDS):
                done, _ = await asyncio.wait((work, timeout), return_when=asyncio.FIRST_COMPLETED)
                if timeout not in done:
                    return work.result()
        except TimeoutError:
            pass
        finally:
            for task in (work, timeout):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, timeout, return_exceptions=True)
        return _Ranked(reason=_UNFINISHED)

    async def get(self, request: web.Request, *, panel: bool = False) -> web.Response:
        args = request.query
        permitted = {"servings", "limit", "seasonal"} if panel else {"servings", "limit", "summary"}
        if (args.keys() - permitted or len(args) != len(set(args))
                or any(key in args and args[key] != "true" for key in ("summary", "seasonal"))
                or ("summary" in args and len(args) != 1)):
            return web.json_response({"message": "Некоректні параметри порад."}, status=400)
        policy = self._policies.current
        values = []
        for key, maximum, default in (("servings", 24, policy.servings), ("limit", 10, policy.suggestion_count)):
            raw = args.get(key)
            if raw is not None and not (1 <= len(raw) <= 2 and raw.isascii() and raw.isdecimal()
                                        and not raw.startswith("0") and 1 <= int(raw) <= maximum):
                return web.json_response({"message": "Некоректні порції або кількість порад."}, status=400)
            values.append(int(raw) if raw is not None else default)
        servings, limit = values
        summary = "summary" in args
        headers = {"Cache-Control": "no-store"}
        try:
            generation = self._search.require_enabled()
            ranked = await self._rank(servings, policy, generation)
            self._search.require_enabled(generation)
        except RecipeSearchDisabled:
            if summary:
                return web.json_response({"minimum_uah": None, "expires_at": None}, headers=headers)
            return web.json_response({"message": _DISABLED}, status=403, headers=headers)
        now = self._clock.now()
        if self._policies.current is not policy or (ranked.expires_at is not None and now >= ranked.expires_at):
            ranked = _Ranked(reason=_CHANGED)
        expiry = ranked.expires_at.isoformat() if ranked.expires_at is not None else None
        if summary:
            return web.json_response({"minimum_uah": ranked.rows[0].payload["checkout_per_serving_uah"] if ranked.rows else None,
                                      "expires_at": expiry}, headers=headers)
        seasonal_snapshot = self._public_seasonal(now) if panel and ranked.seasonal is not None else None
        seasonal = seasonal_snapshot is not None and seasonal_snapshot == ranked.seasonal
        filtered = seasonal and "seasonal" in args
        rows = tuple(row for row in ranked.rows if row.seasonal) if filtered else ranked.rows
        take = min(limit, policy.suggestion_count)
        payload = {"suggestions": [], "reason": ranked.reason if rows or not filtered else _NO_SEASONAL,
                   "truncated": len(rows) > take}
        if panel:
            panel_expiry = ranked.expires_at
            if seasonal and seasonal_snapshot is not None:
                panel_expiry = min(panel_expiry, seasonal_snapshot.expires_at) if panel_expiry else seasonal_snapshot.expires_at
            payload.update(badges=[row.id for row in ranked.rows],
                           valid_for_seconds=(panel_expiry - now).total_seconds() if panel_expiry else None,
                           seasonal_available=seasonal)
        suggestions = payload["suggestions"]
        for row in rows[:take]:
            suggestions.append({**row.payload, "seasonal": row.seasonal} if panel and seasonal else row.payload)
            if not panel and len(_json(payload).encode("utf-8")) > _RESPONSE_BYTES:
                suggestions.pop()
                payload["truncated"] = True
                if not suggestions:
                    payload["reason"] = "Порада не вміщується в межу відповіді. Відкрийте панель рецептів."
                break
        return web.json_response(payload, headers=headers, dumps=_json)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)
