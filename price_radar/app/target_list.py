"""Доказ повної мінімальної публічної вартості фіксованого списку."""

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

from .planning import line_cost, pickup_fee, pickup_rate, sale_quantity
from .target_evaluation import Location, References, coverage_facts

_ZERO = Decimal(0)
_NODE_LIMIT = 50_000


@dataclass(frozen=True, slots=True)
class Lot:
    key: tuple[str, str, str]
    quantity: Decimal
    capacity: Decimal
    cost: Decimal
    rate: tuple[Decimal, Decimal | None] = (_ZERO, None)

    @property
    def location(self) -> Location:
        return self.key[0], self.key[1]


def _minimum(options: list[list[Lot]], cancelled: Callable[[], bool], node_limit: int
             ) -> tuple[tuple[Decimal, tuple[tuple[str, str, str], ...]] | None, bool]:
    options = [sorted(row, key=lambda lot: (lot.cost, lot.key)) for row in options]
    remaining = [_ZERO] * (len(options) + 1)
    for index in range(len(options) - 1, -1, -1):
        remaining[index] = remaining[index + 1] + options[index][0].cost
    used: dict[tuple[str, str, str], Decimal] = {}
    selected: list[Lot] = []
    subtotals: dict[Location, Decimal] = {}
    best = None

    def walk(index: int, cost: Decimal) -> bool:
        nonlocal best, node_limit
        if node_limit <= 0 or cancelled():
            return False
        node_limit -= 1
        if best is not None and cost + remaining[index] > best[0]:
            return True
        if index == len(options):
            rates = defaultdict(list)
            for lot in selected:
                if lot.rate[0]:
                    rates[lot.location].append(lot.rate)
            fee = sum((pickup_fee(subtotals[shop], *pickup_rate(terms)) for shop, terms in rates.items()), _ZERO)
            # Рівності вирішує канонічний watch_id-порядок, незалежно від порядку рядків форми.
            result = line_cost(cost + fee, Decimal(1)), tuple(lot.key for lot in selected)
            if best is None or result < best:
                best = result
            return True
        for lot in options[index]:
            already = used.get(lot.key, _ZERO)
            use = already + lot.quantity
            if use > lot.capacity:
                continue
            shop = lot.location
            subtotal = subtotals.get(shop, _ZERO)
            used[lot.key], subtotals[shop] = use, subtotal + lot.cost
            selected.append(lot)
            if not walk(index + 1, cost + lot.cost):
                return False
            selected.pop()
            used[lot.key], subtotals[shop] = already, subtotal
        return True

    complete = walk(0, _ZERO)
    return best, complete


def evaluate_list(row: Mapping, refs: References, coverage: dict, now: datetime,
                  cancelled: Callable[[], bool], *, node_limit: int = _NODE_LIMIT) -> tuple[dict, datetime | None]:
    definition = row["definition"]
    facts, issues, until = coverage_facts(definition, coverage, refs, now)
    options: dict[int, list[Lot]] = {item["watch_id"]: [] for item in definition["items"]}
    for item, store, fact in facts:
        watch_id = item["watch_id"]
        amount = Decimal(item["amount"])
        quantity, size = sale_quantity(amount, item["unit"], weighted=fact["weighted"],
                                       size=Decimal(fact["size"]) if fact["size"] is not None else None,
                                       size_unit=fact["size_unit"], pack_count=fact["pack_count"])
        reason = None
        if size is None:
            reason = "unknown_unit"
        elif quantity is None:
            continue
        else:
            pickup = None
            observed = fact["stock_qty"]
            capacity = Decimal(observed) if observed is not None else Decimal(1)
            if observed is None and (fact["weighted"] or quantity > capacity):
                reason = "unknown_stock"
            elif quantity > capacity:
                continue
            elif store["chain"] == "eva" and fact["pickup_mode"] == "online_pickup":
                pickup = fact.get("pickup")
                if pickup is None:
                    reason = "unknown_pickup"
                else:
                    expiry = datetime.fromisoformat(pickup["until"])
                    if expiry <= now:
                        reason = "unknown_pickup"
                    else:
                        assert until is not None
                        until = min(until, expiry)
            if reason is None:
                rate = ((Decimal(pickup["fee"]), Decimal(pickup["free_from"]) if pickup["free_from"] is not None else None)
                        if pickup is not None else (_ZERO, None))
                options[watch_id].append(Lot((store["chain"], store["store_id"], fact["product_key"]), quantity,
                                             capacity, line_cost(Decimal(fact["price"]), quantity), rate))
        if reason is not None:
            issues.append({"code": reason, "watch_id": watch_id, **store})
    if not issues:
        issues.extend({"code": "insufficient_coverage", "watch_id": key} for key, lots in options.items() if not lots)
    if issues:
        return {"status": "incomplete", "issues": issues}, None
    best, complete = _minimum([lots for _, lots in sorted(options.items())], cancelled, node_limit)
    if not complete:
        return {"status": "incomplete", "issues": [{"code": "calculation_limit"}]}, None
    if best is None:
        return {"status": "incomplete", "issues": [{"code": "insufficient_coverage"}]}, None
    amount, selected = best
    locations = sorted({(chain, store) for chain, store, _ in selected})
    return {"status": "above" if amount * 100 > row["threshold_cents"] else "at_or_below",
            "unit": "list", "amount_uah": f"{amount:.2f}",
            "stores": [{"chain": chain, "store_id": store} for chain, store in locations]}, until
