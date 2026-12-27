"""Денна власна точка v1 (D2/D6) та ключ онлайн-пропозиції (D14)."""

from base64 import urlsafe_b64encode
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from decimal import Decimal
import json
from types import MappingProxyType
from typing import Literal

from ..clock import KYIV
from ..quantity_offers import PublicQuantityOffer, Unit

DailyKey = tuple[str, str, date]
WinnerSource = Literal["watch", "catalog", "unknown"]
PackageRecord = Mapping[str, str | int | bool | None]
_SOURCE_PRIORITY = {"unknown": 0, "catalog": 1, "watch": 2}


@dataclass(frozen=True, slots=True)
class DailyQuantityTerm:
    kind: Literal["threshold", "two_plus_one"]
    unit: Unit
    threshold: Decimal | None = None
    max_bundles: int | None = None


@dataclass(frozen=True, slots=True)
class DailyQuantityOffer:
    """Історичні умови, не джерело ціни і не чинна пропозиція."""

    text: str
    terms: tuple[DailyQuantityTerm, ...] = ()

    @classmethod
    def from_public(cls, offer: PublicQuantityOffer) -> "DailyQuantityOffer":
        return cls(offer.text, tuple(DailyQuantityTerm(term.kind, term.unit, term.threshold, term.max_bundles)
                                     for term in offer.terms))


@dataclass(frozen=True, slots=True, kw_only=True)
class QuantityTier:
    """Межі включні. Ціна за продажну одиницю для всієї партії або лише цього діапазону."""

    minimum: Decimal
    maximum: Decimal | None
    step: Decimal
    unit: Unit
    pack_size: Decimal
    price: Decimal
    mode: Literal["all", "incremental"]

    def __post_init__(self) -> None:
        if self.unit not in ("piece", "kg") or self.mode not in ("all", "incremental"):
            raise ValueError("invalid_quantity_tier")
        for value in (self.minimum, self.maximum, self.step, self.pack_size):
            if value is not None and (not value.is_finite() or value <= 0 or
                                      (self.unit == "piece" and value != value.to_integral_value())):
                raise ValueError("invalid_quantity_tier")
        if (not self.price.is_finite() or self.price <= 0 or
                (self.maximum is not None and self.maximum < self.minimum)):
            raise ValueError("invalid_quantity_tier")


@dataclass(frozen=True, slots=True, kw_only=True)
class DailyFacts:
    """Неподільний пакет одного спостереження, без строків акції чи доставки."""

    price: Decimal
    old_price: Decimal | None
    seen_at: datetime
    from_mcp: bool
    winner_source: WinnerSource
    conditional_offer: str | None = None
    unit_price_unit: str | None = None
    package: PackageRecord | None = None
    public_quantity: DailyQuantityOffer | None = None
    quantity_terms: tuple[QuantityTier, ...] = ()

    def __post_init__(self) -> None:
        if self.quantity_terms:
            first = previous = self.quantity_terms[0]
            if first.price != self.price:
                raise ValueError("invalid_quantity_tiers")
            for tier in self.quantity_terms[1:]:
                if (previous.maximum is None or previous.maximum >= tier.minimum
                        or tier.unit != first.unit or tier.pack_size != first.pack_size or tier.mode != first.mode):
                    raise ValueError("invalid_quantity_tiers")
                previous = tier
        if self.seen_at.utcoffset() is None:
            raise ValueError("daily_seen_at_requires_timezone")
        # Як timestamptz: порівнюємо моменти, зокрема однаковий місцевий час під час DST.
        object.__setattr__(self, "seen_at", self.seen_at.astimezone(UTC))
        if self.package is not None:
            object.__setattr__(self, "package", MappingProxyType(dict(self.package)))


@dataclass(frozen=True, slots=True)
class DailyPoint:
    product_key: str
    scope_id: str
    facts: DailyFacts
    watch_seen: bool
    catalog_seen: bool
    archive_source: str | None = None

    @property
    def day(self) -> date:
        return self.facts.seen_at.astimezone(KYIV).date()

    @property
    def key(self) -> DailyKey:
        return self.product_key, self.scope_id, self.day


@dataclass(frozen=True, slots=True)
class DailyMerge:
    point: DailyPoint
    conflict: bool


def daily_rank(facts: DailyFacts) -> tuple[bool, datetime, int]:
    """Порядок для порівняння кортежів у Python і рядків (bool, timestamptz, int) у SQL."""
    return not facts.from_mcp and facts.winner_source != "unknown", facts.seen_at, _SOURCE_PRIORITY[facts.winner_source]


def merge_daily(existing: DailyPoint | None, incoming: DailyPoint) -> DailyMerge:
    """Об'єднати членства; за конфлікту лишити перший прийнятий пакет цілком."""
    if existing is None:
        return DailyMerge(incoming, False)
    if existing.key != incoming.key:
        raise ValueError("daily_key_mismatch")

    old_rank, new_rank = daily_rank(existing.facts), daily_rank(incoming.facts)
    conflict = old_rank == new_rank and existing.facts != incoming.facts
    local_duplicate = (
        old_rank == new_rank and not conflict
        and existing.archive_source is not None and incoming.archive_source is None
    )
    winner = incoming if new_rank > old_rank or local_duplicate else existing
    watch_seen = existing.watch_seen or incoming.watch_seen
    catalog_seen = existing.catalog_seen or incoming.catalog_seen
    if winner.watch_seen != watch_seen or winner.catalog_seen != catalog_seen:
        winner = replace(winner, watch_seen=watch_seen, catalog_seen=catalog_seen)
    return DailyMerge(winner, conflict)


def daily_is_retained(point: DailyPoint, *, today: date, watch_days: int | None = None,
                      catalog_days: int | None = None) -> bool:
    """Застосувати строки до вже об'єднаної точки; None — безстроково."""
    age = (today - point.day).days
    return ((point.watch_seen and (watch_days is None or age < watch_days))
            or (point.catalog_seen and (catalog_days is None or age < catalog_days)))


def online_product_id(seller_id: str, listing_id: str, variant_id: str | None) -> str:
    """None означає підтверджену відсутність варіанта, а не відсутність даних."""
    if (not isinstance(seller_id, str) or not seller_id or not isinstance(listing_id, str) or not listing_id
            or (variant_id is not None and (not isinstance(variant_id, str) or not variant_id))):
        raise ValueError("invalid_online_id")
    payload = json.dumps([seller_id, listing_id, variant_id], ensure_ascii=False, separators=(",", ":"))
    return "v1." + urlsafe_b64encode(payload.encode("utf-8")).rstrip(b"=").decode("ascii")
