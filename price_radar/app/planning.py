"""Чистий розрахунок плану самовивозу з підготовлених пропозицій."""

import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from itertools import combinations
from math import ceil, floor

from .normalize import unit_basis
from .payloads import personal_payload
from .providers.base import Offer, Store
from .providers.zakaz import ZAKAZ_CHAINS
from .quantity_offers import PlanQuantityExplanations

_ZERO = Decimal(0)
_CENT = Decimal("0.01")
_STALE_AGE = timedelta(hours=24)
_CHAIN_NAMES = {**ZAKAZ_CHAINS, "atb": "АТБ", "avrora": "Аврора", "eva": "EVA", "silpo": "Сільпо", "varus": "Varus"}
_UNITS = {"pack": "уп.", "kg": "кг", "l": "л"}
_FRESH = re.compile(
    r"\b(?:молоч|молок|м[’ʼ']?яс|риб|овоч|фрукт|хліб|хлеб|сир|яйц|"
    r"moloch|molok|mias|mjas|myas|ryb|riba|ovoch|frukt|khlib|hlib|syr|yayc|"
    r"dairy|milk|meat|fish|vegetable|fruit|bread|bakery|cheese|egg)"
)


@dataclass(frozen=True, slots=True)
class PlanItem:
    amount: Decimal
    unit: str = "pack"
    query: str | None = None
    product_key: str | None = None


@dataclass(frozen=True, slots=True)
class PlanCriteria:
    mode: str = "cheapest"
    max_stores: int = 2
    max_distance_km: float | None = None
    chains: frozenset[str] = frozenset()
    store_penalty_uah: Decimal = Decimal(30)
    deals_premium_pct: Decimal = Decimal(15)
    max_overbuy_ratio: Decimal = Decimal("1.5")


@dataclass(frozen=True, slots=True)
class PlanCandidate:
    offer: Offer
    verdict: str = "normal"
    ref_price: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PlanPosition:
    item: PlanItem
    candidates: tuple[PlanCandidate, ...]
    tracked: bool


@dataclass(frozen=True, slots=True)
class PlanStore:
    store: Store
    distance_km: float
    site: str
    fee: Decimal = _ZERO
    free_from: Decimal | None = None


@dataclass(frozen=True, slots=True)
class PlanInputs:
    now: datetime
    positions: tuple[PlanPosition, ...]
    stores: tuple[PlanStore, ...]


type _StoreKey = tuple[str, str]


def _store_key(store: Store | Offer) -> _StoreKey:
    return store.store_id, store.chain


@dataclass(slots=True)
class _Pick:
    candidate: PlanCandidate
    store: _StoreKey
    packs: Decimal
    quantity: Decimal
    coverage: Decimal
    overbuy: bool
    price: Decimal
    cost: Decimal
    unit_price: Decimal
    deal: int = 0
    unit_tiebreak: int = 0

    @property
    def full(self) -> bool:
        return self.quantity == self.packs

    def order(self) -> tuple:
        return (not self.full, self.overbuy, -self.deal, self.cost, self.unit_price,
                self.candidate.offer.product_key, self.store)


def sale_quantity(amount: Decimal, unit: str, *, weighted: bool, size: Decimal | None,
                  size_unit: str | None, pack_count: int | None) -> tuple[Decimal | None, Decimal | None]:
    """Return checkout quantity and size per sale; None size indicates an unknown measure."""
    if weighted:
        return (amount, Decimal(1)) if unit == "kg" else (None, Decimal(1))
    if unit == "pack":
        return Decimal(ceil(amount)), Decimal(1)
    if unit == "pcs" and pack_count is not None and pack_count > 0:
        pack_size = Decimal(pack_count)
    else:
        basis = unit_basis(size, size_unit, weighted=False)
        if basis is None or (unit == "pcs" and basis[0] != unit):
            return None, None
        dimension, scale, quantity = basis
        if dimension != unit:
            return None, Decimal(1)
        pack_size = quantity / scale
    return Decimal(ceil(Fraction(amount) / Fraction(pack_size))), pack_size


