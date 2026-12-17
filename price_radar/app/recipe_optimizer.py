"""Підбір покупок для вже зіставлених потреб і доступних товарів."""

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from math import ceil, floor, lcm
from sys import getsizeof
from time import monotonic as monotonic_time
from typing import Literal

from .recipe_measures import ActualMeasure, Conversion, MeasureOverrides, Reference, convert_quantity


type Quantity = int | Decimal | Fraction
type StoreKey = tuple[str, str]
type SKUKey = tuple[str, str, str]
type Criterion = Literal["checkout", "unit_with_pantry"]
type Limit = Literal["states", "memory", "time", "cancelled"]

_ZERO = Fraction(0)
_UNFINISHED = "Підбір не завершено"


@dataclass(frozen=True, slots=True)
class RecipeDemand:
    """Дефіцит сумісної групи після комори; None означає невідому кількість."""

    key: str
    product: str
    quantity: Quantity | None
    unit: str
    candidates: tuple[SKUKey, ...]
    fixed: bool = False  # Один закріплений SKU в точній одиниці продажу.


@dataclass(frozen=True, slots=True)
class RecipeSale:
    """Ціна за одиницю продажу (₴), запас — у тих самих одиницях."""

    key: SKUKey
    price: Decimal
    sale_kind: Literal["piece", "packaged", "weighted", "unknown"]
    pack_count: int | None = None
    size_value: Quantity | None = None
    size_unit: str | None = None
    stock_qty: Quantity | None = None
    pack_unit: str | None = None   # Підтверджено: напр. голівка або пучок замість «шт.».
    whole_unit: str | None = None  # Підтверджений цілий ваговий плід; ціна й запас все одно за кг.


@dataclass(frozen=True, slots=True)
class RecipeStore:
    key: StoreKey
    distance_km: float = 0
    fee_cents: int = 0
    free_from_cents: int | None = None


@dataclass(frozen=True, slots=True)
class RecipeBudget:
    max_states: int = 50_000
    max_bytes: int = 32 * 1024 * 1024
    max_seconds: float = 2

    def __post_init__(self) -> None:
        if not (0 < self.max_states <= 50_000 and 0 < self.max_bytes <= 32 * 1024 * 1024
                and 0 < self.max_seconds <= 2):
            raise ValueError("Бюджет підбору має бути додатним і не перевищувати захисних меж")


@dataclass(frozen=True, slots=True)
class RecipePurchase:
    key: SKUKey
    quantity: Fraction  # Упаковки/штуки або кг (також для цілого плоду).
    sale_unit: Literal["piece", "pack", "kg"]
    covered: Fraction  # У мірі попиту, включно із залишком.
    price: Decimal
    cost_cents: int
    whole_count: int | None
    approximate: bool
    reference_weight: bool


@dataclass(frozen=True, slots=True)
class RecipeGroupCost:
    key: str
    unit: str
    needed: Fraction | None
    shortage: Fraction | None
    leftover: Fraction
    used_cents: int | None
    purchases: tuple[RecipePurchase, ...]


@dataclass(frozen=True, slots=True)
class RecipeStoreCost:
    key: StoreKey
    subtotal_cents: int
    fee_cents: int


@dataclass(frozen=True, slots=True)
class RecipeSelection:
    complete: bool
    checkout_cents: int | None
    used_cents: int | None
    groups: tuple[RecipeGroupCost, ...]
    stores: tuple[RecipeStoreCost, ...]


@dataclass(frozen=True, slots=True)
class RecipeOptimization:
    selection: RecipeSelection | None
    limit: Limit | None = None

    @property
    def message(self) -> str | None:
        return _UNFINISHED if self.limit is not None else None

    def require_selection(self) -> RecipeSelection:
        """Шлюз для дій; дефіцит завершеного підбору підтверджується окремо."""
        if self.selection is None:
            raise ValueError(_UNFINISHED)
        return self.selection


@dataclass(frozen=True, slots=True)
class RecipeComparisons:
    combined: RecipeOptimization
    by_chain: Mapping[str, RecipeOptimization]


