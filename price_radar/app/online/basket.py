"""D14/D16: чисте порівняння розподілів закупівлі; не формує замовлення.

Вхід — підготовлені факти, не історичні точки. Кількості та межі задані в
одиниці потреби (шт., кг або л), ціни — у гривнях за продажну одиницю,
платежі й підсумки — в копійках. Одна продажна одиниця містить `pack_size`.
"""

from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, fields, is_dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import islice
import json
from typing import Literal

from ..history.contract import QuantityTier

_ZERO = Decimal(0)
_ONE = Decimal(1)
_FRESH_FOR = timedelta(hours=24)
_MAX_NEEDS = 64
_MAX_OFFERS = 256
_MAX_FACTS = 4_096
_MAX_STEPS = 100_000

Unit = Literal["piece", "kg", "l"]
NeedUnit = Unit | Literal["pcs", "tsp", "tbsp", "cup", "clove", "head", "bunch"]
_NEED_UNITS = frozenset(("piece", "kg", "l", "pcs", "tsp", "tbsp", "cup", "clove", "head", "bunch"))
Mode = Literal["local", "online", "mixed"]
Channel = Literal["local", "online"]
_MODES: tuple[Mode, ...] = ("local", "online", "mixed")


@dataclass(frozen=True, slots=True)
class BasketNeed:
    item_id: str
    quantity: Decimal
    unit: NeedUnit = "piece"


@dataclass(frozen=True, slots=True, order=True)
class OrderKey:
    source: str
    seller_id: str
    order_id: str


@dataclass(frozen=True, slots=True)
class CheckoutContext:
    """Точні ключі місця отримання, способу видачі й оплати; не потрапляють у відповідь."""

    destination: str
    method: str
    payment: str


@dataclass(frozen=True, slots=True, kw_only=True)
class BasketPrice:
    price: Decimal
    unit: Unit = "piece"
    pack_size: Decimal = _ONE
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    step: Decimal | None = None


@dataclass(frozen=True, slots=True, order=True)
class QuoteLine:
    offer_id: str
    quantity: Decimal
    shipment_id: str
    revision: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class FeeRule:
    """Підтверджена фіксована і/або відсоткова комісія від суми товарів цього рівня."""

    fixed_cents: int = 0
    basis_points: int = 0

    def __post_init__(self) -> None:
        _cents(self.fixed_cents, self.basis_points)

    def charge(self, subtotal_cents: int) -> int:
        return self.fixed_cents + (subtotal_cents * self.basis_points + 5_000) // 10_000


type Fee = int | FeeRule | None


@dataclass(frozen=True, slots=True, kw_only=True)
class DeliveryRate:
    """Тариф одного відправлення. Без `quoted_lines` — підтверджене загальне правило.

    Точну котировку прив'язують до всіх рядків *замовлення*, їхніх відправлень і ревізій
    (провайдер включає в ревізію залежні від товару вагу/габарити тощо).
    Поріг перевіряється за сумою товарів до платежів: типово всього замовлення,
    або конкретного відправлення, якщо саме так визначив продавець.
    """

    checkout: CheckoutContext
    source: str
    checked_at: datetime
    valid_until: datetime
    cents: int | None
    free_from_cents: int | None = None
    free_from_scope: Literal["order", "shipment"] = "order"
    quoted_lines: tuple[QuoteLine, ...] | None = None
    quoted_fee_cents: int | None = None
    quoted_receives_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.quoted_lines is not None:
            object.__setattr__(self, "quoted_lines", tuple(sorted(self.quoted_lines)))