def _pick(item: PlanItem, candidate: PlanCandidate, criteria: PlanCriteria) -> _Pick | None:
    offer = candidate.offer
    if offer.stock not in ("in_stock", "running_out", "unknown"):
        return None
    packs, pack_size = sale_quantity(item.amount, item.unit, weighted=offer.weighted,
                                    size=offer.size_value, size_unit=offer.size_unit, pack_count=offer.pack_count)
    if packs is None:
        return None
    assert pack_size is not None
    quantity = packs
    if offer.stock_qty is not None:
        available = offer.stock_qty if offer.weighted else Decimal(floor(offer.stock_qty))
        quantity = min(quantity, available)
    if quantity <= 0:
        return None
    coverage = pack_size * quantity
    price = min(offer.price, min((row.price for row in offer.personal if row.auto_applied and row.price is not None),
                                 default=offer.price))
    unit_price = offer.unit_price
    if unit_price is None:
        size_factor = {"g": 1000, "ml": 1000, "pcs": 1}.get(offer.size_unit)
        unit_price = (price * size_factor / offer.size_value
                      if not offer.weighted and size_factor and offer.size_value else price)
    elif price < offer.price:
        unit_price = unit_price * price / offer.price
    return _Pick(candidate, _store_key(offer), packs, quantity, coverage,
                 coverage > criteria.max_overbuy_ratio * item.amount, price, line_cost(price, quantity), unit_price)


def _options(position: PlanPosition, stores: dict[_StoreKey, PlanStore], criteria: PlanCriteria) -> list[_Pick]:
    picks = [pick for candidate in position.candidates if _store_key(candidate.offer) in stores
             if (pick := _pick(position.item, candidate, criteria)) is not None]
    if len(picks) < 2 and criteria.mode != "deals_first":
        return picks
    minimums: dict[tuple[bool, bool], Decimal] = {}
    by_cost: dict[tuple[bool, bool, Decimal], Decimal] = {}
    for pick in picks:
        level = (pick.full, pick.overbuy)
        if criteria.mode == "deals_first":
            minimums[level] = min(pick.cost, minimums.get(level, pick.cost))
        bracket = (*level, pick.cost)
        by_cost[bracket] = min(pick.unit_price, by_cost.get(bracket, pick.unit_price))
    premium_factor = 1 + criteria.deals_premium_pct / 100
    for pick in picks:
        level = (pick.full, pick.overbuy)
        if criteria.mode == "deals_first" and pick.cost <= minimums[level] * premium_factor:
            pick.deal = {"great": 2, "good": 1}.get(pick.candidate.verdict, 0)
        pick.unit_tiebreak = int(pick.unit_price > by_cost[(*level, pick.cost)])
    picks.sort(key=_Pick.order)
    return picks


def pickup_rate(rates: Iterable[tuple[Decimal, Decimal | None]]) -> tuple[Decimal, Decimal | None]:
    fee, free_from = _ZERO, _ZERO
    for next_fee, threshold in rates:
        if next_fee > _ZERO:
            fee = max(fee, next_fee)
            free_from = None if threshold is None or free_from is None else max(free_from, threshold)
    return fee, free_from


def pickup_fee(subtotal: Decimal, fee: Decimal, free_from: Decimal | None) -> Decimal:
    return fee if free_from is None or subtotal < free_from else _ZERO


def _fee(store: PlanStore, subtotal: Decimal) -> Decimal:
    return pickup_fee(subtotal, store.fee, store.free_from) if store.store.pickup_mode == "online_pickup" else _ZERO


