"""Один імпорт для HA та порталу. Джерело, злиття й навчання не залежать від подання."""

from collections.abc import Sequence
from typing import NamedTuple

from aiohttp import ClientError

from .db import Database
from .http import HostBlocked, HostPaused, HttpClient
from .receipts import ReceiptItem, checkbox_receipt_url, parse_receipt


class ReceiptImportError(ValueError):
    def __init__(self, code: str, *, status: int = 400, unparsed: tuple[str, ...] = ()) -> None:
        super().__init__(code)
        self.status = status
        self.unparsed = unparsed


class ImportedReceipt(NamedTuple):
    receipt_id: str
    duplicate: bool
    items: Sequence[ReceiptItem]
    unparsed: tuple[str, ...]


async def import_receipt(database: Database, http: HttpClient, data: object) -> ImportedReceipt:
    if (not isinstance(data, dict) or set(data) not in ({"text"}, {"url"})
            or not isinstance(value := next(iter(data.values())), str) or not value.strip()):
        raise ReceiptImportError("invalid_receipt")
    receipt_url = None
    if "url" in data:
        receipt_url = value.strip()
        try:
            url = checkbox_receipt_url(receipt_url)
        except ValueError:
            raise ReceiptImportError("invalid_receipt_url") from None
        try:
            response = await http.request("GET", url, browser_fallback=False)
            if response.status != 200:
                raise ReceiptImportError("receipt_unavailable", status=502)
            value = response.body.decode("utf-8-sig")
        except (ClientError, HostBlocked, HostPaused, OSError, UnicodeDecodeError):
            raise ReceiptImportError("receipt_unavailable", status=502) from None
    receipt = parse_receipt(value)
    if not receipt.items:
        raise ReceiptImportError("no_receipt_items", unparsed=receipt.unparsed)
    receipt_id, duplicate, items = await database.import_receipt(
        receipt, source="checkbox" if receipt_url else "text", receipt_url=receipt_url,
    )
    return ImportedReceipt(receipt_id, duplicate, items, receipt.unparsed)
