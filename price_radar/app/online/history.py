"""Проєкція власної ціни однієї пропозиції D15 на однакову кількість."""

from collections.abc import AsyncIterator, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from asyncpg import Connection

from ..analysis import Evaluation, PricePoint
from ..history.contract import QuantityTier
from ..history.reader import iter_scope
from ..quantity_offers import Unit
from .basket import tier_subtotal_cents


@dataclass(frozen=True, slots=True)
class OnlineHistory:
    product_key: str
    as_of: date
    title: str
    url: str | None
    image: str | None
    quantity: Decimal
    unit: Unit
    state: str
    reason: str | None
    current_price: Decimal | None
    evaluation: Evaluation | None
    points: AsyncIterator[PricePoint]


def decode_tiers(terms: Iterable[Mapping]) -> tuple[QuantityTier, ...]:
    return tuple(QuantityTier(
        minimum=Decimal(term["minimum"]), maximum=None if term["maximum"] is None else Decimal(term["maximum"]),
        step=Decimal(term["step"]), unit=term["unit"], pack_size=Decimal(term["pack_size"]),
        price=Decimal(term["price"]), mode=term["mode"],
    ) for term in terms)


def merchandise_price(base: Decimal, terms: list[dict], quantity: Decimal, unit: Unit) -> Decimal | None:
    # Без записаних умов підтверджено лише одну одиницю продажу, не оптову ціну.
    if not terms:
        return base if unit == "piece" and quantity == 1 else None
    try:
        cents = tier_subtotal_cents(decode_tiers(terms), quantity, unit)
    except ValueError:
        # Несумісне фасування/некоректна сходинка не дають порівнянної точки.
        return None
    return Decimal(cents).scaleb(-2) if cents is not None else None


async def quantity_points(conn: Connection, product_key: str, today: date, days: int | None, *,
                          now: datetime, quantity: Decimal, unit: Unit) -> AsyncIterator[PricePoint]:
    async for point in iter_scope(conn, (product_key, "*"), today, days, retention_day=today,
                                  public_as_of=now, include_facts=True, price_class="catalog"):
        if (price := merchandise_price(point["price"], point["quantity_terms"], quantity, unit)) is not None:
            yield {"day": point["day"], "price": price, "old_price": None}


async def no_points() -> AsyncIterator[PricePoint]:
    for point in ():
        yield point
