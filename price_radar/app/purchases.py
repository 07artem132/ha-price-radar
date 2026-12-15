"""Зіставлення та статистика покупок незалежно від джерел стеження."""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from typing import TypedDict

from .needs import NeedQuery

LEARNING_DAYS = 90
HABIT_DAYS = 180
_PACK = re.compile(r"(?<!\w)(?:\d+\s*[xх×]\s*)?\d+(?:[.,]\d+)?\s*(?:(?:кг|гр?|мл|л|шт)\b|%)", re.I)


def purchase_name(title: str) -> NeedQuery:
    return NeedQuery(_PACK.sub(" ", title).strip(" .,/–—-"))


def title_key(title: str) -> str:
    return NeedQuery(title).normalized


@dataclass(frozen=True, slots=True)
class Purchase:
    title: str
    title_norm: str
    title_key: str
    day: date
    price: Decimal
    product_key: str | None


class PurchaseStats(TypedDict):
    count: int
    average_interval_days: Decimal | None
    days_since_last: int
    average_price: Decimal


def purchase_stats(rows: Sequence[Purchase], today: date) -> PurchaseStats | None:
    if not rows:
        return None
    days = {row.day for row in rows}
    last = max(days)
    return {"count": len(rows),
            "average_interval_days": Decimal((last - min(days)).days) / (len(days) - 1) if len(days) > 1 else None,
            "days_since_last": (today - last).days,
            "average_price": sum(row.price for row in rows) / len(rows)}


def regular_interval(stats: PurchaseStats | None) -> int | None:
    if stats is None or stats["average_interval_days"] is None:
        return None
    interval = stats["average_interval_days"]
    if interval <= LEARNING_DAYS and stats["days_since_last"] <= LEARNING_DAYS:
        return round(interval)
    return None


class Habit:
    def __init__(self, purchases: Sequence[Purchase], today: date) -> None:
        self._titles = {item.title_key for item in purchases if item.day >= today - timedelta(days=HABIT_DAYS)}

    def matches(self, title: str, brand: str | None) -> bool:
        if not self._titles:
            return False
        if purchase_name(title).normalized in self._titles:
            return True
        key = title_key(brand) if brand else ""
        return bool(key) and any(f" {key} " in f" {title} " for title in self._titles)
