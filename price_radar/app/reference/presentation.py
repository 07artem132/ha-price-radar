"""Спільні підписи та підбір довідки; сюди не надходять власні ціни."""

from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from statistics import median
from typing import NamedTuple, NotRequired, TypedDict


class ReferencePointView(TypedDict):
    day: date | str
    price: Decimal | float | str


class ReferenceSeries(TypedDict):
    source: str
    chain: str
    region: str | None
    source_scope: str
    price_kind: str
    points: Sequence[ReferencePointView]
    source_url: NotRequired[str | None]
    via_match: NotRequired[bool]


class ReferenceSummary(TypedDict):
    source: str
    chain: str
    region: str | None
    source_scope: str
    price_kind: str
    median_90d: Decimal
    days: int


class ChartReference(NamedTuple):
    label: str
    series: ReferenceSeries
    points: list[tuple[date, Decimal]]


_SOURCE_NAMES = {"minfin": "Minfin", "pereplata": "Pereplata"}
_SOURCE_PRIORITY = {"minfin": 0, "pereplata": 1}
_CHAIN_NAMES = {"metro": "METRO", "silpo": "Сільпо", "atb": "АТБ", "auchan": "Auchan",
                "megamarket": "Megamarket", "novus": "Novus", "varus": "Varus"}
_PRICE_KINDS = {"retail": "роздріб", "wholesale": "гурт", "promo": "акційна ціна",
                "regular": "звичайна ціна", "card": "ціна з карткою",
                "loyalty": "ціна за програмою лояльності"}


def _source_name(source: str) -> str:
    return _SOURCE_NAMES.get(source, source)


def _names(series: ReferenceSeries, chain_names: Mapping[str, str] | None) -> tuple[str, str]:
    chain = series["chain"]
    chain_label = chain_names.get(chain) if chain_names is not None else None
    return _source_name(series["source"]), chain_label or _CHAIN_NAMES.get(chain, chain)


def _description(series: ReferenceSeries) -> str:
    region, scope = series["region"], series["source_scope"]
    if scope.startswith(("branch:", "store:")):
        branch = scope.split(":", 1)[1]
        territory = f"{region}, філія {branch}" if region else f"філія {branch} (місто невідоме)"
    elif scope == "unknown":
        territory = f"{region}, магазин джерела невідомий" if region else "магазин джерела невідомий"
    else:
        territory = region or scope
    kind = series["price_kind"]
    return f"{territory}; {_PRICE_KINDS.get(kind, 'вид ціни невідомий' if kind == 'unknown' else kind)}"


def _points(series: ReferenceSeries, start: date, end: date) -> list[tuple[date, Decimal]]:
    result = []
    for point in series["points"]:
        raw = point["day"]
        day = date.fromisoformat(raw) if isinstance(raw, str) else raw
        if start <= day <= end:
            amount = point["price"]
            result.append((day, amount if isinstance(amount, Decimal) else Decimal(str(amount))))
    return result


def summarize_reference(
    series: Sequence[ReferenceSeries], *, chain: str, today: date,
    chain_names: Mapping[str, str] | None = None,
) -> tuple[ReferenceSummary, str] | None:
    start = date.fromordinal(max(1, today.toordinal() - 90))
    if today == date.min:
        return None
    end = today - timedelta(days=1)
    best = None
    days = 13
    for row in series:
        if row["chain"] != chain:
            continue
        prices = dict(_points(row, start, end))
        if len(prices) > days:
            best = row, prices
            days = len(prices)
    if best is None:
        return None
    row, prices = best
    usual = median(prices.values())
    source_name, chain_name = _names(row, chain_names)
    return ({"source": row["source"], "chain": chain, "region": row["region"],
             "source_scope": row["source_scope"], "price_kind": row["price_kind"],
             "median_90d": usual, "days": days},
            f"Довідково: за даними {source_name} звична ціна в {chain_name} — {usual:.2f} ₴ ({_description(row)})")


def chart_reference(
    series: Sequence[ReferenceSeries], *, chain: str | None, start: date, end: date,
    chain_names: Mapping[str, str] | None = None,
) -> list[ChartReference]:
    if not series:
        return []
    ordered = sorted(series, key=lambda row: (row["chain"] != chain, _SOURCE_PRIORITY.get(row["source"], 2)))
    selected = []
    for row in ordered:
        if points := _points(row, start, end):
            source_name, chain_name = _names(row, chain_names)
            points.sort()
            selected.append(ChartReference(f"{source_name} · {chain_name} (довідково)", row, points))
            if len(selected) == 2:
                break
    labels = Counter(item.label for item in selected)
    refined = [item._replace(label=f"{item.label} — {_description(item.series)}") if labels[item.label] > 1 else item
               for item in selected]
    if len(refined) == 2 and refined[0].label == refined[1].label:
        return [item._replace(label=f"{item.label} [{item.series['source']} / {item.series['source_scope']} / "
                                    f"{item.series['price_kind']}]") for item in refined]
    return refined