@dataclass(frozen=True, slots=True)
class RecipeBatch:
    selections: tuple[RecipeSelection, ...]
    limit: Limit | None = None


class _Stopped(Exception):
    def __init__(self, reason: Limit) -> None:
        self.reason = reason


class _Budget:
    def __init__(self, limits: RecipeBudget, now: Callable[[], float], cancelled: Callable[[], bool] | None) -> None:
        self.limits = limits
        self.now = now
        self.deadline = now() + limits.max_seconds
        self.cancelled = cancelled
        self.bytes = 0
        self.states = 0

    def check(self) -> None:
        if self.cancelled is not None and self.cancelled():
            raise _Stopped("cancelled")
        if self.now() >= self.deadline:
            raise _Stopped("time")

    def reserve(self, size: int, *, state: bool = False) -> None:
        if state and self.states >= self.limits.max_states:
            raise _Stopped("states")
        if self.bytes + size > self.limits.max_bytes:
            raise _Stopped("memory")
        self.bytes += size
        self.states += state


def _size(number: int | Fraction) -> int:
    size = getsizeof(number)
    if isinstance(number, Fraction):
        size += getsizeof(number.numerator) + getsizeof(number.denominator)
    return size


def _round(cents: Fraction) -> int:
    # Невід’ємні ціни; еквівалент ROUND_HALF_UP без контексту Decimal.
    return (2 * cents.numerator + cents.denominator) // (2 * cents.denominator)


@dataclass(frozen=True, slots=True)
class _Option:
    sale: RecipeSale
    group: int
    store: StoreKey
    step: Fraction  # Кількість продажу на крок пошуку (кг для цілого плоду).
    coverage: Fraction
    cents: Fraction
    approximate: bool
    reference_weight: bool

    @property
    def divisible(self) -> bool:
        return self.sale.sale_kind == "weighted" and self.sale.whole_unit is None


def _normalize(
    demand: RecipeDemand, sale: RecipeSale, group: int,
    measure_overrides: MeasureOverrides | None, produce_weight_overrides: Mapping[str, Reference] | None,
) -> _Option | None:
    if sale.sale_kind == "unknown" or (sale.stock_qty is not None and sale.stock_qty <= 0):
        return None

    def convert(amount: Quantity, source: str, target: str, actual: ActualMeasure | None = None) -> Conversion:
        return convert_quantity(Fraction(amount), source, target, product=demand.product, actual=actual,
                                measure_overrides=measure_overrides, produce_weight_overrides=produce_weight_overrides)

    step = Fraction(1)
    reference_weight = False
    if sale.sale_kind == "weighted":
        actual = None
        if sale.whole_unit:
            if sale.size_value and sale.size_unit in ("g", "kg"):
                actual = ActualMeasure(sale.whole_unit, sale.size_unit, sale.size_value)
            weight = convert(1, sale.whole_unit, "kg", actual)
            if not isinstance(weight.quantity, Fraction):
                return None
            step = weight.quantity
            reference_weight = actual is None
        converted = convert(step, "kg", demand.unit, actual)
    else:
        converted = None
        if sale.size_value and sale.size_unit:
            converted = convert(sale.size_value, sale.size_unit, demand.unit)
        if converted is None or converted.quantity is None or converted.approximate:
            count = sale.pack_count if sale.pack_count is not None else (1 if sale.sale_kind == "piece" else None)
            if count:
                by_count = convert(count, sale.pack_unit or "pcs", demand.unit)
                if by_count.quantity is not None and (
                    converted is None or converted.quantity is None or not by_count.approximate
                ):
                    converted = by_count
    if converted is None or not isinstance(converted.quantity, Fraction) or converted.quantity <= 0:
        return None
    return _Option(sale, group, sale.key[:2], step, converted.quantity, Fraction(sale.price) * 100,
                   converted.approximate or reference_weight, reference_weight)


def sale_coverage(product: str, unit: str, sale: RecipeSale, *,
                  measure_overrides: MeasureOverrides | None = None,
                  produce_weight_overrides: Mapping[str, Reference] | None = None) -> tuple[Fraction, bool] | None:
    """Підтверджена міра використання однієї одиниці продажу, без округлення покупки."""
    option = _normalize(RecipeDemand("", product, 1, unit, ()), sale, 0, measure_overrides, produce_weight_overrides)
    return None if option is None else (option.coverage / option.step, option.approximate)


