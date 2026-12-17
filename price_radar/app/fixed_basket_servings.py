"""Додаткові порції лише з розподілених залишків готового підбору."""

from collections import defaultdict
from collections.abc import Iterable
from fractions import Fraction


def fixed_basket_servings(dish: dict, groups: list[dict], *, baseline: Iterable[dict] = ()) -> dict | None:
    quantities = defaultdict(Fraction)
    approximate = False
    for part in dish["ingredients"]:
        if part["quantity"] is None:
            return None
        quantity = Fraction(part["quantity"])
        if quantity > 0:
            quantities[part["group"]] += quantity
            approximate |= part["approximate"]
    if not quantities:
        return None

    count = None
    limits = []
    for group in groups:
        if group["id"] not in quantities:
            continue
        if group["unit"] is None or group["leftover"] is None:
            return None
        # Підбір уже відняв базові страви й потреби кошика в межах цього рядка.
        # Не переносимо сюди залишки інших рядків, навіть з тим самим SKU.
        per_serving = quantities[group["id"]] / dish["servings"]
        leftover = Fraction(group["leftover"])
        possible = leftover // per_serving
        approximate |= any(purchase["approximate"] or purchase["reference_weight"] for purchase in group["purchases"])
        if count is None or possible < count:
            count = possible
            limits.clear()
        if possible == count:
            limits.append({"product": group["product"], "unit": group["unit"],
                           "shortage": str(per_serving * (count + 1) - leftover)})
    if count is None:
        return None
    approximate = approximate or any(part["approximate"] and part["group"] in quantities for part in baseline)
    return {"servings": count, "approximate": approximate, "limits": limits}
