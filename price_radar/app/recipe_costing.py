"""Масштабування, комора й розподіл двох сум із одного підбору."""

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from .normalize import without_package
from .providers.base import Offer
from .recipe_inputs import RecipeCandidate, RecipeInputs
from .recipe_measures import canonical_product, convert_quantity, normalize_ingredient_text
from .recipe_optimizer import RecipeDemand, RecipeOptimization, RecipeSale, RecipeStore
from .recipe_settings import RecipePolicy

ZERO = Fraction(0)
_UNCERTAIN = {"stale", "no_price", "unknown_stock", "pickup_unknown"}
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
class PantryStock:
    product: str
    query: str
    quantity: Fraction
    unit: str
    cost_cents: int | Fraction | None  # Точна собівартість усієї цієї кількості.


@dataclass(slots=True)
class _Part:
    dish: str | None
    id: str
    raw: str
    quantity: Fraction | None
    have: bool = False
    issue: str | None = None
    approximate: bool = False
    pantry: Fraction = ZERO
    pantry_cost: Fraction = ZERO
    unknown_home_cost: bool = False

    @property
    def remaining(self) -> Fraction | None:
        return ZERO if self.have else None if self.quantity is None else self.quantity - self.pantry


@dataclass(slots=True)
class DemandGroup:
    key: str
    product: str
    query: str | None
    unit: str | None
    parts: list[_Part] = field(default_factory=list)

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
                  policy: RecipePolicy, pantry: Sequence[PantryStock] = ()) -> tuple[DemandGroup, ...]:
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

    for recipe, portion in zip(recipes, portions, strict=True):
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
    for row in basket:
        add(_Part(None, row.id, row.query, row.quantity), canonical_product(row.product), row.query, row.unit)

    if pantry and policy.pantry_enabled:
        # Один і той самий фізичний запас не можна відняти вдруге навіть в іншій одиниці.
        left = [stock.quantity for stock in pantry]
        for group in groups:
            if group.unit is None or group.query is None or not group.remaining:
                continue
            for i, stock in enumerate(pantry):
                if not left[i] or (stock.product, _fold_query(stock.query)) != (group.product, _fold_query(group.query)):
                    continue
                converted = _convert(policy, group.product, left[i], stock.unit, group.unit)
                if not isinstance(converted.quantity, Fraction) or not converted.quantity:
                    continue
                factor = converted.quantity / left[i]
                for part in group.parts:
                    if part.remaining is None or not part.remaining or not left[i]:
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
    return tuple(groups)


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


def optimizer_inputs(groups: Sequence[DemandGroup], snapshot: RecipeInputs):
    sales = {}
    by_group = defaultdict(dict)
    for row in snapshot.rows:
        for candidate in row.candidates:
            if candidate.purchasable:
                assert candidate.price is not None
                key = (row.store.chain, row.store.store_id, candidate.offer.product_key)
                if key not in sales:
                    sales[key] = _sale(candidate.offer, candidate.price, key)
                by_group[row.need_key][key] = None
    demands = tuple(RecipeDemand(g.key, g.product, g.remaining, g.unit or "", tuple(by_group[g.key])) for g in groups)
    stores = {(s.store.chain, s.store.store_id): RecipeStore((s.store.chain, s.store.store_id), s.distance_km,
              cents(s.fee * 100), None if s.free_from is None else cents(s.free_from * 100)) for s in snapshot.stores}
    # Мережа без придатних пропозицій лишається у порівнянні; такий магазин optimizer не може вибрати.
    for row in snapshot.rows:
        key = row.store.chain, row.store.store_id
        if key not in stores:
            stores[key] = RecipeStore(key)
    return demands, tuple(sales.values()), tuple(stores.values())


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
        used = {} if computed is None or computed.used_cents is None else _split(computed.used_cents, shares)
        collection = rows[group.key]
        row_reasons = {reason for row in collection for reason in row.reasons}
        uncertain = bool(row_reasons & _UNCERTAIN) or any(row.status != "complete" for row in collection)
        if selection is None:
            row_reasons.add("optimization_incomplete")
        if need != 0:
            if group.query and group.unit and need is not None and not collection:
                row_reasons.add("no_stores")
            if any(row.status == "error" for row in collection):
                row_reasons.add("collection_error")
            if any(row.status == "incomplete" for row in collection):
                row_reasons.add("collection_incomplete")
            if shortage:
                row_reasons.add("shortage")
                if any(c.purchasable and c.offer.sale_kind == "unknown" for row in collection for c in row.candidates):
                    row_reasons.add("unknown_package")
        if computed is not None and computed.purchases:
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
            checkout_value = (checkout_by_part[part.id] if part.id in checkout_by_part else
                              0 if current and remaining == 0 else None)
            known_used = (used.get(part.id, 0) + known_pantry.get(part.id, 0)
                          if part.id in used or part.id in known_pantry else 0 if used_complete else None)
            parts_payload[part.id] = {"id": part.id, "raw": part.raw, "group": group.key, "quantity": _quantity(part.quantity),
                                      "pantry": str(part.pantry), "needed": _quantity(remaining), "have": part.have,
                                      "approximate": part.approximate, "checkout_cents": checkout_value,
                                      "used_cents": known_used, "checkout_complete": checkout_complete,
                                      "used_complete": used_complete, "reasons": sorted(part_reasons)}
            totals[part.dish][part.id] = parts_payload[part.id]
        group_payload.append({"id": group.key, "unit": group.unit, "product": group.product, "query": group.query,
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
