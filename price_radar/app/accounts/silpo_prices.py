"""Зіставлення персональних і публічних цін Сільпо з MCP."""

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Literal, Protocol
from urllib.parse import quote

from ..clock import KYIV
from ..normalize import normalize
from ..personal_offers import OfferKind, PersonalOffer
from ..providers.base import Offer, ProviderError, Stock, Store
from .adapters import AccountFailure
from .budget import BudgetExhausted

_LOGGER = logging.getLogger(__name__)
_SEARCH = "silpo_find_products_batch"
_REQUIRED = frozenset({"branchId", "deliveryType", "timeslotStart", "timeslotEnd", "products"})
_FALLBACK_ERRORS = frozenset({"blocked", "paused", "format_changed", "unavailable"})
_CENT = Decimal("0.01")
_PRICE_LIMIT = Decimal("100000000")  # numeric(10,2)


class _PriceMcp(Protocol):
    async def call_tool(self, name: str, arguments: dict, *, required: frozenset[str] = frozenset()) -> object: ...


@dataclass(frozen=True, slots=True)
class PriceOverlay:
    offer: Offer | None
    personal: PersonalOffer | None = None
    divergence: bool = False
    from_mcp: bool = False
    source: Literal["mcp"] | None = None


def _price(value: object) -> Decimal | None:
    if type(value) not in (int, float):
        return None
    amount = Decimal(str(value))
    if not amount.is_finite() or not 0 < amount < _PRICE_LIMIT:
        return None
    amount = amount.quantize(_CENT)
    return amount if 0 < amount < _PRICE_LIMIT else None


def _text(value: object) -> str | None:
    return value.strip() or None if isinstance(value, str) else None


def _timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        timestamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return timestamp if timestamp.tzinfo is not None else None


def parse_personal_prices(payload: object, tracked: set[str], kind: OfferKind) -> list[tuple[str, PersonalOffer]]:
    if not isinstance(payload, dict) or not isinstance(items := payload.get("items"), list):
        raise AccountFailure("format_changed")
    offers: dict[str, PersonalOffer] = {}
    for item in items:
        if not isinstance(item, dict) or type(article := item.get("lagerId")) not in (int, str):
            continue
        product_id = str(article)
        if product_id not in tracked:
            continue
        price, conditions = _price(item.get("price")), _text(item.get("conditions"))
        if conditions is None and (percent := _price(item.get("discountPercent"))) is not None and percent <= 100:
            conditions = f"−{percent.normalize():f} %"
        if price is None and conditions is None:
            continue
        until = _timestamp(item.get("validUntil"))
        if item.get("validUntil") is not None and until is None:
            raise AccountFailure("format_changed")
        auto_applied = kind == "personal" and item.get("active") is True and price is not None
        offer = PersonalOffer(kind, price, auto_applied, conditions, until)
        if product_id in offers and offers[product_id] != offer:
            raise AccountFailure("format_changed")
        offers[product_id] = offer
    return list(offers.items())


def _search_arguments(branch_id: str, product_id: str, now: datetime) -> dict:
    start = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    return {
        "branchId": branch_id, "deliveryType": "SelfPickup", "products": [product_id],
        "timeslotStart": start.isoformat(), "timeslotEnd": (start + timedelta(hours=1)).isoformat(),
    }


def _matching_item(result: object, branch_id: str, product_id: str) -> dict | None:
    if not isinstance(result, dict) or not isinstance(queries := result.get("queries"), list):
        return None
    match = None
    for query in queries:
        if (not isinstance(query, dict) or query.get("query") != product_id
                or not isinstance(rows := query.get("products"), list)):
            continue
        for row in rows:
            if (isinstance(row, dict) and row.get("branchId") == branch_id
                    and type(article := row.get("externalProductId")) is int and str(article) == product_id):
                if match is not None:  # Дві ціни для одного артикулу й магазину — неоднозначна відповідь.
                    return None
                match = row
    return match


async def overlay_price(
    mcp: _PriceMcp, store: Store, product_key: str, provider_offer: Offer | None,
    provider_error: ProviderError | None, now: datetime, *, product_title: str | None = None,
    product_url: str | None = None,
) -> PriceOverlay:
    """Викликати з окремим бюджетним MCP-клієнтом для підключеного акаунта."""
    if provider_error is not None and provider_error.kind not in _FALLBACK_ERRORS:
        return PriceOverlay(provider_offer)
    product_id = product_key.removeprefix("silpo:")
    try:
        result = await mcp.call_tool(_SEARCH, _search_arguments(store.store_id, product_id, now), required=_REQUIRED)
    except AccountFailure as exc:
        _LOGGER.warning("Оновлення цін акаунта мережі %s: помилка (%s)", store.chain, exc.reason)
        return PriceOverlay(provider_offer)
    except BudgetExhausted:
        return PriceOverlay(provider_offer)
    row = _matching_item(result, store.store_id, product_id)
    if row is None:
        return PriceOverlay(provider_offer)

    base_price = _price(row.get("basePrice"))
    personal_price = _price(row.get("personalPrice"))
    if personal_price is None and base_price is None:
        personal_price = _price(row.get("price")) or _price(row.get("displayPrice"))
    personal = None
    if personal_price is not None:
        until = _timestamp(row.get("personalValidUntil"))
        if until is not None or row.get("personalValidUntil") is None:
            personal = PersonalOffer("personal", personal_price, False, _text(row.get("personalConditions")), until,
                                     store.store_id)
    conditions = _text(row.get("promotionConditions"))
    ends_at = _timestamp(row.get("promotionEndsAt"))
    available = row.get("available")
    stock: Stock = "in_stock" if available is True else "out_of_stock" if available is False else "unknown"

    if provider_offer is not None:
        divergence = (base_price is not None and provider_offer.seen_at.astimezone(KYIV).date() == now.astimezone(KYIV).date()
                      and abs(provider_offer.price - base_price) > provider_offer.price * _CENT)
        if ((provider_offer.stock == "unknown" and stock != "unknown")
                or (provider_offer.conditional_offer is None and conditions is not None)
                or (provider_offer.promotion_ends_at is None and ends_at is not None)):
            provider_offer = replace(
                provider_offer, stock=stock if provider_offer.stock == "unknown" else provider_offer.stock,
                conditional_offer=provider_offer.conditional_offer or conditions,
                promotion_ends_at=provider_offer.promotion_ends_at or ends_at,
            )
        return PriceOverlay(provider_offer, personal, divergence)
    if base_price is None:
        return PriceOverlay(None, personal)

    title = product_title or _text(row.get("name"))
    slug = _text(row.get("slug"))
    url = product_url or (f"https://silpo.ua/product/{quote(slug, safe='')}" if slug else None)
    if title is None or url is None:
        return PriceOverlay(None, personal)
    weighted = row.get("weighted") is True
    item = normalize(title, base_price, weighted=weighted)
    offer = Offer(
        chain=store.chain, store_id=store.store_id, price_scope="store", product_id=product_id, title=title,
        price=base_price, url=url, stock=stock, seen_at=now, pickup_mode=store.pickup_mode, weighted=weighted,
        size_value=item.size_value, size_unit=item.size_unit, unit_price=item.unit_price, unit_price_unit=item.unit_price_unit,
        conditional_offer=conditions, promotion_ends_at=ends_at, sale_kind=item.sale_kind, pack_count=item.pack_count,
    )
    return PriceOverlay(offer, personal, from_mcp=True, source="mcp" if provider_error is not None else None)