def _select(options: list[list[_Pick]], stores: dict[_StoreKey, PlanStore], criteria: PlanCriteria) -> list[_Pick | None]:
    store_keys = sorted({pick.store for picks in options for pick in picks})
    best: list[_Pick | None] = [None] * len(options)
    best_key = None
    for count in range(1, min(criteria.max_stores, len(store_keys)) + 1):
        for keys in combinations(store_keys, count):
            allowed = set(keys)
            chosen = [next((pick for pick in picks if pick.store in allowed), None) for picks in options]
            subtotals: dict[_StoreKey, Decimal] = defaultdict(Decimal)
            full = partial = overbuys = great = good = unit_ties = 0
            for pick in chosen:
                if pick is None:
                    continue
                subtotals[pick.store] += pick.cost
                full += pick.full
                partial += not pick.full
                overbuys += pick.overbuy
                great += pick.deal == 2
                good += pick.deal == 1
                unit_ties += pick.unit_tiebreak
            # Видалення невикористаних магазинів не змінює вибрані позиції: цю комбінацію вже розглянули.
            if len(subtotals) != count:
                continue
            effective = sum(subtotal + _fee(stores[key], subtotal) for key, subtotal in subtotals.items())
            effective += criteria.store_penalty_uah * (count - 1)
            distance = sum(stores[key].distance_km for key in keys)
            key = (-full, -partial, overbuys, -great, -good, effective, unit_ties, distance, keys)
            if best_key is None or key < best_key:
                best_key, best = key, chosen
    return best


