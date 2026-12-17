"""Контракт кабінетів мереж без оформлення й оплати."""

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol

from ..personal_offers import PersonalOffer
from ..receipts import AccountReceipt
from . import AccountReason


class AccountFailure(Exception):
    def __init__(self, reason: AccountReason) -> None:
        super().__init__(reason)
        self.reason = reason


class SessionExpired(AccountFailure):
    def __init__(self) -> None:
        super().__init__("network")


class SyncAdapter(Protocol):
    def purchases(self, since: datetime) -> AsyncIterator[AccountReceipt]: ...

    async def bonuses(self) -> dict | None: ...

    async def personal_prices(self, product_ids: Sequence[str]) -> list[tuple[str, PersonalOffer]]: ...


CartMode = Literal["merge", "replace"]


class CartRejected(Exception):
    def __init__(self, status: int, error: str, **details: object) -> None:
        super().__init__(error)
        self.status = status
        self.payload = {"error": error, **details}


class CartAdapter(Protocol):
    async def cart_view(self) -> dict: ...

    async def cart_prepare(
        self, store: str, items: Sequence[dict], mode: CartMode | None, *,
        before_write: Callable[[], Awaitable[None]] | None = None, retry_session: bool = True,
    ) -> dict: ...

    async def cart_apply_bonuses(self, amount: Decimal) -> dict: ...


class AccountAdapter(SyncAdapter, CartAdapter, Protocol):
    pass
