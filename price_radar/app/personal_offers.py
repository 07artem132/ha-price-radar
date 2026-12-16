"""Персональні умови, незалежні від публічної ціни й оцінки."""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

OfferKind = Literal["card", "personal", "coupon"]
PERSONAL_AGE = timedelta(days=2)


@dataclass(frozen=True, slots=True)
class PersonalOffer:
    kind: OfferKind
    price: Decimal | None
    auto_applied: bool
    conditions: str | None = None
    valid_until: datetime | None = None
    store_id: str | None = None


@dataclass(slots=True)
class PersonalOffers:
    cutoff: datetime
    connected: frozenset[str]
    rows: dict[str, list[PersonalOffer]]
    account_expiry: dict[str, datetime] = field(default_factory=dict)

    def for_offer(self, product_key: str, store_id: str, seen_at: datetime,
                  card_price: Decimal | None) -> tuple[PersonalOffer, ...]:
        rows = tuple(row for row in self.rows.get(product_key, ()) if row.store_id in (None, store_id))
        chain = product_key.partition(":")[0]
        if (card_price is not None and seen_at >= self.cutoff and chain in self.connected
                and not any(row.kind == "card" for row in rows)):
            return (PersonalOffer("card", card_price, True, "з карткою", self.account_expiry.get(chain)), *rows)
        return rows