@dataclass(frozen=True, slots=True, kw_only=True)
class Shipment:
    id: str
    receives_at: datetime | None = None
    fee_cents: Fee = None
    rates: tuple[DeliveryRate, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class BasketOrder:
    """Спільний ключ лише для підтвердженого замовлення одного продавця.

    Для локального замовлення ціни рядків не містять видачу: її додаємо
    окремо один раз. Для плану самовивозу адаптер бере складові `sum` рядків
    та правило видачі (або `fee` для того ж складу), а не додає `fee` до `total`.
    Дорога — лише додаткові грошові витрати, не штраф за число магазинів.
    Невідомий обов'язковий платіж — None, підтверджена відсутність — 0.
    """

    key: OrderKey
    channel: Channel
    receives_at: datetime | None = None
    minimum_cents: int = 0
    fee_cents: Fee = None
    pickup_cents: int | None = 0
    free_pickup_from_cents: int | None = None
    travel_cents: int = 0
    shipments: tuple[Shipment, ...] = ()
    immediate: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class BasketOffer:
    item_id: str
    order: OrderKey
    offer_id: str
    price: BasketPrice | tuple[QuantityTier, ...]
    checked_at: datetime
    stock: Decimal | None
    shipment_id: str | None = None
    valid_from: datetime | None = None
    valid_until: datetime | None = None
    confirmed_match: bool = True
    new: bool = True
    complete: bool = True
    weighted: bool = False
    fee_cents: Fee = None
    revision: str = ""


@dataclass(frozen=True, slots=True)
class ManualDelivery:
    """Ручна *сума* всіх невідомих доставок, не тариф кожного відправлення."""

    binding: str
    cents: int
    valid_until: datetime


@dataclass(frozen=True, slots=True, kw_only=True)
class SearchLimits:
    steps: int = 20_000
    alternative_steps: int = 10_000
    max_local_orders: int = _MAX_OFFERS
    max_online_orders: int = _MAX_OFFERS


@dataclass(frozen=True, slots=True)
class BasketLine:
    item_id: str
    order: OrderKey
    offer_id: str
    shipment_id: str | None
    quantity: Decimal
    sale_quantity: Decimal
    item_cents: int
    fee_cents: int | None
    revision: str
    unit: Unit
    pack_size: Decimal
    price_per_sale: Decimal
    quantity_tier: QuantityTier | None


@dataclass(frozen=True, slots=True)
class ShipmentCost:
    id: str
    receives_at: datetime | None
    fee_cents: int | None
    delivery_cents: int | None
    rate_source: str | None
    rate_checked_at: datetime | None
    rate_valid_until: datetime | None


@dataclass(frozen=True, slots=True)
class OrderCost:
    key: OrderKey
    channel: Channel
    receives_at: datetime | None
    item_cents: int
    fee_cents: int | None
    pickup_cents: int | None
    travel_cents: int
    shipments: tuple[ShipmentCost, ...]


@dataclass(frozen=True, slots=True)
class QuantityDifference:
    item_id: str
    quantity: Decimal
    unit: NeedUnit


@dataclass(frozen=True, slots=True)
class BasketOption:
    lines: tuple[BasketLine, ...]
    orders: tuple[OrderCost, ...]
    receives_at: datetime | None
    item_cents: int
    known_fee_cents: int  # Обов'язкові відомі комісії, видача й дорога, без доставки.
    known_delivery_cents: int  # Без ручної оцінки.
    unknown_fees: bool
    unknown_deliveries: int
    total_cents: int | None
    manual_delivery_cents: int | None = None
    manual_valid_until: datetime | None = None
    manual_binding: str | None = None
    savings_vs_local_cents: int | None = None
    break_even_delivery_cents: int | None = None
    total_per_unit_cents: Decimal | None = None
    excess: tuple[QuantityDifference, ...] = ()
    extra_vs_exact_cents: int | None = None


@dataclass(frozen=True, slots=True)
class BasketModeResult:
    mode: Mode
    best: BasketOption | None
    unpriced: BasketOption | None
    alternatives: tuple[BasketOption, ...]
    missing: tuple[QuantityDifference, ...]  # Доведений брак окремих позицій, не частковий кошик.
    manual: BasketOption | None = None


@dataclass(frozen=True, slots=True)
class BasketComparison:
    modes: tuple[BasketModeResult, ...]
    cheapest: tuple[Mode, ...]  # Кілька режимів у разі рівності; пусто за неповних даних.
    estimated: bool
    search_limited: bool
    alternatives_limited: bool
    manual_applied: bool
    notice: str | None


def _instant(value: datetime | None) -> datetime | None:
    if value is not None:
        if value.utcoffset() is None:
            raise ValueError("basket_requires_timezone")
        return value.astimezone(UTC)
    return None


def _quantity(value: Decimal, unit: NeedUnit) -> None:
    if not value.is_finite() or value <= 0 or (unit == "piece" and value != value.to_integral_value()):
        raise ValueError("invalid_basket_quantity")


def _cents(*values: int | None) -> None:
    if any(value is not None and (type(value) is not int or value < 0) for value in values):
        raise ValueError("invalid_basket_cents")


def _fee(fee: Fee, subtotal: int) -> int | None:
    return fee.charge(subtotal) if isinstance(fee, FeeRule) else fee


def _validate_fee(fee: Fee) -> None:
    if not isinstance(fee, FeeRule):
        _cents(fee)


def _ceil_units(amount: Decimal, step: Decimal) -> Decimal:
    quotient, remainder = divmod(amount, step)
    return quotient + bool(remainder)


@dataclass(frozen=True, slots=True)
class _Band:
    minimum: Decimal
    maximum: Decimal
    step: Decimal
    rate: Decimal
    tier: QuantityTier | None
    charged_through: Decimal = _ZERO
    previous_charge_numerator: Decimal = _ZERO  # Ціна × вміст; поділимо на pack_size один раз.

    def subtotal_cents(self, quantity: Decimal, pack: Decimal) -> int:
        numerator = (self.previous_charge_numerator + (quantity - self.charged_through) * self.rate) * 100
        quotient, remainder = divmod(numerator, pack)
        return int(quotient) + int(remainder * 2 >= pack)

    def line(self, sale: "_Sale", quantity: Decimal) -> BasketLine:
        offer, pack = sale.offer, sale.pack
        cents = self.subtotal_cents(quantity, pack)
        return BasketLine(offer.item_id, offer.order, offer.offer_id, offer.shipment_id, quantity,
                          quantity / pack, cents, _fee(offer.fee_cents, cents), offer.revision,
                          sale.unit, pack, self.rate, self.tier)


@dataclass(frozen=True, slots=True)
class _Sale:
    offer: BasketOffer
    unit: Unit
    pack: Decimal
    bands: tuple[_Band, ...]

    def choices(self, remaining: Decimal, lower: Decimal, *, alternative: bool,
                only_full: bool = False) -> Iterator[BasketLine]:
        if alternative:
            crossing_seen = False
            for index, band in enumerate(self.bands):
                if not crossing_seen and remaining <= band.maximum:
                    crossing_seen = True
                    steps = _ceil_units(max(_ZERO, remaining - band.minimum), band.step)
                    amount = band.minimum + steps * band.step
                    if amount > remaining:
                        yield band.line(self, amount)
                elif (band.minimum > remaining and index
                      and not band.charged_through and band.rate < self.bands[index - 1].rate):
                    # Нижча ціна цілої партії, а не довільний запас заради доставки.
                    yield band.line(self, band.minimum)
        for band in reversed(self.bands):
            cap = min(remaining, band.maximum)
            start = max(lower, band.minimum)
            if cap < start:
                continue
            amount = band.minimum + ((cap - band.minimum) // band.step) * band.step
            if only_full:
                if amount == remaining:
                    yield band.line(self, amount)
                return
            while amount >= start:
                yield band.line(self, amount)
                amount -= band.step


def _sale(offer: BasketOffer, need: BasketNeed, stock: Decimal) -> _Sale | None:
    price = offer.price
    if isinstance(price, BasketPrice):
        unit, pack = price.unit, price.pack_size
        step = price.step if price.step is not None else (Decimal("0.001") if offer.weighted else pack)
        minimum = price.minimum if price.minimum is not None else step
        terms = ((minimum, price.maximum, step, price.price, None),)
        incremental = False
    else:
        if not price:
            raise ValueError("empty_basket_quantity_tiers")
        first = price[0]
        unit, pack = first.unit, first.pack_size
        if any((tier.unit, tier.pack_size, tier.mode) != (unit, pack, first.mode) for tier in price):
            raise ValueError("inconsistent_basket_quantity_tiers")
        terms = ((tier.minimum, tier.maximum, tier.step, tier.price, tier) for tier in price)
        incremental = first.mode == "incremental"
    if unit != need.unit:
        return None
    bands = _bands(terms, unit, pack, stock, incremental=incremental, weighted=offer.weighted)
    return _Sale(offer, unit, pack, bands) if bands else None


def tier_subtotal_cents(tiers: tuple[QuantityTier, ...], quantity: Decimal, unit: Unit) -> int | None:
    """Ціна рівно цієї партії без зборів; не округлюємо кількість до вигіднішої сходинки."""
    first = tiers[0]
    if first.unit != unit or quantity < first.minimum:
        return None
    terms = ((tier.minimum, tier.maximum, tier.step, tier.price, tier) for tier in tiers)
    bands = _bands(terms, unit, first.pack_size, quantity, incremental=first.mode == "incremental",
                   weighted=unit == "kg")
    return next((band.subtotal_cents(quantity, first.pack_size) for band in bands if band.maximum == quantity), None)


def _bands(terms: Iterable[tuple[Decimal, Decimal | None, Decimal, Decimal, QuantityTier | None]],
           unit: Unit, pack: Decimal, stock: Decimal, *, incremental: bool, weighted: bool) -> tuple[_Band, ...]:
    _quantity(stock, unit)
    _quantity(pack, unit)
    if weighted and unit == "piece":
        raise ValueError("weighted_basket_requires_measure")
    bands = []
    previous_max = previous_end = None
    previous_charge = _ZERO
    for minimum, maximum, step, price_per_sale, tier in terms:
        _quantity(minimum, unit)
        _quantity(step, unit)
        if maximum is not None:
            _quantity(maximum, unit)
        if (not price_per_sale.is_finite() or price_per_sale <= 0
                or (maximum is not None and maximum < minimum)
                or (not weighted and (minimum % pack or step % pack))):
            raise ValueError("invalid_basket_price")
        if previous_end is not None and (previous_max is None or minimum <= previous_max
                                         or (incremental and minimum != previous_end + step)):
            raise ValueError("invalid_basket_quantity_ranges")
        cap = min(stock, maximum) if maximum is not None else stock
        rate = price_per_sale
        charged = previous_end if incremental and previous_end is not None else _ZERO
        if cap >= minimum:
            last = minimum + ((cap - minimum) // step) * step
            bands.append(_Band(minimum, last, step, rate, tier, charged, previous_charge))
        previous_end = minimum + ((maximum - minimum) // step) * step if maximum is not None else minimum
        previous_max = maximum
        if incremental:
            previous_charge += (previous_end - charged) * rate
    return tuple(bands)


def _delivery(shipment: Shipment, checkout: CheckoutContext | None, now: datetime,
              order_lines: tuple[QuoteLine, ...] | None, order_total: int, shipment_total: int
              ) -> tuple[int | None, DeliveryRate | None]:
    if checkout is None:
        return None, None
    active = (
        rate for rate in shipment.rates
        if (rate.checkout == checkout and _instant(rate.checked_at) <= now < _instant(rate.valid_until)
            and (rate.quoted_lines is None or rate.quoted_lines == order_lines))
    )
    rate = max(active, key=lambda rate: (rate.quoted_lines is not None, _instant(rate.checked_at)), default=None)
    if rate is None:
        return None, None
    subtotal = shipment_total if rate.free_from_scope == "shipment" else order_total
    if rate.free_from_cents is not None and subtotal >= rate.free_from_cents:
        return 0, rate
    return rate.cents, rate


def _latest(dates: Iterable[datetime | None]) -> datetime | None:
    latest = None
    for date in dates:
        if date is None:
            return None
        if latest is None or date > latest:
            latest = date
    return latest


def _order_cost(order: BasketOrder, lines: list[BasketLine], checkout: CheckoutContext | None,
                now: datetime, receive_by: datetime | None) -> OrderCost | None:
    subtotal = sum(line.item_cents for line in lines)
    if subtotal < order.minimum_cents:
        return None
    receives_at = _instant(order.receives_at)
    fee = _fee(order.fee_cents, subtotal)
    if order.channel == "local":
        free = order.free_pickup_from_cents is not None and subtotal >= order.free_pickup_from_cents
        return OrderCost(order.key, "local", receives_at, subtotal, fee,
                         0 if free else order.pickup_cents, order.travel_cents, ())
    quote_lines = None
    shipped_cents = defaultdict(int)
    for line in lines:
        shipped_cents[line.shipment_id] += line.item_cents
    shipments = []
    for shipment in order.shipments:
        if shipment.id not in shipped_cents:
            continue
        shipment_total = shipped_cents[shipment.id]
        if checkout is not None and quote_lines is None and any(rate.quoted_lines is not None for rate in shipment.rates):
            quote_lines = tuple(sorted(
                QuoteLine(line.offer_id, line.quantity, line.shipment_id, line.revision) for line in lines
            ))
        cents, rate = _delivery(shipment, checkout, now, quote_lines, subtotal, shipment_total)
        arrival = _instant(rate.quoted_receives_at) if rate else None
        arrival = arrival or _instant(shipment.receives_at) or receives_at
        if ((arrival is not None and arrival < now)
                or (receive_by is not None and (arrival is None or arrival > receive_by))):
            return None
        shipment_fee = rate.quoted_fee_cents if rate and rate.quoted_fee_cents is not None else shipment.fee_cents
        shipments.append(ShipmentCost(
            shipment.id, arrival, _fee(shipment_fee, shipment_total), cents,
            rate.source if rate else None, _instant(rate.checked_at) if rate else None,
            _instant(rate.valid_until) if rate else None,
        ))
    return OrderCost(order.key, "online", _latest(shipment.receives_at for shipment in shipments),
                     subtotal, fee, 0, 0, tuple(shipments))


def _measure(lines: tuple[BasketLine, ...], orders: tuple[OrderCost, ...]) -> BasketOption:
    fees = [line.fee_cents for line in lines]
    deliveries = []
    for order in orders:
        fees.extend((order.fee_cents, order.pickup_cents, order.travel_cents))
        for shipment in order.shipments:
            fees.append(shipment.fee_cents)
            deliveries.append(shipment.delivery_cents)
    item_cents = sum(order.item_cents for order in orders)
    fees_cents = sum(value for value in fees if value is not None)
    delivery_cents = sum(value for value in deliveries if value is not None)
    unknown_fees = None in fees
    unknown_deliveries = deliveries.count(None)
    return BasketOption(
        lines, orders, _latest(order.receives_at for order in orders),
        item_cents, fees_cents, delivery_cents, unknown_fees, unknown_deliveries,
        None if unknown_fees or unknown_deliveries else item_cents + fees_cents + delivery_cents,
    )


def _json_value(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(type(value).__name__)


def _binding(option: BasketOption, needs: tuple[BasketNeed, ...], checkout: CheckoutContext,
             receive_by: datetime | None) -> str:
    # Для введених користувачем фактів час повтору форми не змінює строки або суми.
    orders = tuple(replace(order, shipments=tuple(
        replace(shipment, rate_checked_at=None) if shipment.rate_source == "user_confirmed" else shipment
        for shipment in order.shipments)) for order in option.orders)
    bound = (asdict(checkout), receive_by, tuple(asdict(need) for need in needs), tuple(asdict(line) for line in option.lines),
             tuple(asdict(order) for order in orders))
    data = json.dumps(bound, default=_json_value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "v1." + sha256(data.encode()).hexdigest()


def _can_estimate(option: BasketOption, checkout: CheckoutContext | None) -> bool:
    return checkout is not None and bool(option.unknown_deliveries) and not option.unknown_fees


def _estimated(option: BasketOption, manual: ManualDelivery, needs: tuple[BasketNeed, ...], checkout: CheckoutContext,
               receive_by: datetime | None) -> BasketOption:
    binding = _binding(option, needs, checkout, receive_by)
    if binding != manual.binding:
        return option
    return replace(option, manual_binding=binding, manual_delivery_cents=manual.cents,
                   manual_valid_until=_instant(manual.valid_until),
                   total_cents=option.item_cents + option.known_fee_cents + option.known_delivery_cents + manual.cents)


def _rank(option: BasketOption) -> tuple:
    if option.total_cents is not None:
        return (option.total_cents, option.manual_delivery_cents is not None, len(option.lines))
    return (option.unknown_fees, option.item_cents + option.known_fee_cents + option.known_delivery_cents,
            len(option.lines))


def _prepare(needs: dict[str, BasketNeed], offers: tuple[BasketOffer, ...], orders: tuple[BasketOrder, ...],
             now: datetime, receive_by: datetime | None, *, checkout: CheckoutContext | None, quote_preview: bool
             ) -> tuple[dict[OrderKey, BasketOrder], dict[str, list[_Sale]]]:
    by_order = {}
    shipments = {}
    for order in orders:
        if (not order.key.source or not order.key.seller_id or not order.key.order_id or order.key in by_order):
            raise ValueError("invalid_basket_order_identity")
        _validate_fee(order.fee_cents)
        _cents(order.minimum_cents, order.pickup_cents, order.free_pickup_from_cents, order.travel_cents)
        _instant(order.receives_at)
        if (order.channel not in ("local", "online") or (order.channel == "local" and order.shipments)
                or (order.channel == "online" and (order.immediate or order.travel_cents or order.pickup_cents != 0
                                                   or order.free_pickup_from_cents is not None))):
            raise ValueError("invalid_basket_order_channel")
        by_shipment = {}
        for shipment in order.shipments:
            if not shipment.id or shipment.id in by_shipment:
                raise ValueError("invalid_basket_shipment_identity")
            _validate_fee(shipment.fee_cents)
            _instant(shipment.receives_at)
            for rate in shipment.rates:
                _cents(rate.cents, rate.free_from_cents, rate.quoted_fee_cents)
                _instant(rate.quoted_receives_at)
                if rate.quoted_lines is None and (rate.quoted_fee_cents is not None or rate.quoted_receives_at is not None):
                    raise ValueError("invalid_basket_exact_quote")
                if rate.free_from_scope not in ("shipment", "order"):
                    raise ValueError("invalid_basket_rate_scope")
                if _instant(rate.checked_at) >= _instant(rate.valid_until):
                    raise ValueError("invalid_basket_rate_window")
            by_shipment[shipment.id] = shipment
        if len(order.shipments) > 1:
            order = replace(order, shipments=tuple(sorted(order.shipments, key=lambda shipment: shipment.id)))
        by_order[order.key] = order
        shipments[order.key] = by_shipment
    seen = set()
    sales: dict[str, list[_Sale]] = {item: [] for item in needs}
    for offer in sorted(offers, key=lambda offer: (offer.order, offer.offer_id)):
        need = needs.get(offer.item_id)
        if need is None:
            continue
        key = offer.order, offer.offer_id
        if not offer.offer_id or key in seen:
            raise ValueError("invalid_basket_offer_identity")
        seen.add(key)
        order = by_order.get(offer.order)
        if order is None:
            raise ValueError("unknown_basket_order")
        _validate_fee(offer.fee_cents)
        arrival = now if order.immediate else _instant(order.receives_at)
        quoted_arrival = False
        if order.channel == "online":
            shipment = shipments[offer.order].get(offer.shipment_id)
            if shipment is None:
                raise ValueError("unknown_basket_shipment")
            arrival = _instant(shipment.receives_at) or arrival
            quoted_arrival = quote_preview or (receive_by is not None and any(
                rate.checkout == checkout and _instant(rate.checked_at) <= now < _instant(rate.valid_until)
                and rate.quoted_receives_at is not None and now <= _instant(rate.quoted_receives_at) <= receive_by
                for rate in shipment.rates
            ))
        elif offer.shipment_id is not None:
            raise ValueError("unexpected_basket_shipment")
        checked = _instant(offer.checked_at)
        start, end = _instant(offer.valid_from), _instant(offer.valid_until)
        if (not (offer.confirmed_match and offer.new and offer.complete)
                or offer.stock is None or offer.stock == 0
                or not checked <= now < checked + _FRESH_FOR
                or (start is not None and now < start) or (end is not None and now >= end)
                or (arrival is not None and arrival < now)
                or (receive_by is not None and not quoted_arrival and (arrival is None or arrival > receive_by))):
            continue
        if sale := _sale(offer, need, offer.stock):
            sales[offer.item_id].append(sale)
    return by_order, sales


class _Budget:
    def __init__(self, steps: int) -> None:
        self.remaining = steps
        self.limited = False

    def visit(self) -> bool:
        if self.remaining == 0:
            self.limited = True
            return False
        self.remaining -= 1
        return True


def _coverage(sales: list[_Sale]) -> list[Decimal]:
    coverage = [_ZERO] * (len(sales) + 1)
    for index in range(len(sales) - 1, -1, -1):
        coverage[index] = sales[index].bands[-1].maximum + coverage[index + 1]
    return coverage


def _can_overbuy(need: BasketNeed, choices: list[_Sale]) -> bool:
    # Одна звичайна сітка, кратна потребі: після будь-якого поділу залишок
    # лежить на тій самій сітці, тож надлишок виникнути не може.
    step = choices[0].bands[0].step
    return bool(need.quantity % step) or any(
        len(sale.bands) != 1 or sale.bands[0].minimum != step or sale.bands[0].step != step for sale in choices
    )


def _allocations(needs: tuple[BasketNeed, ...], sales: dict[str, list[_Sale]], orders: dict[OrderKey, BasketOrder],
                 limits: SearchLimits, budget: _Budget, *, alternatives: bool
                 ) -> Iterator[tuple[tuple[BasketLine, ...], tuple[QuantityDifference, ...]]]:
    positions = [(need, sales[need.item_id], _coverage(sales[need.item_id])) for need in needs]
    if any(coverage[0] < need.quantity for need, _, coverage in positions):
        return
    if alternatives and not any(_can_overbuy(need, choices) for need, choices, _ in positions):
        return
    lines: list[BasketLine] = []
    excess: list[QuantityDifference] = []
    order_counts: dict[Channel, int] = {"local": 0, "online": 0}
    maxima = {"local": limits.max_local_orders, "online": limits.max_online_orders}
    used_orders: dict[OrderKey, int] = {}

    def position(index: int) -> Iterator[tuple[tuple[BasketLine, ...], tuple[QuantityDifference, ...]]]:
        if index == len(positions):
            if not alternatives or excess:
                yield tuple(lines), tuple(excess)
            return
        need, choices, coverage = positions[index]

        def allocate(start: int, remaining: Decimal) -> Iterator[
            tuple[tuple[BasketLine, ...], tuple[QuantityDifference, ...]]
        ]:
            if remaining <= 0:
                if remaining < 0:
                    excess.append(QuantityDifference(need.item_id, -remaining, need.unit))
                yield from position(index + 1)
                if remaining < 0:
                    excess.pop()
                return
            for i in range(start, len(choices)):
                if coverage[i] < remaining:
                    break
                sale = choices[i]
                key = sale.offer.order
                channel = orders[key].channel
                old = used_orders.get(key, 0)
                if old == 0 and order_counts[channel] == maxima[channel]:
                    continue
                for line in sale.choices(remaining, remaining - coverage[i + 1],
                                         alternative=alternatives, only_full=(i + 1 == len(choices))):
                    if not budget.visit():
                        return
                    if old == 0:
                        order_counts[channel] += 1
                    used_orders[key] = old + 1
                    lines.append(line)
                    yield from allocate(i + 1, remaining - line.quantity)
                    lines.pop()
                    if old:
                        used_orders[key] = old
                    else:
                        del used_orders[key]
                        order_counts[channel] -= 1
                    if budget.limited:
                        return

        yield from allocate(0, need.quantity)

    yield from position(0)


@dataclass(slots=True)
class _Options:
    best: BasketOption | None = None
    unpriced: BasketOption | None = None
    manual: BasketOption | None = None

    def add(self, option: BasketOption) -> None:
        if option.total_cents is None:
            if self.unpriced is None or _rank(option) < _rank(self.unpriced):
                self.unpriced = option
        elif self.best is None or _rank(option) < _rank(self.best):
            self.best = option
        if option.manual_delivery_cents is not None:
            self.manual = option


def _missing(needs: tuple[BasketNeed, ...], sales: dict[str, list[_Sale]], orders: dict[OrderKey, BasketOrder],
             mode: Mode, limits: SearchLimits) -> tuple[QuantityDifference, ...]:
    missing = []
    for need in needs:
        coverage = _ZERO
        for sale in sales[need.item_id]:
            channel = orders[sale.offer.order].channel
            if mode != "mixed" and channel != mode:
                continue
            if (limits.max_local_orders if channel == "local" else limits.max_online_orders) == 0:
                continue
            for band in reversed(sale.bands):
                cap = min(need.quantity, band.maximum)
                if cap >= band.minimum:
                    coverage += band.minimum + ((cap - band.minimum) // band.step) * band.step
                    break
            if coverage >= need.quantity:
                break
        if coverage < need.quantity:
            missing.append(QuantityDifference(need.item_id, need.quantity - coverage, need.unit))
    return tuple(missing)


def _bounded[T](items: Iterable[T], limit: int) -> tuple[T, ...]:
    values = tuple(islice(items, limit + 1))
    if len(values) > limit:
        raise ValueError("basket_size_limit")
    return values


def compare_basket(needs: Iterable[BasketNeed], offers: Iterable[BasketOffer], orders: Iterable[BasketOrder], *,
                   now: datetime, checkout: CheckoutContext | None = None, receive_by: datetime | None = None,
                   manual_delivery: ManualDelivery | None = None, limits: SearchLimits = SearchLimits(),
                   quote_candidate: Callable[[OrderKey, tuple[BasketLine, ...]], None] | None = None
                   ) -> BasketComparison:
    """Порівняти підтверджені точні розподіли; надлишки можна лише переглянути окремо.

    `receive_by` включно, `valid_until` виключно. При невідомій даті варіант
    без дедлайну можна показати, але не можна вважати таким, що вкладається.
    Вичерпання перебору не є доказом відсутності варіанта або глобального мінімуму.
    """
    needs, offers, orders = _bounded(needs, _MAX_NEEDS), _bounded(offers, _MAX_OFFERS), _bounded(orders, _MAX_OFFERS)
    if not needs:
        return BasketComparison(tuple(BasketModeResult(mode, None, None, (), ()) for mode in _MODES),
                                (), False, False, False, False, None)
    facts = sum(len(offer.price) for offer in offers if isinstance(offer.price, tuple))
    facts += sum(1 + len(shipment.rates) for order in orders for shipment in order.shipments)
    if facts > _MAX_FACTS:
        raise ValueError("basket_size_limit")
    if (not 0 < limits.steps <= _MAX_STEPS or not 0 < limits.alternative_steps <= _MAX_STEPS
            or not 0 <= limits.max_local_orders <= _MAX_OFFERS
            or not 0 <= limits.max_online_orders <= _MAX_OFFERS):
        raise ValueError("invalid_basket_search_limits")
    now, receive_by = _instant(now), _instant(receive_by)
    if checkout is not None and not (checkout.destination and checkout.method and checkout.payment):
        raise ValueError("invalid_basket_checkout")
    by_need = {}
    for need in needs:
        if not need.item_id or need.item_id in by_need or need.unit not in _NEED_UNITS:
            raise ValueError("invalid_basket_need")
        _quantity(need.quantity, need.unit)
        by_need[need.item_id] = need
    if manual_delivery is not None:
        _cents(manual_delivery.cents)
        if now >= _instant(manual_delivery.valid_until):
            manual_delivery = None
    by_order, sales = _prepare(by_need, offers, orders, now, receive_by, checkout=checkout,
                               quote_preview=quote_candidate is not None)
    # Канонічний порядок потрібен і для повторюваного перебору, і для прив'язки оцінки.
    needs = tuple(sorted(needs, key=lambda need: need.item_id))

    def search(budget: _Budget, *, alternatives: bool) -> dict[Mode, _Options]:
        result = {mode: _Options() for mode in _MODES}
        for lines, excess in _allocations(needs, sales, by_order, limits, budget, alternatives=alternatives):
            groups = defaultdict(list)
            for line in lines:
                groups[line.order].append(line)
            costs = []
            if checkout is not None and quote_candidate is not None:
                for key, group in groups.items():
                    if by_order[key].channel == "online":
                        quote_candidate(key, tuple(group))
            for key in sorted(groups):
                cost = _order_cost(by_order[key], groups[key], checkout, now, receive_by)
                if cost is None:
                    break
                costs.append(cost)
            else:
                channels = {cost.channel for cost in costs}
                mode = "mixed" if len(channels) == 2 else next(iter(channels))
                option = _measure(lines, tuple(costs))
                if excess:
                    option = replace(option, excess=excess)
                if manual_delivery is not None and _can_estimate(option, checkout):
                    option = _estimated(option, manual_delivery, needs, checkout, receive_by)
                result[mode].add(option)
        return result

    exact_budget, extra_budget = _Budget(limits.steps), _Budget(limits.alternative_steps)
    exact = search(exact_budget, alternatives=False)
    extra = search(extra_budget, alternatives=True)
    local = exact["local"].best
    priced = [(mode, options.best) for mode, options in exact.items() if options.best is not None]
    anchor = min((option for _, option in priced), key=_rank, default=None)
    cheapest = ()
    if priced and not any(options.unpriced is not None for options in exact.values()):
        lowest = min(option.total_cents for _, option in priced)
        cheapest = tuple(mode for mode, option in priced if option.total_cents == lowest)

    def finish(option: BasketOption | None, baseline: BasketOption | None = None) -> BasketOption | None:
        if option is None:
            return None
        total = option.total_cents
        savings = local.total_cents - total if not option.excess and local is not None and total is not None else None
        extra_cost = total - baseline.total_cents if baseline is not None and total is not None else None
        can_estimate = _can_estimate(option, checkout)
        binding = option.manual_binding
        if can_estimate and binding is None:
            binding = _binding(option, needs, checkout, receive_by)
        break_even = None
        if not option.excess and local is not None and not option.unknown_fees and option.unknown_deliveries:
            break_even = local.total_cents - option.item_cents - option.known_fee_cents - option.known_delivery_cents
        per_unit = None
        if total is not None and len(needs) == 1:
            amount = needs[0].quantity + (option.excess[0].quantity if option.excess else _ZERO)
            per_unit = Decimal(total) / amount
        return replace(option, savings_vs_local_cents=savings, break_even_delivery_cents=break_even,
                       total_per_unit_cents=per_unit, manual_binding=binding, extra_vs_exact_cents=extra_cost)

    results = []
    for mode, options in exact.items():
        alternative = extra[mode]
        others = [alternative.best, alternative.unpriced]
        if alternative.manual is not None and alternative.manual is not alternative.best:
            others.append(alternative.manual)
        results.append(BasketModeResult(
            mode, finish(options.best), finish(options.unpriced),
            tuple(finish(option, options.best or anchor) for option in others if option is not None),
            _missing(needs, sales, by_order, mode, limits) if options.best is None and options.unpriced is None else (),
            finish(options.manual) if options.manual is not options.best else None,
        ))
    estimated = any(mode in cheapest and option.manual_delivery_cents is not None for mode, option in priced)
    applied = any(options.manual is not None for result in (exact, extra) for options in result.values())
    return BasketComparison(tuple(results), cheapest, estimated, exact_budget.limited, extra_budget.limited, applied,
                            "Найдешевше з перевірених" if exact_budget.limited and priced else None)


def _payload(value):
    if is_dataclass(value):
        return {field.name: _payload(getattr(value, field.name)) for field in fields(value) if field.name != "revision"}
    if isinstance(value, tuple):
        return [_payload(item) for item in value]
    if isinstance(value, (Decimal, datetime)):
        return _json_value(value)
    return value


def basket_payload(result: BasketComparison) -> dict:
    """Проста JSON-проєкція: суми в копійках, точні кількості десятковими рядками."""
    payload = _payload(result)
    for mode in payload["modes"]:
        for option in (mode["best"], mode["unpriced"], mode["manual"], *mode["alternatives"]):
            if option is None:
                continue
            option["estimated"] = option["manual_delivery_cents"] is not None
            limit = option["break_even_delivery_cents"]
            if limit is None:
                continue
            if limit > 0:
                hryvnia = format(Decimal(limit) / 100, "f").replace(".", ",")
                text = f"Онлайн дешевше, якщо доставка менша за {hryvnia} грн"
                if mode["mode"] == "mixed":
                    text = f"Разом дешевше, якщо доставка менша за {hryvnia} грн"
            elif limit == 0:
                text = "Лише безкоштовна доставка дає рівність"
            else:
                text = "Навіть безкоштовна доставка не дає економії"
            option["break_even_notice"] = text
    return payload
