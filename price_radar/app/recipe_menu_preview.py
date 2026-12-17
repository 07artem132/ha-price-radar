"""Прогноз доданої страви: окремий резерв і повний чек без записів."""

from bisect import insort
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from time import monotonic

from .local_cart import CartSku
from .recipe_costing import ZERO, BasketNeed, DishPortions, PantryStock, RecipePricing, checkout_reasons
from .recipe_inputs import RecipeInputs
from .recipe_optimizer import RecipeBudget, RecipeSelection, optimize_recipe_batch
from .recipe_settings import RecipePolicy


@dataclass(frozen=True, slots=True)
class Candidate:
    recipe: dict
    portion: DishPortions
    date: str
    purchase: bool


@dataclass(frozen=True, slots=True)
class Menu:
    recipes: tuple[dict, ...]
    portions: tuple[DishPortions, ...]
    basket: tuple[BasketNeed, ...]
    fixed: tuple[CartSku, ...]
    pantry: tuple[PantryStock, ...]
    day: date
    policy: RecipePolicy
    max_stores: int

    def groups(self, pricing: RecipePricing, addition: tuple[dict, DishPortions] | None = None):
        return pricing.groups(self.recipes, self.portions, self.basket, self.fixed, self.policy, self.pantry,
                              self.max_stores, pantry_day=self.day, addition=addition)


def _earliest(lots):
    return min((lot["label_date"] for lot in lots if lot["opened"] == "opened" and lot["label_date"] is not None),
               default=None)


def _lots(groups):
    used = {}
    for group in groups:
        for lot in group.addition_lots or ():
            key = lot["id"]
            used[key] = {**lot, "product": group.product,
                         "used": str(Fraction(lot["used"]) + Fraction(used.get(key, {}).get("used", "0")))}
    return list(used.values())


def screen(menu: Menu, rows, prior: RecipeInputs | None, *, deadline: float, cancelled):
    """Відбір за фактичним виділенням, а не за перетином назв."""
    if not any(stock.lot.opened == "opened" and stock.lot.label_date is not None
               and stock.lot.label_date >= menu.day for stock in menu.pantry):
        return [], 0, False, None
    pricing = RecipePricing(prior, fixed=bool(menu.fixed))
    selected = []
    eligible = 0
    for recipe, portion in rows:
        if cancelled():
            return [], 0, False, "cancelled"
        if monotonic() >= deadline:
            return [], 0, False, "time"
        groups = menu.groups(pricing, (recipe, portion))
        lots = (lot for group in groups for lot in group.addition_lots or ())
        if (earliest := _earliest(lots)) is not None:
            eligible += 1
            insort(selected, Candidate(recipe, portion, earliest, any(group.remaining != 0 for group in groups)),
                   key=lambda row: (row.date, row.portion.id))
            if len(selected) > menu.policy.suggestion_count:
                selected.pop()
    return selected, eligible, any(row.purchase for row in selected), None


def _checkout(selection: RecipeSelection, titles: dict, names: dict) -> dict:
    stores = [{"chain": store.key[0], "store_id": store.key[1], "name": names[store.key],
               "subtotal_cents": store.subtotal_cents, "fee_cents": store.fee_cents} for store in selection.stores]
    quantities = {}
    for group in selection.groups:
        for row in group.purchases:
            quantity, cost, _ = quantities.get(row.key, (ZERO, 0, row.sale_unit))
            quantities[row.key] = (quantity + row.quantity, cost + row.cost_cents, row.sale_unit)
    purchases = [{"chain": key[0], "store_id": key[1], "store_name": names[key[:2]], "product_key": key[2],
                  "title": titles[key], "quantity": str(quantity), "sale_unit": unit, "cost_cents": cost}
                 for key, (quantity, cost, unit) in sorted(quantities.items())]
    return {"checkout_cents": selection.checkout_cents, "fee_cents": sum(row["fee_cents"] for row in stores),
            "stores": stores, "purchases": purchases}


def compare(menu: Menu, candidates: list[Candidate], snapshot: RecipeInputs, *, budget: RecipeBudget,
            store_penalty_cents: int, cancelled):
    pricing = RecipePricing(snapshot, fixed=bool(menu.fixed), index_rows=True)
    scenarios = []

    def batches():
        groups = menu.groups(pricing)
        scenarios.append((checkout_reasons(groups, pricing.rows), None))
        yield pricing.demands(groups)
        for candidate in candidates:
            groups = menu.groups(pricing, (candidate.recipe, candidate.portion))
            lots = _lots(groups)
            needs = []
            for group in groups:
                rest = [part.remaining for part in group.parts if part.dish == candidate.portion.id]
                if rest and any(remaining != 0 for remaining in rest):
                    quantity = None if None in rest else str(sum(rest, ZERO))
                    needs.append({"product": group.product, "unit": group.unit, "quantity": quantity})
            scenarios.append((checkout_reasons(groups, pricing.rows), (lots, needs)))
            yield pricing.demands(groups)

    result = optimize_recipe_batch(
        batches(), pricing.sales, pricing.stores, budget=budget, cancelled=cancelled,
        criterion=menu.policy.criterion, pantry_enabled=True, max_stores=menu.max_stores,
        store_penalty_cents=store_penalty_cents, measure_overrides=menu.policy.measure_overrides,
        produce_weight_overrides=menu.policy.produce_weight_overrides,
    )
    if result.limit is not None:
        return [], result.limit

    titles = {(row.store.chain, row.store.store_id, c.offer.product_key): c.offer.title
              for row in snapshot.rows for c in row.candidates if c.purchasable}
    names = {(row.store.chain, row.store.store_id): row.store.name for row in snapshot.stores}

    def verified(selection, reasons):
        if not selection.complete:
            reasons.add("shortage")
        if selection.stores and snapshot.valid_until is None:
            reasons.add("no_price")
        return None if reasons else _checkout(selection, titles, names)

    base_reasons = scenarios[0][0]
    baseline = verified(result.selections[0], base_reasons)
    rows = []
    for candidate, selection, (reasons, (lots, needs)) in zip(candidates, result.selections[1:], scenarios[1:], strict=True):
        earliest = _earliest(lots)
        if earliest is None:
            continue
        after = verified(selection, reasons)
        delta = None if after is None or baseline is None else after["checkout_cents"] - baseline["checkout_cents"]
        rows.append({**{k: candidate.recipe[k] for k in ("id", "title", "site_name", "source_url")},
                     "servings": candidate.portion.servings, "earliest_date": earliest, "lots": lots, "needs": needs,
                     "before": baseline if delta is not None else None, "after": after if delta is not None else None,
                     "delta_cents": delta, "reasons": sorted(base_reasons | reasons)})
    rows.sort(key=lambda row: (row["earliest_date"], row["delta_cents"] is None, row["delta_cents"] or 0, row["id"]))
    return rows, None
