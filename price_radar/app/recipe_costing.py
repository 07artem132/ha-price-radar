"""Масштабування, комора й розподіл двох сум із одного підбору."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from fractions import Fraction

from .local_cart import CartSku
from .normalize import without_package
from .providers.base import Offer
from .recipe_inputs import RecipeCandidate, RecipeInputs, RecipeStoreInput
from .recipe_measures import canonical_product, convert_quantity, normalize_ingredient_text
from .recipe_optimizer import RecipeDemand, RecipeOptimization, RecipeSale, RecipeStore, SKUKey, sale_coverage
from .recipe_settings import RecipePolicy

ZERO = Fraction(0)
_UNCERTAIN = {"stale", "no_price", "unknown_stock", "pickup_unknown"}
_SKU_UNITS = {"piece": "piece", "packaged": "pack", "weighted": "kg"}
_WHOLE = {"морква": "pcs", "цибуля": "pcs", "картопля": "pcs", "буряк": "pcs", "часник": "head"}
_PACK_LABEL = re.compile(r"\b(?:(?P<count>[1-9][0-9]{0,5})\s+)?(?P<unit>гол[іо]вк(?:а|и|у)|гол[іо]вок|пучок|пучк(?:а|и|ів))\b")
_CLOVE_CONTENT = re.compile(r"\b(?P<count>[1-9][0-9]{0,5})\s+зубчик(?:и|ів)?\b")


def cents(value: Decimal | Fraction) -> int:
    value = Fraction(value)
    return (2 * value.numerator + value.denominator) // (2 * value.denominator)


@dataclass(frozen=True, slots=True)
class DishPortions:
    id: str
    servings: int
    base_servings: int | None = None
    have: frozenset[str] = frozenset()
    need: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class BasketNeed:
    id: str
    product: str
    query: str
    quantity: Fraction
    unit: str


@dataclass(frozen=True, slots=True)
class PantryLot:
    id: str
    opened: str
    label_date: date | None
    date_kind: str | None

    def order(self, today: date) -> tuple:
        day = self.label_date
        return (1 if day is None else 2 if day < today else 0, day,
                day is None or self.opened != "opened", self.id)

    def payload(self) -> dict:
        return {"id": self.id, "opened": self.opened, "date_kind": self.date_kind,
                "label_date": self.label_date.isoformat() if self.label_date else None}


@dataclass(frozen=True, slots=True)
class PantryStock:
    product: str
    query: str
    quantity: Fraction
    unit: str
    cost_cents: int | Fraction | None  # Точна собівартість усієї цієї кількості.
    lot: PantryLot | None = None


@dataclass(slots=True)
class _Part:
    dish: str | None
    id: str
    raw: str
    quantity: Fraction | None
    have: bool = False
    issue: str | None = None
    approximate: bool = False
    cart_covered: Fraction = ZERO
    pantry: Fraction = ZERO
    pantry_cost: Fraction = ZERO
    unknown_home_cost: bool = False

    @property
    def remaining(self) -> Fraction | None:
        return ZERO if self.have else None if self.quantity is None else self.quantity - self.cart_covered - self.pantry


@dataclass(slots=True)
class DemandGroup:
    key: str
    product: str
    query: str | None
    unit: str | None
    parts: list[_Part] = field(default_factory=list)
    fixed: CartSku | None = None
    fixed_candidate: SKUKey | None = None
    fixed_shares: dict[str, Fraction] = field(default_factory=dict)
    pantry_lots: list[dict] = field(default_factory=list)
    addition_lots: list[dict] | None = None

    @property
    def remaining(self) -> Fraction | None:
        return None if any(part.remaining is None for part in self.parts) else sum(
            (part.remaining for part in self.parts), ZERO)


def _fold_query(query: str) -> str:
    return normalize_ingredient_text(query).casefold()


def pantry_identity(product: str, query: str) -> tuple[str, str]:
    return canonical_product(product), _fold_query(query)


def _convert(policy: RecipePolicy, product: str, quantity: Fraction, source: str, target: str):
    return convert_quantity(quantity, source, target, product=product, measure_overrides=policy.measure_overrides,
                            produce_weight_overrides=policy.produce_weight_overrides)


def group_demands(recipes: Sequence[dict], portions: Sequence[DishPortions], basket: Sequence[BasketNeed],
                  policy: RecipePolicy, pantry: Sequence[PantryStock] = (), *,
                  pantry_day: date | None = None, addition: tuple[dict, DishPortions] | None = None
                  ) -> tuple[DemandGroup, ...]:
    compatible = defaultdict(list)
    groups: list[DemandGroup] = []

    def add(part: _Part, product: str, query: str | None, unit: str | None) -> None:
        if not query or not unit or part.quantity is None:
            groups.append(DemandGroup(part.id, product, query, unit, [part]))
            return
        identity = product, _fold_query(query)
        # Нормалізуємо г↔кг, мл↔л та кухонні міри; не замінюємо використання у штуках довідковою вагою наперед.
        target = "g" if unit == "kg" else "ml" if unit in {"l", "tsp", "tbsp", "cup"} else unit
        if target != unit:
            base = _convert(policy, product, part.quantity, unit, target)
            if isinstance(base.quantity, Fraction):
                part.quantity, unit, part.approximate = base.quantity, target, base.approximate
        for group in compatible[identity]:
            converted = _convert(policy, product, part.quantity, unit, group.unit)
            if isinstance(converted.quantity, Fraction) and not converted.approximate:
                part.quantity = converted.quantity
                group.parts.append(part)
                return
        group = DemandGroup(part.id, product, query, unit, [part])
        compatible[identity].append(group)
        groups.append(group)

    def add_recipe(recipe: dict, portion: DishPortions) -> None:
        base = Fraction(portion.base_servings or recipe["servings"]) if portion.base_servings or recipe["servings"] else None
        for row in recipe["ingredients"]:
            row_id = row["id"]
            query = row["correspondence"]["query"]
            product = canonical_product(row["product"] or "")
            if row["correspondence"]["source"] in {"row", "memory"} and row["correspondence"]["choices"]:
                product = canonical_product(query)
            have = row_id in portion.have or (row_id not in portion.need and product in policy.have_by_default)
            unit = row["unit"]
            value = row["quantity"]
            quantity = Fraction(value) * portion.servings / base if base and isinstance(value, str) and unit else None
            issue = ("unknown_servings" if not base else "unknown_unit" if unit is None else
                     "unknown_quantity" if quantity is None else "unmatched" if not query else None)
            add(_Part(recipe["id"], row_id, row["raw"], quantity, have, issue, unknown_home_cost=have),
                product, query, unit)

    for recipe, portion in zip(recipes, portions, strict=True):
        add_recipe(recipe, portion)
    for row in basket:
        add(_Part(None, row.id, row.query, row.quantity), canonical_product(row.product), row.query, row.unit)
    if addition is not None:
        add_recipe(*addition)
    _apply_pantry(groups, policy, pantry, pantry_day, addition[1].id if addition is not None else None)
    return tuple(groups)


def _phases(groups: Sequence[DemandGroup], addition: str | None):
    if addition is None:
        yield from ((False, group, group.parts) for group in groups)
        return
    for extra in (False, True):
        for group in groups:
            parts = [part for part in group.parts if (part.dish == addition) == extra]
            if parts:
                yield extra, group, parts


def _apply_pantry(groups: Sequence[DemandGroup], policy: RecipePolicy, pantry: Sequence[PantryStock],
                  today: date | None, addition: str | None = None) -> None:
    if pantry and policy.pantry_enabled:
        if today is not None:
            pantry = sorted((stock for stock in pantry
                             if stock.lot.label_date is None or stock.lot.label_date >= today),
                            key=lambda stock: stock.lot.order(today))
        # Один і той самий фізичний запас не можна відняти вдруге навіть в іншій одиниці.
        left = [stock.quantity for stock in pantry]
        identities = [pantry_identity(stock.product, stock.query) for stock in pantry]
        for extra, group, parts in _phases(groups, addition):
            if group.unit is None or group.query is None or not any(part.remaining for part in parts):
                continue
            identity = group.product, _fold_query(group.query)
            for i, stock in enumerate(pantry):
                if not left[i] or identities[i] != identity:
                    continue
                converted = _convert(policy, group.product, left[i], stock.unit, group.unit)
                if (not isinstance(converted.quantity, Fraction) or not converted.quantity
                        or (today is not None and converted.approximate)):
                    continue
                before = left[i]
                factor = converted.quantity / before
                for part in parts:
                    if not part.remaining or not left[i]:
                        continue
                    quantity = min(part.remaining, left[i] * factor)
                    used = quantity / factor
                    left[i] -= used
                    part.pantry += quantity
                    part.approximate |= converted.approximate
                    if stock.cost_cents is None:
                        part.unknown_home_cost = True
                    else:
                        part.pantry_cost += Fraction(stock.cost_cents) * used / stock.quantity
                if today is not None and left[i] != before:
                    lots = group.pantry_lots
                    if extra:
                        if group.addition_lots is None:
                            group.addition_lots = []
                        lots = group.addition_lots
                    lots.append({**stock.lot.payload(), "unit": stock.unit,
                                 "used": str(before - left[i]), "leftover": str(left[i]),
                                 "recommended": stock.lot.label_date is not None})


def _sale(offer: Offer, price: Decimal, key: tuple[str, str, str]) -> RecipeSale:
    title = canonical_product(without_package(offer.title))
    words = tuple(re.findall(r"\w+", title))
    kind, count, size, unit = offer.sale_kind, offer.pack_count, offer.size_value, offer.size_unit
    whole = pack_unit = None
    if kind == "weighted":
        # Вага каталогу тут є одиницею замовлення, а не масою плоду.
        if words and all(word in {"вагова", "ваговий", "ціла", "цілий", "свіжа", "свіжий", "ваг"} for word in words[1:]):
            whole = _WHOLE.get(words[0])
        if whole is not None:
            size = unit = None
    elif label := _PACK_LABEL.search(title):
        pack_unit = "head" if label["unit"].startswith("гол") else "bunch"
        explicit = label["count"] or (1 if label["unit"] in {"голівка", "головка", "пучок"} else None)
        if count is None and explicit is not None:
            count = int(explicit)
        if count is not None and kind == "unknown":
            kind = "packaged"
        if pack_unit == "head" and (cloves := _CLOVE_CONTENT.search(title)):
            size, unit = int(cloves["count"]), "clove"
    return RecipeSale(key, price, kind, count, size, unit, offer.stock_qty, pack_unit, whole)


def _candidate_sales(snapshot: RecipeInputs):
    sales: dict[SKUKey, RecipeSale] = {}
    by_group: dict[str, dict[SKUKey, None]] = defaultdict(dict)
    for row in snapshot.rows:
        for candidate in row.candidates:
            if candidate.purchasable:
                assert candidate.price is not None
                key = (row.store.chain, row.store.store_id, candidate.offer.product_key)
                if key not in sales:
                    sales[key] = _sale(candidate.offer, candidate.price, key)
                by_group[row.need_key][key] = None
    return sales, by_group


def _demands(groups: Sequence[DemandGroup], candidates: Mapping[str, Mapping[SKUKey, None]], *,
             by_query: bool = False) -> tuple[RecipeDemand, ...]:
    return tuple(RecipeDemand(g.key, g.product, g.remaining, g.unit or "",
                              (() if g.fixed_candidate is None else (g.fixed_candidate,)) if g.fixed else
                              tuple(candidates.get(g.query if by_query else g.key, ())),
                              fixed=g.fixed is not None) for g in groups)


def optimizer_inputs(groups: Sequence[DemandGroup], snapshot: RecipeInputs):
    sales, by_group = _candidate_sales(snapshot)
    return _demands(groups, by_group), tuple(sales.values()), _optimizer_stores(snapshot)


def _optimizer_stores(snapshot: RecipeInputs) -> tuple[RecipeStore, ...]:
    stores = {(s.store.chain, s.store.store_id): RecipeStore((s.store.chain, s.store.store_id), s.distance_km,
              cents(s.fee * 100), None if s.free_from is None else cents(s.free_from * 100)) for s in snapshot.stores}
    # Мережа без придатних пропозицій лишається у порівнянні; такий магазин optimizer не може вибрати.
    for row in snapshot.rows:
        key = row.store.chain, row.store.store_id
        if key not in stores:
            stores[key] = RecipeStore(key)
    return tuple(stores.values())


class RecipePricing:
    """Одна індексація пропозицій на всі області й сценарії калькуляції."""
    def __init__(self, snapshot: RecipeInputs | None, *, fixed: bool, index_rows: bool = False) -> None:
        self._sales, self._by_query = ({}, {}) if snapshot is None else _candidate_sales(snapshot)
        self.sales = tuple(self._sales.values())
        self.stores = () if snapshot is None else _optimizer_stores(snapshot)
        self.rows: dict[str, list[RecipeStoreInput]] = defaultdict(list)
        if index_rows and snapshot is not None:
            for row in snapshot.rows:
                self.rows[row.need_key].append(row)
        self._confirmed_units = {
            (row.need_key, row.store.chain, row.store.store_id, candidate.offer.product_key):
                _SKU_UNITS.get(candidate.offer.sale_kind)
            for row in snapshot.rows if row.need_key.startswith("basket:")
            for candidate in row.candidates if candidate.purchasable
        } if fixed and snapshot is not None else {}

    def demands(self, groups: Sequence[DemandGroup]) -> tuple[RecipeDemand, ...]:
        return _demands(groups, self._by_query, by_query=True)

    def groups(self, recipes: Sequence[dict], portions: Sequence[DishPortions], basket: Sequence[BasketNeed],
               fixed: Sequence[CartSku], policy: RecipePolicy, pantry: Sequence[PantryStock],
               max_stores: int, *, chain: str | None = None, pantry_day: date | None = None,
               addition: tuple[dict, DishPortions] | None = None) -> tuple[DemandGroup, ...]:
        """Покриття закріпленими товарами залежить від області, решту покриває комора."""
        groups = group_demands(recipes, portions, basket, policy, addition=addition)
        if not fixed and not pantry:
            return groups
        addition_id = addition[1].id if addition is not None else None
        by_query = self._by_query
        chosen_stores = set()
        reserved: dict[SKUKey, Fraction] = defaultdict(Fraction)
        fixed_groups = []
        for line in fixed:
            key = (line.chain, line.store_id, line.product_key)
            identity = f"basket:{line.id}"
            quantity = Fraction(line.quantity)
            product = canonical_product(line.title)
            group = DemandGroup(identity, product, line.title, line.unit,
                                [_Part(None, identity, line.title, quantity)], fixed=line)
            fixed_groups.append(group)
            if key not in by_query.get(identity, ()) or (chain is not None and chain != line.chain):
                continue
            sale = self._sales[key]
            sale_unit = self._confirmed_units.get((identity, *key))
            # Не переносимо кількість зі старої одиниці продажу та не вигадуємо запас.
            if line.unit != sale_unit or (sale.stock_qty is not None and reserved[key] + quantity > sale.stock_qty):
                continue
            if key[:2] not in chosen_stores and len(chosen_stores) == max_stores:
                continue
            chosen_stores.add(key[:2])
            reserved[key] += quantity
            group.fixed_candidate = key
            left = quantity
            for _, target, parts in _phases(groups, addition_id):
                if not left:
                    break
                if target.unit is None or key not in by_query.get(target.query, ()) or not any(
                        part.remaining for part in parts):
                    continue
                converted = sale_coverage(target.product, target.unit, sale, measure_overrides=policy.measure_overrides,
                                          produce_weight_overrides=policy.produce_weight_overrides)
                if converted is None:
                    continue
                rate, approximate = converted
                for part in parts:
                    if not left:
                        break
                    if part.remaining:
                        used = min(left, part.remaining / rate)
                        part.cart_covered += used * rate
                        part.approximate |= approximate
                        group.fixed_shares[part.id] = used
                        left -= used
            if left:
                group.fixed_shares[identity] = left
        _apply_pantry(groups, policy, pantry, pantry_day, addition_id)
        return (*groups, *fixed_groups) if fixed_groups else groups


def shared_inputs(recipes: Sequence[dict], portions: Sequence[DishPortions], basket: Sequence[BasketNeed],
                  fixed: Sequence[CartSku], policy: RecipePolicy, pantry: Sequence[PantryStock],
                  snapshot: RecipeInputs, max_stores: int, *, pantry_day: date | None = None):
    pricing = RecipePricing(snapshot, fixed=bool(fixed))

    def scope(chain: str | None):
        return pricing.groups(recipes, portions, basket, fixed, policy, pantry, max_stores,
                              chain=chain, pantry_day=pantry_day)

    combined = scope(None)
    # Пошук і статус пари складник–магазин не залежать від залишку чи області перегляду.
    keys = defaultdict(list)
    for group in combined:
        keys[group.key if group.fixed else group.query].append(group.key)
    grouped = tuple(replace(row, need_key=key) for row in snapshot.rows for key in keys.get(row.need_key, ()))
    chains = dict.fromkeys(store.key[0] for store in pricing.stores)
    chain_groups = {chain: scope(chain) for chain in chains} if fixed and len(chains) > 1 else {}
    return (combined, chain_groups, replace(snapshot, rows=grouped),
            (pricing.demands(combined), pricing.sales, pricing.stores),
            {chain: pricing.demands(groups) for chain, groups in chain_groups.items()} or None)


def _collection_issues(rows: Sequence[RecipeStoreInput]):
    if any(row.status == "error" for row in rows):
        yield "collection_error"
    if any(row.status == "incomplete" for row in rows):
        yield "collection_incomplete"


def checkout_reasons(groups: Sequence[DemandGroup], rows_by_query: Mapping[str, Sequence[RecipeStoreInput]]) -> set[str]:
    reasons = set()
    for group in groups:
        reasons.update(part.issue for part in group.parts if part.issue and not part.have)
        need = group.remaining
        if need == 0:
            continue
        rows = rows_by_query.get(group.key if group.fixed else group.query, ())
        if group.fixed and group.fixed_candidate is None:
            reasons.add("fixed_unavailable")
        if group.query and group.unit and need is not None and not rows:
            reasons.add("no_stores")
        reasons.update(_collection_issues(rows))
        reasons.update(reason for row in rows for reason in row.reasons if reason in _UNCERTAIN)
    return reasons


def _split(total: int | Fraction, shares: Mapping[str, Fraction | int]) -> dict[str, int]:
    size = sum(shares.values())
    if not size:
        return {}
    quotas = {key: Fraction(total) * weight / size for key, weight in shares.items()}
    allocated = {key: amount.numerator // amount.denominator for key, amount in quotas.items()}
    order = sorted(quotas, key=lambda key: (allocated[key] - quotas[key], key))
    for key in order[:cents(Fraction(total)) - sum(allocated.values())]:
        allocated[key] += 1
    return allocated


def _money(value: Decimal | None) -> int | None:
    return None if value is None else cents(value * 100)


def _quantity(value: Fraction | None) -> str | None:
    return str(value) if value is not None else None


def _candidate(candidate: RecipeCandidate) -> dict:
    offer = candidate.offer
    return {"product_key": offer.product_key, "title": offer.title, "price_cents": _money(candidate.price),
            "public_price_cents": _money(offer.price), "stock": offer.stock, "price_scope": offer.price_scope,
            "seen_at": offer.seen_at.isoformat(), "valid_until": candidate.valid_until.isoformat(),
            "personal": None if candidate.personal is None else {"kind": candidate.personal.kind,
                        "condition": candidate.personal.conditions}}


def costing_payload(groups: Sequence[DemandGroup], portions: Sequence[DishPortions], snapshot: RecipeInputs,
                    result: RecipeOptimization, *, chain: str | None, round_packages: bool) -> dict:
    selection = result.selection
    rows = defaultdict(list)
    candidates = {}
    for row in snapshot.rows:
        if chain is None or row.store.chain == chain:
            rows[row.need_key].append(row)
            for candidate in row.candidates:
                candidates[row.store.chain, row.store.store_id, candidate.offer.product_key] = candidate
    stores = {(s.store.chain, s.store.store_id): s for s in snapshot.stores}
    group_results = {} if selection is None else {g.key: g for g in selection.groups}
    totals = defaultdict(dict)
    purchases_by_store = defaultdict(lambda: defaultdict(Fraction))
    fixed_checkout = defaultdict(int)
    for group in groups:
        if group.fixed and (computed := group_results.get(group.key)) is not None:
            for purchase in computed.purchases:
                for part_id, amount in _split(purchase.cost_cents, group.fixed_shares).items():
                    fixed_checkout[part_id] += amount
    parts_payload = {}
    group_payload = []
    all_reasons = set()
    coverage = 0
    current = selection is not None
    for group in groups:
        computed = group_results.get(group.key)
        need = group.remaining
        purchases = []
        checkout_by_part = defaultdict(int)
        shares = {p.id: p.remaining for p in group.parts if p.remaining}
        shortage = computed.shortage if computed is not None else None
        used = {} if group.fixed or computed is None or computed.used_cents is None else _split(computed.used_cents, shares)
        collection = rows[group.key]
        row_reasons = {reason for row in collection for reason in row.reasons}
        uncertain = bool(row_reasons & _UNCERTAIN) or any(row.status != "complete" for row in collection)
        if selection is None:
            row_reasons.add("optimization_incomplete")
        if need != 0:
            if group.query and group.unit and need is not None and not collection:
                row_reasons.add("no_stores")
            row_reasons.update(_collection_issues(collection))
            if shortage:
                row_reasons.add("fixed_unavailable" if group.fixed else "shortage")
                if any(c.purchasable and c.offer.sale_kind == "unknown" for row in collection for c in row.candidates):
                    row_reasons.add("unknown_package")
        if computed is not None and computed.purchases:
            if group.fixed:
                shares = group.fixed_shares
            else:
                checkout_by_part.update(_split(sum(p.cost_cents for p in computed.purchases), shares))
            total_share = sum(shares.values())
            for purchase in computed.purchases:
                key = purchase.key[:2]
                store = stores[key]
                for part_id, share in shares.items():
                    purchases_by_store[key][part_id] += purchase.cost_cents * share / total_share
                purchases.append({**_candidate(candidates[purchase.key]), "chain": key[0], "store_id": key[1],
                                  "store_name": store.store.name, "sale_unit": purchase.sale_unit,
                                  "quantity": str(purchase.quantity), "covered": str(purchase.covered),
                                  "cost_cents": purchase.cost_cents, "whole_count": purchase.whole_count,
                                  "approximate": purchase.approximate, "reference_weight": purchase.reference_weight})
        pantry_cost = {p.id: p.pantry_cost for p in group.parts if p.pantry_cost}
        known_pantry = _split(sum(pantry_cost.values(), ZERO), pantry_cost)
        for part in group.parts:
            remaining = part.remaining
            part_reasons = set(row_reasons) if remaining != 0 else set()
            if part.issue and not part.have:
                part_reasons.add(part.issue)
            if part.unknown_home_cost:
                part_reasons.add("unknown_home_cost")
            checkout_complete = current and (remaining == 0 or (remaining is not None and not shortage
                                              and computed is not None and part.issue is None and not uncertain))
            used_complete = checkout_complete and not part.unknown_home_cost
            all_reasons.update(part_reasons)
            coverage += checkout_complete
            bought = fixed_checkout.get(part.id)
            checkout_value = (checkout_by_part.get(part.id, 0) + (bought or 0)
                              if part.id in checkout_by_part or bought is not None else
                              0 if current and (remaining == 0 or checkout_complete) else None)
            known_used = (used.get(part.id, 0) + known_pantry.get(part.id, 0) + (bought or 0)
                          if part.id in used or part.id in known_pantry or bought is not None else
                          0 if used_complete else None)
            parts_payload[part.id] = {"id": part.id, "raw": part.raw, "group": group.key, "quantity": _quantity(part.quantity),
                                      "pantry": str(part.pantry), "cart_covered": str(part.cart_covered),
                                      "needed": _quantity(remaining), "have": part.have,
                                      "approximate": part.approximate, "checkout_cents": checkout_value,
                                      "used_cents": known_used, "checkout_complete": checkout_complete,
                                      "used_complete": used_complete, "reasons": sorted(part_reasons)}
            totals[part.dish][part.id] = parts_payload[part.id]
        fixed = group.fixed
        group_payload.append({"id": group.key, "unit": group.unit, "product": group.product, "query": group.query,
                              **({"fixed": {"chain": fixed.chain, "store_id": fixed.store_id,
                                            "product_key": fixed.product_key}} if fixed is not None else {}),
                              **({"pantry_lots": group.pantry_lots} if group.pantry_lots else {}),
                              "needed": _quantity(need), "shortage": _quantity(shortage),
                              "leftover": None if computed is None else str(computed.leftover), "purchases": purchases,
                              "collection": [{"chain": row.store.chain, "store_id": row.store.store_id,
                                              "store_name": row.store.name, "status": row.status,
                                              "reasons": sorted(row.reasons),
                                              "candidates": [_candidate(c) for c in row.candidates]} for row in collection]})
    store_payload = []
    if selection is not None:
        for s in selection.stores:
            store = stores[s.key]
            store_payload.append({"chain": s.key[0], "store_id": s.key[1], "name": store.store.name,
                                  "distance_km": store.distance_km, "subtotal_cents": s.subtotal_cents,
                                  "fee_cents": s.fee_cents})
            for key, fee in _split(s.fee_cents, purchases_by_store[s.key]).items():
                parts_payload[key]["checkout_cents"] += fee

    def total(parts) -> dict:
        parts = tuple(parts)
        values = {}
        for kind in ("checkout", "used"):
            values[f"{kind}_complete"] = current and all(part[f"{kind}_complete"] for part in parts)
            known = [part[f"{kind}_cents"] for part in parts if part[f"{kind}_cents"] is not None]
            values[f"{kind}_cents"] = sum(known) if any(known) or values[f"{kind}_complete"] else None
        return values

    dishes = []
    for portion in portions:
        dishes.append({"id": portion.id, "servings": portion.servings, "ingredients": list(totals[portion.id].values()),
                       **total(totals[portion.id].values())})
        for kind in ("checkout", "used"):
            value = dishes[-1][f"{kind}_cents"]
            dishes[-1][f"{kind}_per_serving_cents"] = None if value is None else cents(Fraction(value, portion.servings))
    local_basket = None
    if totals[None]:
        local_basket = {"items": list(totals[None].values()), **total(totals[None].values())}
    return {**total(parts_payload.values()), "leading": "checkout" if round_packages else "used", "dishes": dishes,
            "basket": local_basket, "groups": group_payload, "stores": store_payload, "reasons": sorted(all_reasons),
            "covered": coverage, "ingredient_count": len(parts_payload), "stale": "stale" in all_reasons,
            "limit": result.limit, "message": result.message}
