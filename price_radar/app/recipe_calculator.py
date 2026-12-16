"""Один збір для мереж і поєднання; версії для перерахунку та явних дій."""

import asyncio
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from threading import Event
from uuid import UUID, uuid4

from .clock import Clock
from .db import Database
from .discovery import Discovery
from .matching import Matching
from .plan_inputs import prepare_plan_inputs
from .planning import PlanCriteria
from .recipe_costing import BasketNeed, DishPortions, PantryStock, cents, costing_payload, group_demands, optimizer_inputs
from .recipe_inputs import RecipeInputs, RecipeNeed
from .recipe_library import RecipeLibraryError
from .recipe_measures import UNIT_ALIASES
from .recipe_optimizer import RecipeBudget, RecipeComparisons, RecipeSelection, optimize_recipes
from .recipe_search import RecipeSearch
from .recipe_settings import RecipePolicies, RecipePolicy

_UNITS = frozenset(UNIT_ALIASES.values())
_AMOUNT = re.compile(r"(?:\d{1,9}(?:/\d{1,9}|\.\d{1,9})?)", re.ASCII)
_BASKET_ID = re.compile(r"[\w-]{1,64}")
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


def _text(value: object) -> str:
    if not isinstance(value, str) or len(value) > 200 or "\0" in value or not (value := value.strip()):
        raise _invalid()
    return value


def _decimal(value: object) -> Decimal:
    if type(value) not in (int, float, Decimal):
        raise _invalid()
    number = Decimal(str(value))
    if not number.is_finite() or not 0 <= number <= 1_000_000_000:
        raise _invalid()
    return number


def _parse(payload: dict, policy: RecipePolicy) -> tuple[tuple[DishPortions, ...], tuple[BasketNeed, ...], str | None]:
    if payload.keys() - {"recipes", "basket", "criteria", "version"}:
        raise _invalid()
    rows, extra = payload.get("recipes", []), payload.get("basket", [])
    if (not isinstance(rows, list) or not isinstance(extra, list) or not (rows or extra)
            or len(rows) > 16 or len(extra) > 100):
        raise _invalid()
    portions, basket = [], []
    for row in rows:
        if not isinstance(row, dict) or row.keys() - {"id", "servings", "base_servings", "have", "need"}:
            raise _invalid()
        have, need = _ids(row.get("have", [])), _ids(row.get("need", []))
        if have & need:
            raise _invalid()
        portions.append(DishPortions(_id(row.get("id")), _servings(row.get("servings", policy.servings)),
                                    _servings(row["base_servings"]) if "base_servings" in row else None, have, need))
    for row in extra:
        if not isinstance(row, dict) or row.keys() != {"id", "product", "query", "quantity", "unit"}:
            raise _invalid()
        row_id, amount, unit = map(_text, (row["id"], row["quantity"], row["unit"]))
        if not _BASKET_ID.fullmatch(row_id) or not _AMOUNT.fullmatch(amount) or unit not in _UNITS:
            raise _invalid()
        try:
            quantity = Fraction(amount)
        except (ValueError, ZeroDivisionError):
            raise _invalid() from None
        if quantity <= 0:
            raise _invalid()
        # Відокремлюємо стабільний простір ключів кошика від UUID складників.
        basket.append(BasketNeed(f"basket:{row_id}", _text(row["product"]), _text(row["query"]), quantity, unit))
    if len({p.id for p in portions}) != len(portions) or len({b.id for b in basket}) != len(basket):
        raise _invalid()
    return tuple(portions), tuple(basket), _id(payload["version"]) if "version" in payload else None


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


def _recipe_revision(rows: list[dict]) -> tuple:
    return tuple((row["id"], row["revision"], tuple(r["correspondence"]["memory_revision"] for r in row["ingredients"]))
                 for row in rows)


@dataclass(frozen=True, slots=True)
class PantrySnapshot:
    revision: object = None
    entries: tuple[PantryStock, ...] = ()


async def _empty_pantry() -> PantrySnapshot:
    return PantrySnapshot()


@dataclass(frozen=True, slots=True)
class _Context:
    generation: int
    policy: RecipePolicy
    settings_revision: tuple[str, ...]
    criteria: PlanCriteria
    chains: tuple[str, ...]
    recipe_revision: tuple
    pantry_revision: object
    queries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RecipeCalculation:
    version: str
    snapshot: RecipeInputs
    comparisons: RecipeComparisons
    payload: dict
    _context: _Context


