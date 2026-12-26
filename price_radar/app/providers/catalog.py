"""Публічне читання каталогу, окреме від пошуку та сховища."""

from dataclasses import dataclass
from typing import Literal, Protocol, runtime_checkable

from .base import Offer, Store


@dataclass(frozen=True, slots=True)
class CatalogSkip:
    """Підтверджений SKU без придатної пропозиції; категорія може бути невідома."""

    product_id: str
    category: str | None
    reason: Literal["no_price", "invalid_price", "invalid_row"]


@dataclass(frozen=True, slots=True)
class CatalogPage:
    """Сторінка доведеної області. Кінець маршруту не засвідчує повноту покоління."""

    chain: str
    store_id: str
    offers: tuple[Offer, ...]
    skipped: tuple[CatalogSkip, ...]
    total: int | None
    next_cursor: str | None
    # Для джерел з кількома коренями total описує весь маршрут, а не поточний корінь.
    root: str | None = None
    root_total: int | None = None
    root_done: bool = False

    @property
    def row_count(self) -> int:
        return len(self.offers) + len(self.skipped)


@runtime_checkable
class CatalogSource(Protocol):
    async def catalog_page(self, store: Store, cursor: str | None, limit: int) -> CatalogPage:
        """Приймає None для початку або незмінений курсор попередньої сторінки."""
        ...
