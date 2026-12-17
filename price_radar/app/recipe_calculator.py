"""Один збір для мереж і поєднання; версії для перерахунку та явних дій."""

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from itertools import chain as flat_chain
from threading import Event
from uuid import UUID, uuid4

from .clock import KYIV, Clock
from .db import Database
from .discovery import Discovery
from .fixed_basket_servings import fixed_basket_servings
from .local_cart import CartNeed
from .matching import Matching
from .plan_inputs import prepare_plan_inputs
from .planning import PlanCriteria
from .recipe_costing import BasketNeed, DishPortions, cents, costing_payload, shared_inputs
from .recipe_inputs import RecipeInputs, RecipeNeed
from .recipe_library import RecipeLibraryError
from .recipe_optimizer import RecipeBudget, RecipeComparisons, RecipeSelection, optimize_recipes
from .recipe_pantry import RecipePantry
from .recipe_search import RecipeSearch
from .recipe_settings import RecipePolicies, RecipePolicy

_LIMIT = 16
_CAN_CONFIRM = {"shortage", "no_product", "unknown_home_cost"}


def _invalid() -> RecipeLibraryError:
    return RecipeLibraryError(400, "Некоректні дані калькуляції")


def _expired() -> RecipeLibraryError:
    return RecipeLibraryError(409, "Дані калькуляції змінилися. Перевірте ціни й підтвердьте новий результат.")


def _id(value: object) -> str:
    if not isinstance(value, str) or len(value) != 36:
        raise _invalid()
    try:
        return str(UUID(value))
    except ValueError:
        raise _invalid() from None


def _servings(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 24:
        raise _invalid()
    return value


def _ids(value: object) -> frozenset[str]:
    if not isinstance(value, list) or len(value) > 100:
        raise _invalid()
    return frozenset(map(_id, value))


def _decimal(value: object) -> Decimal:
    if type(value) not in (int, float, Decimal):
        raise _invalid()
    number = Decimal(str(value))
    if not number.is_finite() or not 0 <= number <= 1_000_000_000:
        raise _invalid()
    return number


def _parse(payload: dict, policy: RecipePolicy) -> tuple[tuple[DishPortions, ...], bool, str | None]:
    if payload.keys() - {"recipes", "include_cart", "criteria", "version"}:
        raise _invalid()
    rows, include_cart = payload.get("recipes", []), payload.get("include_cart", False)
    if not isinstance(rows, list) or type(include_cart) is not bool or not (rows or include_cart) or len(rows) > 16:
        raise _invalid()
    portions = []
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"id", "servings", "base_servings", "have", "need"}:
            raise _invalid()
        have, need = _ids(row.get("have", [])), _ids(row.get("need", []))
        if have & need:
            raise _invalid()
        portions.append(DishPortions(_id(row.get("id")), _servings(row.get("servings", policy.servings)),
                                    _servings(row["base_servings"]) if "base_servings" in row else None, have, need))
    if len({p.id for p in portions}) != len(portions):
        raise _invalid()
    return tuple(portions), include_cart, _id(payload["version"]) if "version" in payload else None


def _criteria(raw: object, discovery: Discovery, settings: dict, values: dict,
              policy: RecipePolicy) -> tuple[PlanCriteria, tuple[str, ...]]:
    if not isinstance(raw, dict) or raw.keys() - {"max_stores", "max_distance_km", "store_penalty_uah", "chains"}:
        raise _invalid()
    defaults = {key: raw[key] if key in raw else discovery.policy.resolve(f"plan_{key}", values, settings)["value"]
                for key in ("max_stores", "max_distance_km", "store_penalty_uah")}
    count, distance, penalty = (defaults[key] for key in ("max_stores", "max_distance_km", "store_penalty_uah"))
    chains = raw.get("chains", list(discovery.registry))
    if (type(count) is not int or count < 1 or not isinstance(chains, list) or len(chains) > len(discovery.registry)
            or not all(isinstance(chain, str) and chain in discovery.registry for chain in chains)):
        raise _invalid()
    active = (settings["chains"] or discovery.registry) if settings else ()
    selected = tuple(sorted(set(chains).intersection(policy.chains_for(active))))
    return PlanCriteria(max_stores=min(count, len(discovery.registry)),
                        max_distance_km=None if distance is None else float(_decimal(distance)),
                        store_penalty_uah=_decimal(penalty)), selected


def recipe_revision(rows: list[dict]) -> tuple:
    return tuple((row["id"], row["revision"], tuple(r["correspondence"]["memory_revision"] for r in row["ingredients"]))
                 for row in rows)


@dataclass(frozen=True, slots=True)
class _Context:
    generation: int
    policy: RecipePolicy
    settings_revision: tuple[str, ...]
    criteria: PlanCriteria
    chains: tuple[str, ...]
    recipe_revision: tuple
    pantry_revision: int | None
    pantry_day: date | None
    cart_revision: int | None
    queries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RecipeCalculation:
    version: str
    snapshot: RecipeInputs
    comparisons: RecipeComparisons
    payload: dict
    expires_at: datetime
    _context: _Context

    def plan_revision(self) -> dict:
        return {"source": self.snapshot.source_revision(), "recipes": self._context.recipe_revision,
                "pantry_revision": self._context.pantry_revision, "cart_revision": self._context.cart_revision}


