"""Пояснення оцінок і структурований текст вигідної пропозиції."""

from collections.abc import Collection
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING

from .personal_offers import PersonalOffer
from .providers.base import Offer, Store
from .purchases import PurchaseStats, regular_interval

if TYPE_CHECKING:
    from .analysis import Evaluation


def deal_id(offer: Offer) -> str:
    return f"{offer.product_key}@{offer.scope_id}@{offer.price:.2f}"


def _money(value: Decimal) -> str:
    return f"{value:.2f} ₴"


def _percentage(value: Decimal) -> str:
    displayed = f"{abs(value):.1f}".removesuffix(".0")
    sign = "−" if value > 0 else "+" if value < 0 else ""
    return f"{sign}{displayed}%"


def evaluation_reasons(flags: Collection[str], days: int, usual: Decimal | None, lowest: Decimal | None,
                       before: Decimal | None, real: Decimal | None, claimed: Decimal | None,
                       old: Decimal | None, maximum: Decimal | None, bounds: tuple[date, date]) -> tuple[str, ...]:
    reasons = []
    if "short_history" in flags:
        reasons.append(f"мало історії: {days} із 14 потрібних днів спостережень")
    if usual is not None:
        reasons.append(f"звична ціна {_money(usual)} — медіана власної історії за 90 днів")
    if claimed is None and real is not None and real > 0:
        reasons.append("падіння ціни без акції")
    if "inflated_old_price" in flags:
        first, last = bounds
        reasons.append(f"{_money(old)} не спостерігали (макс. {_money(maximum)}; {days} з {(last - first).days + 1} днів)"
                       f" за {first:%d.%m.%Y}–{last:%d.%m.%Y}")
    if "price_hike_before_promo" in flags:
        reasons.append("перед акцією спостерігали ціну вищу за звичну в ранньому вікні")
    if "always_on_sale" in flags:
        reasons.append("вічна акція: перекреслена ціна щонайменше в 60% нещодавніх спостережень")
    if "overstated_discount" in flags:
        reasons.append(f"заявлено {_percentage(claimed)}, реально {_percentage(real)}")
    if "lowest_90d" in flags:
        reasons.append(f"не вище попереднього мінімуму за 90 днів ({_money(lowest)})")
    if before is not None:
        reasons.append(f"мінімум за 30 днів до акції: {_money(before)} (довідково)")
    return tuple(reasons)


def comparison_reasons(offer: Offer, cheaper: Offer | None, name: str | None,
                       typical: Decimal, saving: Decimal | None) -> tuple[str, ...]:
    unit = {"kg": "кг", "l": "л", "pcs": "шт"}[offer.unit_price_unit]
    if cheaper is not None:
        difference = (offer.unit_price - cheaper.unit_price) * 100 / offer.unit_price
        return (f"у {name} дешевше: {_money(cheaper.unit_price)}/{unit} проти "
                f"{_money(offer.unit_price)}/{unit} ({_percentage(difference)})",)
    change = f" ({_percentage(saving)})" if saving is not None else ""
    return (f"у вибраних магазинах немає суттєво дешевшої пропозиції; "
            f"{_money(offer.unit_price)}/{unit} проти медіани {_money(typical)}/{unit}{change}",)


def personal_message_parts(offers: tuple[PersonalOffer, ...]) -> list[dict[str, str]]:
    parts = []
    for offer in offers:
        description = " ".join(part for part in (_money(offer.price) if offer.price is not None else None,
                                                 offer.conditions) if part)
        parts.append({"style": "plain", "text": f"\nДля вас: {description}"})
    return parts


def messages(offer: Offer, evaluation: "Evaluation", store: Store, *, chain_name: str,
             distance_km: float, purchase: PurchaseStats | None = None) -> tuple[str, list[dict[str, str]]]:
    place = store.name if chain_name.casefold() in store.name.casefold() else f"{chain_name}, {store.name}"
    parts = [
        {"style": "bold", "text": f"{offer.title} — онлайн-ціна {_money(offer.price)}"},
        *personal_message_parts(offer.personal),
        {"style": "plain", "text": f"\n{place}, {store.address} ({distance_km:.2f} км)"},
    ]
    if evaluation.real_pct is not None:
        parts.append({"style": "bold", "text": f"\nреально {_percentage(evaluation.real_pct)} "
                      f"від звичної {_money(evaluation.ref_price)}"})
    if evaluation.claimed_pct is not None:
        claimed = f"заявлено {_percentage(evaluation.claimed_pct)}"
        text = f" ({claimed})" if evaluation.real_pct is not None else f"\n{claimed}"
        parts.append({"style": "plain", "text": text})
    if evaluation.reasons:
        parts.append({"style": "plain", "text": "\n" + "; ".join(evaluation.reasons)})
    if (interval := regular_interval(purchase)) is not None:
        text = f"\nкупуєш раз на ~{interval} днів"
        if evaluation.verdict == "great":
            text += " — варто взяти про запас"
        parts.append({"style": "plain", "text": text})
    if offer.url:
        parts.extend(({"style": "plain", "text": "\n"}, {"style": "link", "text": offer.url, "href": offer.url}))
    return "".join(part["text"] for part in parts), parts
