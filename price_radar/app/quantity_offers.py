"""Публічна умова покупки; не джерело ціни або рішення для підбору."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .providers.base import Offer

_FRESH_FOR = timedelta(hours=24)
Unit = Literal["piece", "kg"]


@dataclass(frozen=True, slots=True)
class QuantityTerm:
    # two_plus_one означає рівно дві оплачені та одну безплатну одиницю цього ж SKU.
    kind: Literal["threshold", "two_plus_one"]
    unit: Unit
    until: datetime
    threshold: Decimal | None = None
    max_bundles: int | None = None  # None: підтверджено один комплект, повтори невідомі.

    def __post_init__(self) -> None:
        if self.until.utcoffset() is None:
            raise ValueError("quantity_term_requires_timezone")
        if self.kind == "threshold" and self.unit in ("piece", "kg") and self.max_bundles is None:
            value = self.threshold
            if value is not None and value.is_finite() and value > 0 and (
                self.unit == "kg" or value == value.to_integral_value()
            ):
                return
        if self.kind == "two_plus_one" and self.unit == "piece" and self.threshold is None and (
            self.max_bundles is None or type(self.max_bundles) is int and self.max_bundles > 0
        ):
            return
        raise ValueError("invalid_quantity_term")


@dataclass(frozen=True, slots=True)
class PublicQuantityOffer:
    text: str
    terms: tuple[QuantityTerm, ...] = ()

    def to_record(self) -> dict:
        return {"text": self.text, "terms": [
            {"kind": term.kind, "unit": term.unit, "until": term.until.isoformat(),
             "threshold": str(term.threshold) if term.threshold is not None else None,
             "max_bundles": term.max_bundles}
            for term in self.terms
        ]}

    @classmethod
    def from_record(cls, value: dict | None) -> PublicQuantityOffer | None:
        if value is None:
            return None
        return cls(value["text"], tuple(
            QuantityTerm(term["kind"], term["unit"], datetime.fromisoformat(term["until"]),
                         Decimal(term["threshold"]) if term["threshold"] is not None else None, term["max_bundles"])
            for term in value["terms"]
        ))


@dataclass(slots=True)
class _Selection:
    title: str
    quantity: Decimal
    available: Decimal | None
    confirmed: bool
    until: datetime


class PlanQuantityExplanations:
    def __init__(self, now: datetime) -> None:
        self._now = now
        self._selected: dict[tuple[str, str, str, QuantityTerm | None], _Selection] = {}

    def include(self, offer: Offer, quantity: Decimal) -> None:
        condition = offer.public_quantity
        if condition is None:
            return
        unit: Unit = "kg" if offer.weighted else "piece"
        confirmed = offer.stock in ("in_stock", "running_out") and offer.seen_at <= self._now
        for term in dict.fromkeys(condition.terms) if condition.terms else (None,):
            until = offer.seen_at + _FRESH_FOR
            if term is not None:
                until = min(until, term.until)
            key = (offer.product_key, unit, condition.text, term)
            if (group := self._selected.get(key)) is None:
                self._selected[key] = _Selection(offer.title, quantity, offer.stock_qty, confirmed, until)
            else:
                group.quantity += quantity
                if offer.stock_qty is not None:
                    group.available = (min(group.available, offer.stock_qty)
                                       if group.available is not None else offer.stock_qty)
                group.confirmed &= confirmed
                group.until = min(group.until, until)

    def rows(self) -> list[dict]:
        result = []
        references: set[tuple[str, str]] = set()
        for (product_key, unit, text, term), group in self._selected.items():
            row = {"product_key": product_key, "title": group.title, "text": text}
            if (term is None or unit != term.unit or not group.confirmed or group.until <= self._now
                or (unit == "piece" and group.quantity != group.quantity.to_integral_value())
                or (group.available is not None and group.quantity > group.available)):
                if (product_key, text) not in references:
                    result.append(dict(row, kind="reference"))
                    references.add((product_key, text))
                continue
            row.update(kind=term.kind, unit=unit, selected=float(group.quantity), expires_at=group.until.isoformat())
            if term.kind == "threshold":
                row.update(threshold=float(term.threshold), reached=group.quantity >= term.threshold,
                           extra_price_unknown=group.quantity > term.threshold)
            else:
                possible = int(group.quantity) // 3
                bundles = min(possible, term.max_bundles if term.max_bundles is not None else 1)
                row.update(bundles=bundles, remaining=int(group.quantity) - bundles * 3,
                           repeat_unknown=term.max_bundles is None and possible > 1)
            result.append(row)
        return result


def visible_quantity_explanations(payload: dict, enabled: bool, now: datetime) -> None:
    """Фільтрує лише новостворену або щойно прочитану копію, не знімок у БД."""
    for store in payload["stores"]:
        if not (rows := store.pop("quantity_explanations", None)) or not enabled:
            continue
        visible = []
        references: set[tuple[str, str]] = set()
        for row in rows:
            expires = row.pop("expires_at", None)
            if expires is not None and datetime.fromisoformat(expires) <= now:
                row = {"product_key": row["product_key"], "title": row["title"], "text": row["text"],
                       "kind": "reference"}
            if row["kind"] == "reference":
                key = (row["product_key"], row["text"])
                if key in references:
                    continue
                references.add(key)
            visible.append(row)
        store["quantity_explanations"] = visible
