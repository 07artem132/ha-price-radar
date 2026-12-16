from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from hashlib import sha256
import re
from unicodedata import normalize


_CHECKBOX = re.compile(
    r"https://check\.checkbox\.ua/([0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})"
)
_NUMBER = r"[0-9]+(?:[.,][0-9]+)?"
_TAX = r"(?: [A-ZА-ЯІЇЄҐ])?"
_MULTIPLICATION = re.compile(
    rf"({_NUMBER}) *[xх×*] *({_NUMBER}) *= *({_NUMBER}){_TAX}", re.IGNORECASE
)
_ITEM = re.compile(rf"(.+) ([0-9]+[.,][0-9]{{2}}){_TAX}", re.IGNORECASE)
_LETTER = re.compile(r"[^\W\d_]")
_SEPARATOR = re.compile(r"[-─═=*_.]+")

_FISCAL_NUMBER = r"(?=[a-z0-9.-]*[0-9])[a-z0-9]+(?:[.-][a-z0-9]+)*"
_RECEIPT_NUMBER = re.compile(
    rf"(?:(?:фіскальний )?чек|(?:фіскальний номер|фн|№) чека) *[:№#]* *({_FISCAL_NUMBER})",
    re.IGNORECASE,
)
_REGISTER = re.compile(
    rf"(?:фн(?: (?:п?рро|каси))?|фіскальний номер (?:п?рро|каси)) *[:№#]* *({_FISCAL_NUMBER})",
    re.IGNORECASE,
)
_DATE = re.compile(
    r"(?:дата(?:(?: і |/| та )час)? *:? *)?"
    r"(?:(?P<iso>[0-9]{4}-[0-9]{2}-[0-9]{2})|"
    r"(?P<day>[0-9]{1,2})(?P<sep>[./-])(?P<month>[0-9]{1,2})(?P=sep)(?P<year>[0-9]{4}))"
    r"(?:[ T][0-9]{2}:[0-9]{2}(?::[0-9]{2})?)?",
    re.IGNORECASE,
)
_STORE = re.compile(r"(?:магазин|торгова точка|назва магазину) *: *(.+)", re.IGNORECASE)
_ORGANIZATION = re.compile(r"(?:ТОВ|ФОП|ПП|АТ) .+", re.IGNORECASE)
_SERVICE = re.compile(
    r"(?:сума|усього|всього|до сплати|пдв|готівка|решта|здача|знижка|оплата|"
    r"безготівкова оплата|чек|фіскальний чек|фн|зн|пн|іпн|єдрпоу|адреса|касир|каса|"
    r"термінал|rrn|дякуємо за покупку)\b|картка(?=$| *:| [0-9*])",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class ReceiptItem:
    title: str
    qty: Decimal
    price: Decimal
    total: Decimal


@dataclass(frozen=True, slots=True)
class Receipt:
    id: str
    fiscal_key: str | None
    hash: str
    day: date | None
    store_text: str | None
    items: tuple[ReceiptItem, ...]
    unparsed: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class AccountItem(ReceiptItem):
    chain_product_id: str | None = None


@dataclass(frozen=True, slots=True)
class AccountReceipt:
    chain: str
    external_id: str
    day: date
    items: tuple[AccountItem, ...]
    store_id: str | None = None
    store_text: str | None = None
    fiscal_key: str | None = None
    receipt_url: str | None = None


def checkbox_receipt_id(url: str | None) -> str | None:
    match = _CHECKBOX.fullmatch(url) if url is not None else None
    return match[1].lower() if match else None


def checkbox_receipt_url(url: str) -> str:
    receipt_id = checkbox_receipt_id(url)
    if receipt_id is None:
        raise ValueError("Потрібне публічне посилання на чек Checkbox")
    return f"https://api.checkbox.ua/api/v1/receipts/{receipt_id}/text"


def fiscal_receipt_key(register: str, number: str) -> str:
    return f"{register.strip().upper()}:{number.strip().upper()}"


def _decimal(value: str) -> Decimal:
    return Decimal(value.replace(",", "."))


def parse_receipt(text: str) -> Receipt:
    lines = []
    for line in normalize("NFC", text.removeprefix("\ufeff")).splitlines():
        if line := " ".join(line.split()):
            lines.append(line)

    digest = sha256("\n".join(lines).encode()).hexdigest()
    register = number = store = day = None
    items = []
    unparsed = []

    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if match := _REGISTER.fullmatch(line):
            register = register or match[1]
        elif match := _RECEIPT_NUMBER.fullmatch(line):
            number = number or match[1]
        elif match := _DATE.fullmatch(line):
            try:
                parsed_day = (date.fromisoformat(match["iso"]) if match["iso"]
                              else date(int(match["year"]), int(match["month"]), int(match["day"])))
            except ValueError:
                unparsed.append(line)
            else:
                day = day or parsed_day
        elif match := _STORE.fullmatch(line):
            store = store or match[1]
        elif not items and _ORGANIZATION.fullmatch(line):
            store = store or line
        elif _SERVICE.match(line) or _SEPARATOR.fullmatch(line):
            continue
        elif _MULTIPLICATION.fullmatch(line) or not _LETTER.search(line):
            unparsed.append(line)
        elif index < len(lines) and (match := _MULTIPLICATION.fullmatch(lines[index])):
            items.append(ReceiptItem(line, _decimal(match[1]), _decimal(match[2]), _decimal(match[3])))
            index += 1
        elif (match := _ITEM.fullmatch(line)) and _LETTER.search(match[1]):
            price = _decimal(match[2])
            items.append(ReceiptItem(match[1], Decimal(1), price, price))
        else:
            unparsed.append(line)

    fiscal_key = fiscal_receipt_key(register, number) if register and number else None
    return Receipt(
        id=f"fiscal:{fiscal_key}" if fiscal_key else f"sha256:{digest}",
        fiscal_key=fiscal_key,
        hash=digest,
        day=day,
        store_text=store,
        items=tuple(items),
        unparsed=tuple(unparsed),
    )