def _money(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def line_cost(price: Decimal, quantity: Decimal) -> Decimal:
    return _money(price * quantity)


def _number(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


def _display(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".").replace(".", ",") if "." in text else text


def _requested(item: PlanItem) -> dict:
    return {"amount": float(item.amount), "unit": item.unit}


def _savings(pick: _Pick, tracked: bool) -> Decimal | None:
    ref_price = pick.candidate.ref_price
    if not tracked or ref_price is None:
        return None
    return max(_ZERO, _money(ref_price * pick.quantity - pick.cost))


def _item_row(position: PlanPosition, pick: _Pick, options: list[_Pick], stale: bool, savings: Decimal | None) -> dict:
    offer = pick.candidate.offer
    item = position.item
    notes = []
    if not pick.full:
        unit = "кг" if offer.weighted else "уп."
        notes.append(f"залишок: {_display(pick.quantity)} {unit} з {_display(pick.packs)} потрібних")
    if pick.overbuy:
        unit = _UNITS[item.unit]
        notes.append(f"купуєте {_display(pick.coverage)} {unit} замість {_display(item.amount)} {unit}")
    for chain in sorted({option.candidate.offer.chain for option in options if option.candidate.verdict == "fake"}):
        notes.append(f"фейкова знижка: {_CHAIN_NAMES.get(chain, chain)}")
    if stale:
        notes.append(f"застарілі ціни, оновлено {offer.seen_at.isoformat()}")
    if not position.tracked:
        notes.append("додати у стеження")
    row = {"title": offer.title, "product_key": offer.product_key, "url": offer.url, "image": offer.image,
           "stock": offer.stock,
           "size_value": _number(offer.size_value), "size_unit": offer.size_unit, "requested": _requested(item),
           "packs": float(pick.packs), "quantity": float(pick.quantity), "available_qty": _number(offer.stock_qty),
           "sale_unit": "kg" if offer.weighted else "piece",
           "price": float(pick.price), "sum": float(pick.cost), "savings": _number(savings),
           "verdict": pick.candidate.verdict, "notes": notes}
    if pick.price < offer.price:
        row.update(personal=True, public_price=float(offer.price))
    if options_payload := [personal_payload(option) for option in offer.personal if not option.auto_applied]:
        row["personal_options"] = options_payload
    if pick.candidate.verdict == "great" and not _FRESH.search((offer.category or "").casefold().replace("_", " ")):
        row["stock_up_qty"] = float(pick.quantity * 2)
        notes.append("варто взяти про запас")
    return row


def _unavailable(position: PlanPosition, options: list[_Pick], stores: dict[_StoreKey, PlanStore]) -> dict:
    item = position.item
    if options:
        reason = "немає у вибраних для плану магазинах"
    elif not any(_store_key(candidate.offer) in stores for candidate in position.candidates):
        reason = "не знайдено пропозицій у магазинах, які відповідають критеріям"
    else:
        reason = "немає в наявності або не підходить одиниця виміру"
    return {"requested": _requested(item), "reason": reason,
            **({"product_key": item.product_key} if item.product_key is not None else {"query": item.query})}


def plan_store_payload(value: PlanStore) -> dict:
    store = value.store
    place = ", ".join(part for part in (store.city, store.name, store.address) if part)
    if store.pickup_mode == "online_pickup":
        pickup = "онлайн-видача, не сьогодні"
        if value.free_from is not None:
            pickup += f", безкоштовно від {_display(value.free_from)} ₴"
        place = f"«Точки видачі EVA.UA», №{store.store_id}, {place}"
    else:
        pickup = "з полиці"
        if store.chain == "atb":
            place = f"«Самовивіз», {place}"
        elif store.chain == "avrora":
            place = f"«Самовивіз з магазину», №{store.store_id}, {place}; замов до 14:00 — забирай сьогодні"
        elif store.chain == "varus":
            place = f"«Самовивіз», {place}"
    return {"chain": store.chain, "chain_name": _CHAIN_NAMES.get(store.chain, store.chain),
            "store_id": store.store_id, "name": store.name, "address": store.address,
            "distance_km": value.distance_km, "site": value.site, "pickup_mode": store.pickup_mode,
            "pickup_hint": f"{pickup}. {place}", "pickup_description": pickup}


def plan(inputs: PlanInputs, criteria: PlanCriteria) -> dict:
    stores = {_store_key(value.store): value for value in inputs.stores
              if (not criteria.chains or value.store.chain in criteria.chains)
              and (criteria.max_distance_km is None or value.distance_km <= criteria.max_distance_km)}
    options = [_options(position, stores, criteria) for position in inputs.positions]
    chosen = _select(options, stores, criteria)
    items: dict[_StoreKey, list[dict]] = defaultdict(list)
    explanations: dict[_StoreKey, PlanQuantityExplanations] = {}
    subtotals: dict[_StoreKey, Decimal] = defaultdict(Decimal)
    partial, unavailable = [], []
    stale: dict[tuple[_StoreKey, str], dict] = {}
    savings = total = _ZERO
    for position, picks, pick in zip(inputs.positions, options, chosen, strict=True):
        if pick is None:
            unavailable.append(_unavailable(position, picks, stores))
            continue
        offer = pick.candidate.offer
        is_stale = inputs.now - offer.seen_at > _STALE_AGE
        if is_stale:
            stale[(pick.store, offer.product_key)] = {
                "chain": offer.chain, "store_id": offer.store_id, "product_key": offer.product_key,
                "last_seen": offer.seen_at.isoformat(),
            }
        saved = _savings(pick, position.tracked)
        if saved is not None:
            savings += saved
        row = _item_row(position, pick, picks, is_stale, saved)
        items[pick.store].append(row)
        if offer.public_quantity is not None:
            if (projection := explanations.get(pick.store)) is None:
                explanations[pick.store] = projection = PlanQuantityExplanations(inputs.now)
            projection.include(offer, pick.quantity)
        subtotals[pick.store] += pick.cost
        if not pick.full:
            partial.append(row)
    ordered = []
    for key in sorted(items):
        store = stores[key]
        fee = _fee(store, subtotals[key])
        subtotal = subtotals[key] + fee
        total += subtotal
        row = {"store": plan_store_payload(store), "items": items[key], "fee": float(fee), "sum": float(subtotal)}
        if (projection := explanations.get(key)) is not None:
            row["quantity_explanations"] = projection.rows()
        ordered.append(row)
    return {"stores": ordered, "total": float(total), "savings": float(savings), "partial": partial,
            "unavailable": unavailable, "stale": list(stale.values())}