class RecipeCalculator:
    def __init__(self, *, database: Database, discovery: Discovery, matching: Matching, clock: Clock,
                 search: RecipeSearch, policies: RecipePolicies, pantry: RecipePantry,
                 budget: RecipeBudget = RecipeBudget()):
        self._database = database
        self._discovery = discovery
        self._matching = matching
        self._clock = clock
        self._search = search
        self._policies = policies
        self._pantry = pantry
        self._budget = budget
        self._versions: OrderedDict[str, RecipeCalculation] = OrderedDict()
        self._optimizer_slot = asyncio.Lock()

    async def _cart_current(self, context: _Context) -> bool:
        return context.cart_revision is None or await self._database.local_cart_revision() == context.cart_revision

    async def _current(self, snapshot: RecipeInputs, context: _Context) -> bool:
        rows = await self._search.library.get_many(tuple(row[0] for row in context.recipe_revision))
        return (context.policy is self._policies.current and recipe_revision(rows) == context.recipe_revision
                and await self._database.recipe_input_revision((), (), ()) == context.settings_revision
                and (context.pantry_revision is None or await self._pantry.revision() == context.pantry_revision)
                and await snapshot.matches_source(self._database, self._clock, revision=context)
                and await self._cart_current(context)
                and (context.pantry_day is None or context.pantry_day == self._clock.today())
                and context.policy is self._policies.current)

    async def calculate(self, data: dict, generation: int) -> RecipeCalculation:
        policy = self._policies.current
        portions, include_cart, version = _parse(data, policy)
        settings_revision = await self._database.recipe_input_revision((), (), ())
        settings, settings_policy = await self._database.settings_state()
        criteria, chains = _criteria(data.get("criteria", {}), self._discovery, settings, settings_policy["values"], policy)
        recipes = await self._search.library.get_many(tuple(p.id for p in portions))
        for recipe, portion in zip(recipes, portions, strict=True):
            valid = {row["id"] for row in recipe["ingredients"]}
            if not (portion.have | portion.need) <= valid or (portion.base_servings is not None and recipe["servings"]):
                raise _invalid()
        pantry_day = self._clock.today() if policy.pantry_lots_enabled else None
        pantry = await self._pantry.snapshot(lots_enabled=policy.pantry_lots_enabled) if policy.pantry_enabled else None
        cart = await self._database.local_cart_snapshot() if include_cart else None
        basket, fixed = [], []
        if cart is not None:
            for line in cart.lines:
                if isinstance(line, CartNeed):
                    query = line.query.title
                    basket.append(BasketNeed(f"basket:{line.id}", query, query, Fraction(line.quantity), line.unit))
                else:
                    fixed.append(line)
        # Запити не залежать від порцій, вибору «вже є» чи того, чи відома міра.
        queries = tuple(sorted({q for recipe in recipes for row in recipe["ingredients"]
                                if (q := row["correspondence"]["query"])} | {row.query for row in basket}))
        context = _Context(generation, policy, settings_revision, criteria, chains, recipe_revision(recipes),
                           pantry.revision if pantry else None, pantry_day,
                           cart.cart_revision if cart is not None else None, queries)
        if version is not None:
            previous = self._versions.get(version)
            if (previous is None or previous._context != context or previous._context.policy is not policy
                    or not await previous.snapshot.matches_source(self._database, self._clock, revision=context)):
                raise _expired()
            source = previous.snapshot
        else:
            needs = [RecipeNeed(query, query) for query in queries]
            needs.extend(RecipeNeed(f"basket:{line.id}", line.title, (line.product_key,),
                                    fixed_store=(line.chain, line.store_id)) for line in fixed)
            source = await prepare_plan_inputs((), criteria, database=self._database, discovery=self._discovery,
                                               matching=self._matching, clock=self._clock, recipes=tuple(needs),
                                               recipe_chains=chains, recipe_revision=context)
        cancelled = Event()

        def solve():
            groups, chain_groups, snapshot, opt_inputs, chain_demands = shared_inputs(
                recipes, portions, basket, fixed, policy, pantry.entries if pantry else (), source, criteria.max_stores,
                pantry_day=pantry_day)
            comparisons = optimize_recipes(
                *opt_inputs, chain_demands=chain_demands, budget=self._budget, cancelled=cancelled.is_set,
                criterion=policy.criterion, pantry_enabled=policy.pantry_enabled,
                max_stores=criteria.max_stores, store_penalty_cents=cents(criteria.store_penalty_uah * 100),
                measure_overrides=policy.measure_overrides, produce_weight_overrides=policy.produce_weight_overrides,
            )
            return groups, chain_groups, snapshot, comparisons

        async with self._optimizer_slot:
            try:
                groups, chain_groups, snapshot, comparisons = await asyncio.to_thread(solve)
            finally:
                cancelled.set()
        current = await self._current(source, context)
        # Неповний збір можна показати, але не зі старим кошиком або прогнозом за старими партіями.
        if not current and (
            source.coherent or version is not None or not await self._cart_current(context)
            or (pantry_day is not None and await self._pantry.revision() != context.pantry_revision)
        ):
            raise _expired()
        if pantry_day is not None and (pantry_day != self._clock.today() or policy is not self._policies.current):
            raise _expired()
        self._search.require_enabled(generation)

        def view(result, chain):
            item = costing_payload(chain_groups.get(chain, groups), portions, snapshot, result,
                                   chain=chain, round_packages=policy.round_packages)
            fresh = current and (source.status == "complete" or chain is not None)
            if not fresh:
                reason = "collection_error" if source.status == "error" else "collection_incomplete"
                item["checkout_complete"] = item["used_complete"] = False
                item["reasons"] = sorted(set(item["reasons"]) | {reason})
            item["can_confirm"] = (fresh and result.selection is not None and bool(item["stores"])
                                   and set(item["reasons"]) <= _CAN_CONFIRM)
            item["optimal"] = item["checkout_complete"] and item["used_complete"]
            return item

        new_version = str(uuid4())
        combined = view(comparisons.combined, None)
        expires_at = source.expires_at
        if pantry_day is not None:
            expires_at = min(expires_at, datetime.combine(pantry_day + timedelta(days=1), time(), KYIV))
        payload = {"version": new_version, "cart_revision": context.cart_revision,
                   "observed_at": source.now.isoformat(), "valid_until": expires_at.isoformat(),
                   "status": source.status, "criterion": policy.criterion if policy.pantry_enabled else "checkout",
                   "extra_servings_enabled": policy.extra_servings_enabled,
                   "optimal": combined["optimal"], "combined": combined,
                   "by_chain": {chain: view(result, chain) for chain, result in comparisons.by_chain.items()}}
        result = RecipeCalculation(new_version, source, comparisons, payload, expires_at, context)
        self._versions[new_version] = result
        if len(self._versions) > _LIMIT:
            self._versions.popitem(last=False)
        return result

    def _cached_result(self, version: object, generation: int, chain: str | None) -> RecipeCalculation:
        result = self._versions.get(_id(version))
        if result is None or result._context.generation != generation:
            raise _expired()
        if chain is not None and chain not in result.comparisons.by_chain:
            raise _invalid()
        return result

    async def _require_current(self, result: RecipeCalculation, generation: int) -> None:
        try:
            current = await self._current(result.snapshot, result._context)
        except RecipeLibraryError as error:
            if error.status != 404:
                raise
            current = False
        self._search.require_enabled(generation)
        if not current:
            raise _expired()

    async def require_result(self, version: object, *, chain: str | None = None) -> tuple[RecipeCalculation, RecipeSelection]:
        """Повернути серверний підбір, не змінюючи комору, план або кошик."""
        generation = self._search.require_enabled()
        result = self._cached_result(version, generation, chain)
        view = result.payload["combined"] if chain is None else result.payload["by_chain"][chain]
        if not view["can_confirm"]:
            raise RecipeLibraryError(409, view["message"] or "Для дії потрібні перевірені покупки")
        await self._require_current(result, generation)
        optimization = result.comparisons.combined if chain is None else result.comparisons.by_chain[chain]
        return result, optimization.require_selection()

    async def extra_servings(self, data: dict, generation: int) -> dict:
        if not self._policies.current.extra_servings_enabled:
            raise RecipeLibraryError(403, "Додаткові порції вимкнено")
        chain = data.get("chain")
        if data.keys() - {"version", "dish_id", "chain"} or ("chain" in data and not isinstance(chain, str)):
            raise _invalid()
        dish_id = _id(data.get("dish_id"))
        result = self._cached_result(data.get("version"), generation, chain)
        view = result.payload["combined"] if chain is None else result.payload["by_chain"][chain]
        dish = next((dish for dish in view["dishes"] if dish["id"] == dish_id), None)
        if dish is None:
            raise _invalid()
        if not result.snapshot.coherent:
            return {"servings": None, "message": "Збір даних неповний. Оновіть ціни перед оцінкою порцій."}
        await self._require_current(result, generation)
        if not view["checkout_complete"]:
            return {"servings": None, "message": "Кошик не покриває всі базові потреби або не повністю перевірений."}
        baseline = flat_chain((part for row in view["dishes"] if row is not dish for part in row["ingredients"]),
                              view["basket"]["items"] if view["basket"] else ())
        projection = fixed_basket_servings(dish, view["groups"], baseline=baseline)
        if projection is None:
            return {"servings": None, "message": "Для цієї страви бракує вимірюваних кількостей або сумісних мір."}
        validity = (result.snapshot.expires_at - self._clock.now()).total_seconds()
        if validity <= 0:
            raise _expired()
        return {**projection, "valid_for_ms": int(validity * 1000)}
