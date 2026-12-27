"""Вердикти за історією цін у межах однієї цінової області."""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import NotRequired, TypedDict

from .messages import comparison_reasons, evaluation_reasons
from .providers.base import Offer
from .purchases import PurchaseStats, regular_interval
from .reference.presentation import ReferenceSeries, ReferenceSummary, summarize_reference

DEFAULT_MIN_REAL_DISCOUNT = 15
REFERENCE_DAYS = 90
SUMMARY_HISTORY_DAYS = REFERENCE_DAYS + 1  # 90 днів до сьогодні й поточний день.
PRE_PROMO_DAYS = 30
SALE_FREQUENCY_DAYS = 60
_PROMOTION_WARNINGS = ("inflated_old_price", "price_hike_before_promo", "always_on_sale", "overstated_discount")
_DAY = timedelta(days=1)
VERDICT_RANK = {"great": 0, "good": 1, "normal": 2, "fake": 3}


class PricePoint(TypedDict):
    day: date
    price: Decimal
    old_price: Decimal | None
    package: NotRequired[dict | None]
    archive_source: NotRequired[str]
    origin: NotRequired[str]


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
    promotion_evidence: dict | None = None
    reference: ReferenceSummary | None = None


def describe_reference(
    evaluation: Evaluation, series: Sequence[ReferenceSeries], *, chain: str, today: date,
    chain_names: Mapping[str, str] | None = None,
) -> Evaluation:
    """Додає лише довідкове пояснення до вже готової оцінки."""
    if evaluation.history_days < 14:
        if note := summarize_reference(series, chain=chain, today=today, chain_names=chain_names):
            reference, reason = note
            return replace(evaluation, reference=reference, reasons=(*evaluation.reasons, reason))
    return evaluation


def _in_window(point: PricePoint, end: date, days: int, *, after: int = 0) -> bool:
    return after < (end - point["day"]).days <= days


def _pre_promo_points(history: Sequence[PricePoint], current_day: date) -> tuple[date, list[PricePoint]]:
    start = current_day
    for point in sorted(history, key=lambda item: item["day"], reverse=True):
        if point["day"] >= current_day:
            continue
        if point["old_price"] is None:
            break
        start = point["day"]
    return start, [point for point in history if _in_window(point, start, PRE_PROMO_DAYS)]


def _period(start: date, end: date, observed: Iterable[date]) -> dict:
    days = sorted(set(observed))
    gaps = []
    next_day = start
    for day in days:
        if next_day < day:
            gaps.append([next_day.isoformat(), (day - _DAY).isoformat()])
        next_day = day + _DAY
    if next_day <= end:
        gaps.append([next_day.isoformat(), end.isoformat()])
    return {"start": start.isoformat(), "end": end.isoformat(), "observed": len(days),
            "days": (end - start).days + 1, "gaps": gaps}


def _window(end: date, days: int, points: Sequence[PricePoint], *, after: int = 0) -> dict:
    return _period(end - timedelta(days=days), end - timedelta(days=after + 1),
                   (point["day"] for point in points))


def _promotion_evidence(offer: Offer, history: Sequence[PricePoint], today: date, start: date,
                        recent: Sequence[PricePoint], before: Sequence[PricePoint], before_max: Decimal | None,
                        earlier: Sequence[PricePoint], earlier_median: Decimal | None, maximum: Decimal | None,
                        promo_days: Sequence[PricePoint], promo_count: int, frequency_days: int,
                        flags: Sequence[str], real: Decimal | None, claimed: Decimal) -> dict:
    evidence = {
        "scope_id": offer.scope_id,
        "earlier": {**_window(start, REFERENCE_DAYS, earlier, after=PRE_PROMO_DAYS),
                    "median": float(earlier_median) if earlier_median is not None else None},
        "before": {**_window(start, PRE_PROMO_DAYS, before),
                   "maximum": float(before_max) if before_max is not None else None,
                   "maximum_days": sum(point["price"] == before_max for point in before)},
        "promotion": {**_period(start, today, (today, *(point["day"] for point in history
                                                       if start <= point["day"] < today))),
                      "price": float(offer.price), "old_price": float(offer.old_price)},
    }
    if "inflated_old_price" in flags:
        evidence["reference"] = {**_window(today, REFERENCE_DAYS, recent), "maximum": float(maximum)}
    if "always_on_sale" in flags:
        evidence["frequency"] = {**_window(today, frequency_days, promo_days), "promo_days": promo_count}
    if "overstated_discount" in flags:
        evidence["discount"] = {"claimed_pct": float(claimed), "real_pct": float(real)}
    return evidence