@dataclass(slots=True)
class _Group:
    demand: RecipeDemand
    scale: int
    need: int | None
    covered: int | Fraction = 0
    cents: int = 0
    removable: int | None = None

    def used(self) -> Fraction:
        if not self.covered or self.need is None:
            return _ZERO
        return Fraction(self.cents * min(self.need, self.covered), self.covered)


@dataclass(slots=True)
class _Decision:
    option: _Option
    quantity: Fraction
    covered: int | Fraction
    cents: int
    previous_group: tuple[int | Fraction, int, int | None]
    previous_subtotal: int | None
    previous_stock: Fraction | None


class _Search:
    # Надбавки покривають службові записи, посилання та резерв при рості контейнерів.
    _FRAME_BYTES = 1024
    _OPTION_BYTES = 512
    _RESULT_BYTES = 768

    def __init__(self, demands: Sequence[RecipeDemand], stores: Mapping[StoreKey, RecipeStore],
                 sales: Mapping[SKUKey, RecipeSale], budget: _Budget, *, max_stores: int,
                 penalty: int, unit: bool, measure_overrides: MeasureOverrides | None,
                 produce_weight_overrides: Mapping[str, Reference] | None) -> None:
        self.stores = stores
        self.budget = budget
        self.max_stores = max_stores
        self.penalty = penalty
        self.unit = unit
        self.groups: list[_Group] = []
        self.discrete: list[tuple[_Option, int]] = []
        self.weighted: list[_Option] = []
        self.subtotals: dict[StoreKey, int] = {}
        self.taken: dict[SKUKey, Fraction] = {}
        self.weight_rows: set[tuple[int, SKUKey]] = set()
        self.path: list[_Decision] = []
        self.seen: set[tuple] = set()
        self.best: RecipeSelection | None = None
        self.best_order: tuple | None = None
        self.best_bytes = 0

        for demand in sorted(demands, key=lambda row: row.key):
            budget.check()
            need = Fraction(demand.quantity) if demand.quantity is not None else None
            budget.reserve(self._OPTION_BYTES + (_size(need) if need is not None else 0))
            scale = need.denominator if need else 1
            options = []
            if need and not demand.fixed:
                candidate_bytes = 128 * len(demand.candidates)
                budget.reserve(candidate_bytes)
                for key in sorted(set(demand.candidates)):
                    budget.check()
                    if key[:2] not in stores or key not in sales:
                        continue
                    option = _normalize(demand, sales[key], len(self.groups), measure_overrides, produce_weight_overrides)
                    if option is None:
                        continue
                    budget.reserve(self._OPTION_BYTES + sum(map(_size, (option.step, option.coverage, option.cents))))
                    if option.divisible:
                        self.weighted.append(option)
                    else:
                        options.append(option)
                        scale = lcm(scale, option.coverage.denominator)
                budget.bytes -= candidate_bytes
            self.groups.append(_Group(demand, scale, int(need * scale) if need is not None else None))
            self.discrete.extend((opt, int(opt.coverage * scale)) for opt in options)
            if demand.fixed and need and demand.candidates:
                key, = demand.candidates
                if key[:2] not in stores or key not in sales:
                    continue
                sale = sales[key]
                budget.reserve(self._OPTION_BYTES + _size(need))
                option = _Option(sale, len(self.groups) - 1, key[:2], Fraction(1), Fraction(1),
                                 Fraction(sale.price) * 100, False, False)
                available = self._available(option)
                if self._allows(option) and (available is None or available >= need):
                    self._push(option, need, int(need * scale), scale)

    def _remember(self, stage: int) -> bool:
        # Не зливаємо різні суми магазину, витрати групи або спільний залишок.
        groups = tuple((g.covered, g.cents, g.removable) for g in self.groups)
        stocks = tuple(sorted(self.taken.items()))
        shops = tuple(sorted(self.subtotals.items()))
        weight_rows = tuple(sorted(self.weight_rows))
        key = (stage, groups, stocks, shops, weight_rows)
        if key in self.seen:
            return False
        size = 256 + sum(map(getsizeof, (key, groups, stocks, shops, weight_rows)))
        size += sum(map(getsizeof, weight_rows))
        size += sum(getsizeof(row) + _size(row[0]) + _size(row[1]) + (0 if row[2] is None else _size(row[2]))
                    for row in groups)
        size += sum(getsizeof(row) + _size(row[1]) for rows in (stocks, shops) for row in rows)
        self.budget.reserve(size, state=True)
        self.seen.add(key)
        return True

    def _available(self, option: _Option) -> Fraction | None:
        stock = option.sale.stock_qty
        if stock is None:
            return None
        return Fraction(stock) - self.taken.get(option.sale.key, _ZERO)

    def _push(self, option: _Option, quantity: Fraction, covered: int | Fraction, step: int | None) -> None:
        group = self.groups[option.group]
        subtotal = self.subtotals.get(option.store)
        stock = self.taken.get(option.sale.key)
        cents = _round(option.cents * quantity)
        self.path.append(_Decision(option, quantity, covered, cents, (group.covered, group.cents, group.removable),
                                   subtotal, stock))
        group.covered += covered
        group.cents += cents
        if step is not None:
            group.removable = step if group.removable is None else min(group.removable, step)
        else:
            self.weight_rows.add((option.group, option.sale.key))
        self.subtotals[option.store] = (subtotal or 0) + cents
        if option.sale.stock_qty is not None:
            self.taken[option.sale.key] = (stock or _ZERO) + quantity

    def _pop(self) -> None:
        row = self.path.pop()
        opt = row.option
        group = self.groups[opt.group]
        group.covered, group.cents, group.removable = row.previous_group
        if opt.divisible:
            self.weight_rows.remove((opt.group, opt.sale.key))
        if row.previous_subtotal is None:
            del self.subtotals[opt.store]
        else:
            self.subtotals[opt.store] = row.previous_subtotal
        if row.previous_stock is not None:
            self.taken[opt.sale.key] = row.previous_stock
        elif opt.sale.stock_qty is not None:
            del self.taken[opt.sale.key]

    def _allows(self, option: _Option) -> bool:
        return option.store in self.subtotals or len(self.subtotals) < self.max_stores

    def _branches(self, stage: int) -> Iterator[int]:
        self.budget.check()
        if not self._remember(stage):
            return
        if stage < len(self.discrete):
            opt, step = self.discrete[stage]
            group = self.groups[opt.group]
            if self._allows(opt) and group.covered < group.need:
                available = self._available(opt)
                maximum = ceil(Fraction(group.need - group.covered, step))
                if available is not None:
                    maximum = min(maximum, floor(available / opt.step))
                minimum = step if group.removable is None else min(step, group.removable)
                # Не купувати таку кількість, після якої можна прибрати одну одиницю.
                maximum = min(maximum, (group.need + minimum - 1 - group.covered) // step)
                for count in range(maximum, 0, -1):
                    self.budget.check()
                    self._push(opt, opt.step * count, step * count, step)
                    yield stage + 1
                    self._pop()
            yield stage + 1
            return

        self._evaluate()
        # Після фасувань вага заповнює лише дефіцит. Порядок важливий: ваговий SKU
        # може закінчитися в одній групі, і його більше не буде для інших.
        for opt in self.weighted:
            self.budget.check()
            group = self.groups[opt.group]
            missing = group.need - group.covered
            if missing <= 0 or not self._allows(opt) or (opt.group, opt.sale.key) in self.weight_rows:
                continue
            rate = opt.coverage * group.scale
            quantity = missing / rate
            available = self._available(opt)
            if available is not None:
                quantity = min(quantity, available)
            if quantity <= 0:
                continue
            self._push(opt, quantity, quantity * rate, None)
            yield stage
            self._pop()
            # За різкої зміни плати за видачу має значення і менша порція
            # вагового: решту дефіциту можна взяти в іншого продавця.
            store = self.stores[opt.store]
            threshold = store.free_from_cents
            required = threshold - self.subtotals.get(opt.store, 0) if threshold is not None else 0
            if store.fee_cents and required > 0 and opt.cents:
                to_threshold = (required - Fraction(1, 2)) / opt.cents
                if to_threshold < quantity:
                    self._push(opt, to_threshold, to_threshold * rate, None)
                    yield stage
                    self._pop()

    def _evaluate(self) -> None:
        full = partial = 0
        fraction = extra = used = _ZERO
        for group in self.groups:
            if group.need is None:
                continue
            full += group.covered >= group.need
            partial += 0 < group.covered < group.need
            if group.need:
                fraction += min(group.covered / Fraction(group.need), 1)
            extra += Fraction(max(0, group.covered - group.need), group.scale)
            used += group.used()
        fees = 0
        distance = 0.0
        for key, subtotal in self.subtotals.items():
            store = self.stores[key]
            fees += store.fee_cents if store.free_from_cents is None or subtotal < store.free_from_cents else 0
            distance += store.distance_km
        checkout = sum(self.subtotals.values()) + fees
        penalty = max(0, len(self.subtotals) - 1) * self.penalty
        cost = used + fees if self.unit else checkout
        order = (-full, -partial, -fraction, cost + penalty, checkout, extra, distance)
        # Стабільний порядок перебору group → store → SKU вирішує точну нічию.
        if self.best_order is not None and order >= self.best_order:
            return
        size = self._RESULT_BYTES * (1 + len(self.groups) + len(self.path) + len(self.subtotals))
        self.budget.reserve(size)
        self.best = self._selection(full == len(self.groups), checkout)
        self.best_order = order
        self.budget.bytes -= self.best_bytes
        self.best_bytes = size

    def _selection(self, complete: bool, checkout: int) -> RecipeSelection:
        purchases: list[list[RecipePurchase]] = [[] for _ in self.groups]
        for row in self.path:
            opt = row.option
            group = self.groups[opt.group]
            sale_unit = ("kg" if opt.sale.sale_kind == "weighted" else
                         "piece" if group.demand.fixed and opt.sale.sale_kind == "piece" else "pack")
            purchases[opt.group].append(RecipePurchase(
                opt.sale.key, row.quantity, sale_unit,
                Fraction(row.covered, group.scale), opt.sale.price, row.cents,
                int(row.quantity / opt.step) if opt.sale.whole_unit and not group.demand.fixed else None,
                opt.approximate, opt.reference_weight,
            ))
        groups = tuple(RecipeGroupCost(
            g.demand.key, g.demand.unit, None if g.need is None else Fraction(g.need, g.scale),
            None if g.need is None else Fraction(max(0, g.need - g.covered), g.scale),
            Fraction(max(0, g.covered - (g.need or 0)), g.scale),
            _round(g.used()) if g.covered or g.need == 0 else None,
            tuple(sorted(rows, key=lambda row: row.key)),
        ) for g, rows in zip(self.groups, purchases, strict=True))
        stores = tuple(RecipeStoreCost(key, subtotal, store.fee_cents if (
            (store := self.stores[key]).free_from_cents is None or subtotal < store.free_from_cents) else 0)
            for key, subtotal in sorted(self.subtotals.items()))
        used = sum(g.used_cents for g in groups if g.used_cents is not None)
        return RecipeSelection(complete, checkout if stores or complete else None,
                               used if complete or any(g.used_cents is not None for g in groups) else None, groups, stores)

    def run(self) -> RecipeSelection:
        # Явний стек: лише поточний шлях зворотних змін, а не кошик на кожен стан.
        stack: list[Iterator[int]] = []
        stage = 0
        while True:
            self.budget.reserve(self._FRAME_BYTES)
            stack.append(self._branches(stage))
            while stack:
                step = next(stack[-1], None)
                if step is not None:
                    stage = step
                    break
                stack.pop()
                self.budget.bytes -= self._FRAME_BYTES
            else:
                break
        assert self.best is not None
        return self.best


def _solve(rows: Sequence[RecipeDemand], stores: Mapping[StoreKey, RecipeStore],
           sales: Mapping[SKUKey, RecipeSale], limit: _Budget, **criteria) -> RecipeSelection:
    base = limit.bytes
    search = _Search(rows, stores, sales, limit, **criteria)
    selection = search.run()
    limit.check()
    limit.bytes = base + search.best_bytes
    limit.states = 0
    return selection


def optimize_recipe_batch(
    batches: Iterable[Sequence[RecipeDemand]], sales: Sequence[RecipeSale], stores: Sequence[RecipeStore], *,
    criterion: Criterion = "checkout", pantry_enabled: bool = False, max_stores: int = 2,
    store_penalty_cents: int = 0, measure_overrides: MeasureOverrides | None = None,
    produce_weight_overrides: Mapping[str, Reference] | None = None, budget: RecipeBudget = RecipeBudget(),
    monotonic: Callable[[], float] = monotonic_time, cancelled: Callable[[], bool] | None = None,
) -> RecipeBatch:
    """Один бюджет для базового й розширених кошиків без розкладів по мережах."""
    limit = _Budget(budget, monotonic, cancelled)
    selections = []
    try:
        limit.check()
        limit.reserve(256 * (1 + len(sales) + len(stores)))
        candidates = {sale.key: sale for sale in sales}
        scope = {store.key: store for store in stores}
        for rows in batches:
            limit.check()
            demand_bytes = 256 * len(rows)
            limit.reserve(demand_bytes)
            selections.append(_solve(rows, scope, candidates, limit, max_stores=max_stores,
                                     penalty=store_penalty_cents, unit=pantry_enabled and criterion == "unit_with_pantry",
                                     measure_overrides=measure_overrides,
                                     produce_weight_overrides=produce_weight_overrides))
            limit.bytes -= demand_bytes
        limit.check()
        return RecipeBatch(tuple(selections))
    except _Stopped as stopped:
        return RecipeBatch((), stopped.reason)


def optimize_recipes(
    demands: Sequence[RecipeDemand], sales: Sequence[RecipeSale], stores: Sequence[RecipeStore], *,
    criterion: Criterion = "checkout", pantry_enabled: bool = False, max_stores: int = 2,
    store_penalty_cents: int = 0, measure_overrides: MeasureOverrides | None = None,
    produce_weight_overrides: Mapping[str, Reference] | None = None, budget: RecipeBudget = RecipeBudget(),
    monotonic: Callable[[], float] = monotonic_time, cancelled: Callable[[], bool] | None = None,
    chain_demands: Mapping[str, Sequence[RecipeDemand]] | None = None,
) -> RecipeComparisons:
    """Порівняти мережі й поєднання за одним бюджетом; викликати поза циклом HTTP.

    Вхід уже враховує відстань, чинність цін, запас і правила відповідності.
    Ключі груп, магазинів та SKU унікальні. Для невідомої наявності не передавати
    пропозицію: stock_qty=None — товар доступний без відомого ліміту купівлі.
    """
    limit = _Budget(budget, monotonic, cancelled)
    by_chain = {}
    chain_names = sorted({row.key[0] for row in stores})
    try:
        limit.check()
        limit.reserve(256 * (1 + len(demands) + len(sales) + len(stores)))
        candidates = {sale.key: sale for sale in sales}

        def solve(rows: Sequence[RecipeDemand], scope: Mapping[StoreKey, RecipeStore]) -> RecipeOptimization:
            return RecipeOptimization(_solve(rows, scope, candidates, limit, max_stores=max_stores,
                                            penalty=store_penalty_cents,
                                            unit=pantry_enabled and criterion == "unit_with_pantry",
                                            measure_overrides=measure_overrides,
                                            produce_weight_overrides=produce_weight_overrides))

        for chain in chain_names:
            rows = demands if chain_demands is None else chain_demands[chain]
            by_chain[chain] = solve(rows, {store.key: store for store in stores if store.key[0] == chain})
        combined = (by_chain[chain_names[0]] if len(chain_names) == 1 and chain_demands is None else
                    solve(demands, {store.key: store for store in stores}))
        return RecipeComparisons(combined, by_chain)
    except _Stopped as stopped:
        result = RecipeOptimization(None, stopped.reason)
        return RecipeComparisons(result, dict.fromkeys(chain_names, result))
