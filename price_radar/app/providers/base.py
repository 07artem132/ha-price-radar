"""Контракт між каталогами мереж і застосунком."""

from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal, Protocol

from ..catalog.food_contracts import FoodEvidence
from ..normalize import SaleKind
from ..personal_offers import PersonalOffer
from ..quantity_offers import PublicQuantityOffer

Coordinates = tuple[float, float]
Stock = Literal["in_stock", "running_out", "out_of_stock", "unknown"]
PriceScope = Literal["store", "chain"]
PickupMode = Literal["shelf", "online_pickup"]
ErrorKind = Literal["paused", "blocked", "format_changed", "unavailable", "empty_scope"]


class ProviderError(Exception):
    def __init__(self, kind: ErrorKind, *, until: datetime | None = None) -> None:
        super().__init__(kind)
        self.kind = kind
        self.until = until

    def as_dict(self) -> dict[str, str]:
        result = {"kind": self.kind}
        if self.until is not None:
            result["until"] = self.until.isoformat()
        return result


@dataclass(frozen=True, slots=True)
class Store:
    chain: str
    store_id: str
    name: str
    address: str
    lat: float
    lon: float
    city: str | None = None
    pickup_mode: PickupMode = "shelf"


@dataclass(frozen=True, slots=True)
class ReviewAggregate:
    """Середня публічна оцінка 1–5 і кількість голосів за конкретний товар."""

    mean: Decimal
    count: int


@dataclass(frozen=True, slots=True)
class Offer:
    chain: str
    store_id: str
    price_scope: PriceScope
    product_id: str
    title: str
    price: Decimal
    url: str
    stock: Stock
    seen_at: datetime
    old_price: Decimal | None = None
    brand: str | None = None
    size_value: Decimal | None = None
    size_unit: str | None = None
    unit_price: Decimal | None = None
    unit_price_unit: str | None = None
    ean: str | None = None
    image: str | None = None
    stock_qty: Decimal | None = None
    category: str | None = None
    conditional_offer: str | None = None
    pickup_mode: PickupMode = "shelf"
    weighted: bool = False
    promotion_ends_at: datetime | None = None
    card_price: Decimal | None = None
    personal: tuple[PersonalOffer, ...] = ()
    sale_kind: SaleKind = "unknown"
    pack_count: int | None = None  # Кількість штук в одиниці продажу, незалежно від маси/об'єму.
    explicit_package: bool = False
    explicit_pack_count: int | None = None
    regular_price: bool = False
    public_quantity: PublicQuantityOffer | None = None
    review: ReviewAggregate | None = None
    promo_from: date | None = None
    promo_until: date | None = None
    food_evidence: tuple[FoodEvidence, ...] = ()

    @property
    def product_key(self) -> str:
        return f"{self.chain}:{self.product_id}"

    @property
    def scope_id(self) -> str:
        return self.store_id if self.price_scope == "store" else "*"


class Provider(Protocol):
    async def stores(self, home: Coordinates, city: str) -> list[Store]: ...

    async def search(self, store: Store, query: str, limit: int) -> list[Offer]: ...

    async def fetch_offer(self, store: Store, product_ref: str) -> Offer | None: ...

    async def availability(self, store: Store, offers: Sequence[Offer]) -> dict[str, Stock]: ...


@dataclass(frozen=True, slots=True)
class Chain:
    id: str
    name: str
    price_scope: PriceScope
    catalog: str
    provider: Provider
    store_ready: Callable[[Store], Awaitable[bool]] | None = None
    local_catalog: bool = False


Registry = dict[str, Chain]
