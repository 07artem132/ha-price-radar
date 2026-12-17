"""Перетворення перевірених потреб і збереженого плану на рядки HA."""

from collections import defaultdict
from fractions import Fraction
from hashlib import sha256

from .recipe_commands import RecipeCommandRow
from .recipe_measures import convert_quantity
from .recipe_settings import RecipePolicy

_UNITS = {"g": "г", "kg": "кг", "ml": "мл", "l": "л", "pcs": "шт.",
          "clove": "зуб.", "head": "гол.", "bunch": "пуч.", "tsp": "ч. л.", "tbsp": "ст. л.", "cup": "скл."}
_SALE_UNITS = {"piece": "шт.", "pack": "уп.", "kg": "кг"}
_TODO_AMOUNTS = {"g", "kg", "ml", "l", "pcs"}
_UNRESOLVED = {"unmatched", "unknown_unit", "unknown_quantity", "unknown_servings"}


def _amount(quantity: Fraction) -> str:
    denominator = quantity.denominator
    digits = 0
    while denominator > 1:
        reduced = denominator // 10 if denominator % 10 == 0 else (
            denominator // 2 if denominator % 2 == 0 else denominator // 5 if denominator % 5 == 0 else denominator)
        if reduced == denominator:
            return str(quantity)
        denominator = reduced
        digits += 1
    if not digits:
        return str(quantity)
    scale = 10**digits
    whole, fraction = divmod(quantity.numerator * scale // quantity.denominator, scale)
    return f"{whole}.{fraction:0{digits}d}"


def _row_id(*values: str) -> str:
    return sha256("\0".join(values).encode()).hexdigest()


def _display(text: str) -> str:
    return " ".join(text.split()).replace("price_radar:plan:", "план:")


def shopping_rows(view: dict, policy: RecipePolicy) -> tuple[list[RecipeCommandRow], list[str]]:
    parts = defaultdict(list)
    for block in (*view["dishes"], {"ingredients": (view["basket"] or {}).get("items", [])}):
        for part in block["ingredients"]:
            if part["needed"] != "0":
                parts[part["group"]].append(part)

    rows = []
    optional = []
    for group in view["groups"]:
        needed = group["needed"]
        if needed == "0" or group.get("fixed") or not (ingredients := parts[group["id"]]):
            continue
        product, query = group["product"], group["query"]
        name = _display(query or product or ingredients[0]["raw"])
        quantity = None if needed is None else Fraction(needed)
        unit = group["unit"]
        if quantity is not None and unit == "ml":
            converted = convert_quantity(quantity, unit, "g", product=product,
                                         measure_overrides=policy.measure_overrides,
                                         produce_weight_overrides=policy.produce_weight_overrides)
            if isinstance(converted.quantity, Fraction):
                quantity, unit = converted.quantity, "g"
        summary = name
        notes = []
        if quantity is not None and unit:
            amount = _amount(quantity)
            label = f"{amount} {_UNITS.get(unit, unit)}"
            if unit in _TODO_AMOUNTS and "/" not in amount:
                summary += f" {label}"
            else:
                notes.append(f"Потрібно: {label}")
        notes.extend(dict.fromkeys(_display(part["raw"]) for part in ingredients if part["raw"] != name))
        key = _row_id(group["id"], summary, *notes)
        rows.append(RecipeCommandRow(key, summary, "\n".join([*notes, f"price_radar:shopping:{key}"])))
        if not group["purchases"] or any(_UNRESOLVED.intersection(part["reasons"]) for part in ingredients):
            optional.append(key)
    return rows, optional


def pickup_rows(plan: dict) -> list[RecipeCommandRow]:
    rows = []
    plan_id = plan["plan_id"]
    for group in plan["stores"]:
        store = group["store"]
        for item in group["items"]:
            amount = Fraction(item["confirmed_quantity"])
            if amount <= 0:
                continue
            whole, kop = divmod(item["sum_cents"], 100)
            key = _row_id(plan_id, store["chain"], store["store_id"], item["product_key"])
            unit = _SALE_UNITS[item["sale_unit"]]
            summary = f"{item['title']} × {_amount(amount)} {unit} — {store['name']}, {whole}.{kop:02d} ₴"
            rows.append(RecipeCommandRow(key, summary, f"price_radar:plan:{plan_id}"))
    return rows
