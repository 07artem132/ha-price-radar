"""Контракт кабінетів мереж без оформлення й оплати."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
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


class AccountAdapter(SyncAdapter, Protocol):

    async def cart_view(self) -> dict: ...

    async def cart_prepare(self, store: str, items: Sequence[dict], mode: Literal["merge", "replace"] | None) -> dict: ...
