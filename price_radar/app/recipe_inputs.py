"""Знімок одноразового збору для рецепта, без запису цін або стежень."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from .clock import Clock
from .db import Database
from .personal_offers import PersonalOffer
from .planning import PlanStore
from .providers.base import Offer, Store

PRICE_AGE = timedelta(hours=24)
type CollectionStatus = Literal["complete", "error", "incomplete"]
type InputReason = Literal["no_price", "no_product", "unknown_stock", "stale", "pickup_unknown"]


@dataclass(frozen=True, slots=True)
class RecipeNeed:
    key: str
    query: str
    known_keys: tuple[str, ...] = ()
    excluded: frozenset[str] = frozenset()
    fixed_store: tuple[str, str] | None = None  # known_keys тут задає точний SKU без пошуку.


def public_price_until(offer: Offer) -> datetime:
    until = offer.seen_at + PRICE_AGE
    return min(until, offer.promotion_ends_at) if offer.promotion_ends_at is not None else until


@dataclass(frozen=True, slots=True)
class RecipeCandidate:
    offer: Offer
    price: Decimal | None
    valid_until: datetime
    personal: PersonalOffer | None = None
    pickup_known: bool = True

    @property
    def purchasable(self) -> bool:
        return (self.price is not None and self.pickup_known and self.offer.stock in ("in_stock", "running_out")
                and (self.offer.stock_qty is None or self.offer.stock_qty > 0))

    @classmethod
    def from_offer(cls, offer: Offer, now: datetime) -> "RecipeCandidate":
        until = public_price_until(offer)
        if now >= until:
            return cls(offer, None, until)
        if offer.price <= 0:
            return cls(offer, None, until)
        personal = min((row for row in offer.personal if row.kind != "coupon" and row.auto_applied
                        and row.price is not None and 0 < row.price < offer.price
                        and (row.valid_until is None or now < row.valid_until)),
                       key=lambda row: row.price, default=None)
        if personal is None:
            return cls(offer, offer.price, until)
        if personal.valid_until is not None:
            until = min(until, personal.valid_until)
        return cls(offer, personal.price, until, personal)


@dataclass(frozen=True, slots=True)
class RecipeStoreInput:
    need_key: str
    store: Store
    status: CollectionStatus
    reasons: frozenset[InputReason]
    candidates: tuple[RecipeCandidate, ...]


@dataclass(frozen=True, slots=True)
class RecipeInputs:
    now: datetime
    rows: tuple[RecipeStoreInput, ...]
    stores: tuple[PlanStore, ...]
    status: CollectionStatus
    valid_until: datetime | None
    revision: object
    _database_revision: tuple[str, ...]
    _keys: tuple[str, ...]
    _chains: tuple[str, ...]
    _queries: tuple[str, ...]
    coherent: bool = True

    @property
    def expires_at(self) -> datetime:
        return self.valid_until or self.now + PRICE_AGE

    def source_revision(self) -> dict:
        """Відомості для повторної локальної перевірки збереженого плану."""
        return {"keys": self._keys, "chains": self._chains, "queries": self._queries,
                "revision": self._database_revision}

    async def matches_source(self, database: Database, clock: Clock, *, revision: object) -> bool:
        """Повторний перегляд не потребує повноти збору, але потребує тих самих джерел."""
        if not self.coherent or self.revision != revision or clock.now() >= self.expires_at:
            return False
        current = await database.recipe_input_revision(self._keys, self._chains, self._queries)
        return current == self._database_revision and clock.now() < self.expires_at

    async def is_current(self, database: Database, clock: Clock, *, revision: object) -> bool:
        return (self.status == "complete" and self.valid_until is not None
                and await self.matches_source(database, clock, revision=revision))
