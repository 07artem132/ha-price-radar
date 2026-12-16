"""Відображення відповідей інструментів Сільпо на модель кабінету."""

from collections.abc import AsyncIterator, Sequence
from datetime import datetime
from decimal import Decimal, DecimalException
from math import isfinite

from ..clock import KYIV
from ..receipts import AccountItem, AccountReceipt, fiscal_receipt_key
from .adapters import AccountFailure
from .silpo_mcp import COUPONS, LOYALTY, OFFLINE_ORDERS, ONLINE_ORDERS, PROMOS, SilpoMcp, ToolsChanged

_SINCE_FIELDS = frozenset({"since"})


def _decimal(value: object) -> Decimal:
    amount = Decimal(str(value))
    if not amount.is_finite() or amount < 0:
        raise ValueError
    return amount


def _identifier(value: object) -> str:
    if isinstance(value, (int, str)) and not isinstance(value, bool) and str(value).strip():
        return str(value)
    raise ValueError


def _row_to_receipt(row: dict, since: datetime, *, online: bool) -> AccountReceipt | None:
    at = datetime.fromisoformat(row["createdAt"])
    if at.tzinfo is None:
        at = at.replace(tzinfo=KYIV)
    if at < since:
        return None
    external_id = _identifier(row["id"])
    if online:
        external_id = f"online:{external_id}"
    if not isinstance(products := row["products"], list):
        raise ValueError
    items = []
    for product in products:
        title = product["name"]
        if not isinstance(title, str) or not title.strip():
            raise ValueError
        qty, price = _decimal(product["quantity"]), _decimal(product["price"])
        total = _decimal(product["total"]) if product.get("total") is not None else qty * price
        sku = _identifier(value) if (value := product.get("lagerId")) is not None else None
        items.append(AccountItem(title, qty, price, total, sku))
    if not items:
        return None
    fiscal_key = row.get("fiscalKey")
    if register := row.get("registerNumber"):
        if number := row.get("fiscalNumber"):
            fiscal_key = fiscal_receipt_key(str(register), str(number))
    return AccountReceipt(
        "silpo", external_id, at.astimezone(KYIV).date(), tuple(items),
        store_id=_identifier(value) if (value := row.get("filId")) is not None else None,
        store_text=row["filialName"] if isinstance(row.get("filialName"), str) else None,
        fiscal_key=fiscal_key if isinstance(fiscal_key, str) else None,
        receipt_url=row["receiptUrl"] if isinstance(row.get("receiptUrl"), str) else None,
    )


class SilpoAdapter:
    def __init__(self, mcp: SilpoMcp) -> None:
        self._mcp = mcp

    async def prepare_sync(self) -> None:
        await self._mcp.refresh_tools()

    async def purchases(self, since: datetime) -> AsyncIterator[AccountReceipt]:
        failure = None
        for tool in (OFFLINE_ORDERS, ONLINE_ORDERS):
            cursor = None
            seen = set()
            while True:
                args = {"since": since.isoformat()}
                if cursor is not None:
                    args["cursor"] = cursor
                try:
                    result = await self._mcp.call_tool(tool, args, required=_SINCE_FIELDS)
                except ToolsChanged as exc:
                    failure = exc
                    break
                if not isinstance(result, dict) or not isinstance(rows := result.get("orders"), list):
                    raise AccountFailure("format_changed")
                for row in rows:
                    try:
                        receipt = _row_to_receipt(row, since, online=tool == ONLINE_ORDERS)
                    except (KeyError, ValueError, TypeError, AttributeError, DecimalException):
                        raise AccountFailure("format_changed") from None
                    if receipt is not None:
                        yield receipt
                cursor = result.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not cursor or cursor in seen:
                    raise AccountFailure("format_changed")
                seen.add(cursor)
        if failure is not None:
            raise failure

    async def bonuses(self) -> dict:
        info = await self._mcp.call_tool(LOYALTY, {})
        try:
            amount = float(_decimal(info["balance"]["total"]))
        except (KeyError, ValueError, TypeError, DecimalException, OverflowError):
            raise AccountFailure("format_changed") from None
        if not isfinite(amount):
            raise AccountFailure("format_changed")
        card = info.get("cardType")
        return {"amount": amount, "unit": "бали", "card": card if isinstance(card, str) else None}

    async def personal_prices(self, product_ids: Sequence[str]) -> list[dict]:
        if not product_ids:
            return []
        tracked = set(product_ids)
        offers = []
        for name, kind in ((PROMOS, "personal"), (COUPONS, "coupon")):
            result = await self._mcp.call_tool(name, {})
            if not isinstance(result, dict) or not isinstance(items := result.get("items"), list):
                raise AccountFailure("format_changed")
            offers.extend({**item, "kind": kind, "auto_applied": kind == "personal" and item.get("active") is True}
                          for item in items if isinstance(item, dict) and str(item.get("lagerId")) in tracked)
        return offers
