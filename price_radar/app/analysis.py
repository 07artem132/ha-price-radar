"""Вердикти за історією цін у межах однієї цінової області."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import NotRequired, TypedDict

from .messages import comparison_reasons, evaluation_reasons
from .providers.base import Offer
from .purchases import PurchaseStats, regular_interval

DEFAULT_MIN_REAL_DISCOUNT = 15
VERDICT_RANK = {"great": 0, "good": 1, "normal": 2, "fake": 3}


class PricePoint(TypedDict):
    day: date
    price: Decimal
    old_price: Decimal | None
    package: NotRequired[dict | None]


@dataclass(frozen=True, slots=True)
class Evaluation:
    verdict: str
    flags: tuple[str, ...]
    reasons: tuple[str, ...]
    score: Decimal
    ref_price: Decimal | None
    min_price_90d: Decimal | None
    pre_promo_min: Decimal | None
    real_pct: Decimal | None
    claimed_pct: Decimal | None
    history_days: int


def _in_window(point: PricePoint, end: date, days: int, *, after: int = 0) -> bool:
    return after < (end - point["day"]).days <= days


def _pre_promo_prices(history: Sequence[PricePoint], current_day: date) -> tuple[date, list[Decimal]]:
    start = current_day
    for point in sorted(history, key=lambda item: item["day"], reverse=True):
        if point["day"] >= current_day:
            continue
        if point["old_price"] is None:
            break
        start = point["day"]
    return start, [point["price"] for point in history if _in_window(point, start, 30)]


def history_summary(history: Sequence[PricePoint], today: date) -> dict[str, Decimal | None]:
    prices = [point["price"] for point in history if _in_window(point, today, 90)]
    latest = max(history, key=lambda point: point["day"], default=None)
    before = _pre_promo_prices(history, latest["day"])[1] if latest and latest["old_price"] is not None else ()
    return {"ref_price": median(prices) if prices else None, "min_price_90d": min(prices, default=None),
            "pre_promo_min": min(before, default=None)}


def _compare_units(offer: Offer, peers: Iterable[Offer]) -> tuple[Offer | None, Decimal | None, Decimal | None]:
    price = offer.unit_price
    if price is None or offer.unit_price_unit is None or offer.stock == "out_of_stock":
        return None, None, None
    comparable: dict[tuple[str, str], Offer] = {}
    for peer in peers:
        store = peer.chain, peer.store_id
        if (store == (offer.chain, offer.store_id) or peer.stock == "out_of_stock"
                or peer.unit_price is None or peer.unit_price_unit != offer.unit_price_unit):
            continue
        if store not in comparable or peer.unit_price < comparable[store].unit_price:
            comparable[store] = peer
    if not comparable:
        return None, None, None
    cheaper = min((peer for peer in comparable.values()
                   if (price - peer.unit_price) * 100 > price
                   and ("avrora" not in (offer.chain, peer.chain) or price - peer.unit_price > 1)),
                  key=lambda peer: peer.unit_price, default=None)
    typical = median(peer.unit_price for peer in comparable.values())
    saving = (typical - price) * 100 / typical if typical else None
    return cheaper, typical, saving


def evaluate(offer: Offer, history: Sequence[PricePoint], *, today: date,
             min_real_discount: int | float = DEFAULT_MIN_REAL_DISCOUNT,
             peers: Iterable[Offer] = (), chain_names: Mapping[str, str] | None = None,
             purchase: PurchaseStats | None = None) -> Evaluation:
    recent = [point for point in history if _in_window(point, today, 90)]
    prices = [point["price"] for point in recent]
    count = len(prices)
    usual = median(prices) if prices else None
    lowest = min(prices, default=None)
    real = (usual - offer.price) * 100 / usual if usual else None
    old = offer.old_price
    claimed = (old - offer.price) * 100 / old if old else None
    start, before = _pre_promo_prices(history, today) if old else (today, [])
    pre_promo_min = min(before, default=None)
    maximum = max(prices, default=None)

    flags = []
    if count < 14:
        flags.append("short_history")
    elif old:
        if old > maximum * Decimal("1.05"):
            flags.append("inflated_old_price")
        if before:
            earlier = [point["price"] for point in history if _in_window(point, start, 90, after=30)]
            if earlier and max(before) > median(earlier) * Decimal("1.10"):
                flags.append("price_hike_before_promo")
        promo_days = [point for point in recent if _in_window(point, today, min(60, count))]
        if promo_days and 5 * sum(point["old_price"] is not None for point in promo_days) >= 3 * len(promo_days):
            flags.append("always_on_sale")
        if claimed >= 10 and real is not None and real < claimed / 2:
            flags.append("overstated_discount")
    lowest_now = lowest is not None and offer.price <= lowest
    if lowest_now:
        flags.append("lowest_90d")

    cheaper, peer_median, peer_saving = _compare_units(offer, peers)
    if peer_median is not None:
        flags.append("cheaper_elsewhere" if cheaper is not None else "cheapest_nearby")

    threshold = Decimal(str(min_real_discount))
    verdict = "normal"
    if count >= 14 and real is not None:
        if real < 15 and "overstated_discount" in flags and any(
            flag in flags for flag in ("inflated_old_price", "price_hike_before_promo", "always_on_sale")
        ):
            verdict = "fake"
        elif real >= threshold and cheaper is None:
            verdict = "great" if lowest_now else "good"
    elif count < 14 and cheaper is None and peer_saving is not None and peer_saving >= threshold:
        verdict = "good"

    saving = peer_saving if count < 14 and verdict == "good" else real
    score = min(Decimal(1), max(Decimal(0), (saving or Decimal(0)) / 50))
    if verdict == "good" and not lowest_now:
        score *= Decimal("0.8")
    if regular_interval(purchase) is not None:
        score = min(Decimal(1), score * Decimal("1.2"))
    reasons = evaluation_reasons(flags, count, usual, lowest, pre_promo_min, real, claimed, old, maximum)
    if peer_median is not None:
        name = (chain_names or {}).get(cheaper.chain, cheaper.chain) if cheaper is not None else None
        reasons += comparison_reasons(offer, cheaper, name, peer_median, peer_saving)
    return Evaluation(verdict, tuple(flags), reasons, score, usual, lowest, pre_promo_min, real, claimed, count)


def best_offer(candidates: Iterable[tuple[Offer, Evaluation]]) -> tuple[Offer, Evaluation] | None:
    """Обирає серед пропозицій, які спостерігали в поточному скані."""
    return min((item for item in candidates if item[0].stock != "out_of_stock"),
               key=lambda item: (VERDICT_RANK[item[1].verdict], item[0].unit_price is None,
                                 item[0].unit_price if item[0].unit_price is not None else item[0].price,
                                 item[0].price), default=None)