def history_read_days(days: int | None) -> int | None:
    return None if days is None else max(days, SUMMARY_HISTORY_DAYS)


def history_window_start(today: date, days: int | None) -> date:
    """Початок вікна включно; без обмеження враховуються всі дати."""
    return date.min if days is None else date.fromordinal(max(1, today.toordinal() - days + 1))


def history_summary(history: Sequence[PricePoint], today: date) -> dict[str, Decimal | None]:
    prices = [point["price"] for point in history if _in_window(point, today, REFERENCE_DAYS)]
    latest = max(history, key=lambda point: point["day"], default=None)
    before = _pre_promo_points(history, latest["day"])[1] if latest and latest["old_price"] is not None else ()
    return {"ref_price": median(prices) if prices else None, "min_price_90d": min(prices, default=None),
            "pre_promo_min": min((point["price"] for point in before), default=None)}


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
             purchase: PurchaseStats | None = None, show_promotion_evidence: bool = False) -> Evaluation:
    recent = [point for point in history if _in_window(point, today, REFERENCE_DAYS)]
    prices = [point["price"] for point in recent]
    count = len(prices)
    usual = median(prices) if prices else None
    lowest = min(prices, default=None)
    real = (usual - offer.price) * 100 / usual if usual else None
    old = offer.old_price
    claimed = (old - offer.price) * 100 / old if old else None
    start, before = _pre_promo_points(history, today) if old else (today, ())
    pre_promo_min = min((point["price"] for point in before), default=None)
    maximum = max(prices, default=None)
    earlier_median = before_max = None

    flags = []
    if count < 14:
        flags.append("short_history")
    elif old:
        if old > maximum * Decimal("1.05"):
            flags.append("inflated_old_price")
        earlier = ()
        if before or show_promotion_evidence:
            earlier = [point for point in history if _in_window(point, start, REFERENCE_DAYS, after=PRE_PROMO_DAYS)]
            earlier_median = median(point["price"] for point in earlier) if earlier else None
            before_max = max((point["price"] for point in before), default=None)
            if before_max is not None and earlier_median is not None and before_max > earlier_median * Decimal("1.10"):
                flags.append("price_hike_before_promo")
        frequency_days = min(SALE_FREQUENCY_DAYS, count)
        promo_days = [point for point in recent if _in_window(point, today, frequency_days)]
        promo_count = sum(point["old_price"] is not None for point in promo_days)
        if promo_days and 5 * promo_count >= 3 * len(promo_days):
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
    reasons = evaluation_reasons(flags, count, usual, lowest, pre_promo_min, real, claimed, old, maximum,
                                 (today - timedelta(days=REFERENCE_DAYS), today - _DAY))
    if peer_median is not None:
        name = (chain_names or {}).get(cheaper.chain, cheaper.chain) if cheaper is not None else None
        reasons += comparison_reasons(offer, cheaper, name, peer_median, peer_saving)
    if offer.promo_until is not None:
        reasons += (f"акція до {offer.promo_until:%d.%m}",)
    evidence = None
    if show_promotion_evidence and any(flag in flags for flag in _PROMOTION_WARNINGS):
        evidence = _promotion_evidence(offer, history, today, start, recent, before, before_max, earlier,
                                       earlier_median, maximum, promo_days, promo_count, frequency_days,
                                       flags, real, claimed)
    return Evaluation(verdict, tuple(flags), reasons, score, usual, lowest, pre_promo_min, real, claimed, count,
                      evidence)


def best_offer(candidates: Iterable[tuple[Offer, Evaluation]]) -> tuple[Offer, Evaluation] | None:
    """Обирає серед пропозицій, які спостерігали в поточному скані."""
    return min((item for item in candidates if item[0].stock != "out_of_stock"),
               key=lambda item: (VERDICT_RANK[item[1].verdict], item[0].unit_price is None,
                                 item[0].unit_price if item[0].unit_price is not None else item[0].price,
                                 item[0].price), default=None)