class RecipeCalculator:
    def __init__(self, *, database: Database, discovery: Discovery, matching: Matching, clock: Clock,
                 search: RecipeSearch, policies: RecipePolicies,
                 pantry: Callable[[], Awaitable[PantrySnapshot]] = _empty_pantry,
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

    async def _pantry_snapshot(self, policy: RecipePolicy) -> PantrySnapshot:
        return await self._pantry() if policy.pantry_enabled else PantrySnapshot()

    async def _current(self, snapshot: RecipeInputs, context: _Context) -> bool:
        rows = await self._search.library.get_many(tuple(row[0] for row in context.recipe_revision))
        pantry = await self._pantry_snapshot(context.policy)
        return (context.policy is self._policies.current and _recipe_revision(rows) == context.recipe_revision
                and pantry.revision == context.pantry_revision
                and await self._database.recipe_input_revision((), (), ()) == context.settings_revision
                and await snapshot.matches_source(self._database, self._clock, revision=context)
                and context.policy is self._policies.current)

    async def calculate(self, data: dict, generation: int) -> RecipeCalculation:
        policy = self._policies.current
        portions, basket, version = _parse(data, policy)
        settings_revision = await self._database.recipe_input_revision((), (), ())
        settings, settings_policy = await self._database.settings_state()
        criteria, chains = _criteria(data.get("criteria", {}), self._discovery, settings, settings_policy["values"], policy)
        recipes = await self._search.library.get_many(tuple(p.id for p in portions))
        for recipe, portion in zip(recipes, portions, strict=True):
            valid = {row["id"] for row in recipe["ingredients"]}
            if not (portion.have | portion.need) <= valid or (portion.base_servings is not None and recipe["servings"]):
                raise _invalid()
        pantry = await self._pantry_snapshot(policy)
        # Запити не залежать від порцій, вибору «вже є» чи того, чи відома міра.
        queries = tuple(sorted({q for recipe in recipes for row in recipe["ingredients"]
                                if (q := row["correspondence"]["query"])} | {row.query for row in basket}))
        context = _Context(generation, policy, settings_revision, criteria, chains, _recipe_revision(recipes), pantry.revision, queries)
        if version is not None:
            previous = self._versions.get(version)
            if (previous is None or previous._context != context or previous._context.policy is not policy
                    or not await previous.snapshot.matches_source(self._database, self._clock, revision=context)):
                raise _expired()
            source = previous.snapshot
        else:
            source = await prepare_plan_inputs((), criteria, database=self._database, discovery=self._discovery,
                                               matching=self._matching, clock=self._clock,
                                               recipes=tuple(RecipeNeed(query, query) for query in queries),
                                               recipe_chains=chains, recipe_revision=context)
        groups = group_demands(recipes, portions, basket, policy, pantry.entries)
        # Кандидати збиралися один раз за запитом; групи різних мір не ділять попит, але ділять запас SKU.
        by_query = {}
        for group in groups:
            if group.query is not None:
                by_query.setdefault(group.query, []).append(group.key)
        snapshot = replace(source, rows=tuple(replace(row, need_key=key) for row in source.rows
                                                for key in by_query.get(row.need_key, ())))
        demands, sales, stores = optimizer_inputs(groups, snapshot)
        cancelled = Event()
        async with self._optimizer_slot:
            try:
                comparisons = await asyncio.to_thread(
                    optimize_recipes, demands, sales, stores, budget=self._budget, cancelled=cancelled.is_set,
                    criterion=policy.criterion, pantry_enabled=policy.pantry_enabled,
                    max_stores=criteria.max_stores, store_penalty_cents=cents(criteria.store_penalty_uah * 100),
                    measure_overrides=policy.measure_overrides, produce_weight_overrides=policy.produce_weight_overrides,
                )
            finally:
                cancelled.set()
        current = await self._current(source, context)
        self._search.require_enabled(generation)
        # Неповний збір можна показати, але не знімок, замінений під час обчислень.
        if not current and (source.coherent or version is not None):
            raise _expired()

        def view(result, chain):
            item = costing_payload(groups, portions, snapshot, result, chain=chain, round_packages=policy.round_packages)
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
        payload = {"version": new_version, "observed_at": source.now.isoformat(), "valid_until": source.expires_at.isoformat(),
                   "status": source.status, "criterion": policy.criterion if policy.pantry_enabled else "checkout",
                   "optimal": combined["optimal"], "combined": combined,
                   "by_chain": {chain: view(result, chain) for chain, result in comparisons.by_chain.items()}}
        result = RecipeCalculation(new_version, source, comparisons, payload, context)
        self._versions[new_version] = result
        if len(self._versions) > _LIMIT:
            self._versions.popitem(last=False)
        return result

    async def require_result(self, version: object, *, chain: str | None = None) -> tuple[RecipeCalculation, RecipeSelection]:
        """Повернути серверний підбір, не змінюючи комору, план або кошик."""
        generation = self._search.require_enabled()
        result = self._versions.get(_id(version))
        if result is None or result._context.generation != generation:
            raise _expired()
        if chain is not None and chain not in result.comparisons.by_chain:
            raise _invalid()
        view = result.payload["combined"] if chain is None else result.payload["by_chain"][chain]
        if not view["can_confirm"]:
            raise RecipeLibraryError(409, view["message"] or "Для дії потрібні перевірені покупки")
        try:
            current = await self._current(result.snapshot, result._context)
        except RecipeLibraryError as error:
            if error.status != 404:
                raise
            current = False
        self._search.require_enabled(generation)
        if not current:
            raise _expired()
        optimization = result.comparisons.combined if chain is None else result.comparisons.by_chain[chain]
        return result, optimization.require_selection()
