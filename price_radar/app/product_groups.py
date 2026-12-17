"""Ідентичність картки та родини без залежності від сторінки чи фільтра."""

import json
import re
from decimal import Decimal
from hashlib import sha256
from unicodedata import normalize

from .normalize import package_family_title, package_multiplicity, package_size
from .providers.base import Offer

_QUOTES = str.maketrans({ch: " " for ch in '«»„“”"'} | {ch: "'" for ch in "’‘ʼ"})
_PERCENT = re.compile(r"([0-9]+(?:[.,][0-9]+)?)\s*%")
_UNITS = {"g": ("г", "kg"), "ml": ("мл", "l"), "pcs": ("шт", "pcs")}


def _gtin(value: str | None) -> str | None:
    code = (value or "").strip()
    if (len(code) in (8, 12, 13, 14) and code.isascii() and code.isdecimal() and code.strip("0")
            and sum(int(digit) * (1 if i % 2 == 0 else 3) for i, digit in enumerate(reversed(code))) % 10 == 0):
        return code.zfill(14)
    return None


def _text(value: str) -> str:
    text = normalize("NFKC", value).translate(_QUOTES)
    text = _PERCENT.sub(lambda match: match[1].replace(".", ",") + "%", text)
    return " ".join(text.split()).strip(" ,;–—-()")


def _amount(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _key(kind: str, *parts: object) -> str:
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    return f"{kind}:{sha256(payload.encode()).hexdigest()}"


def product_group_fields(offer: Offer) -> dict[str, str | None]:
    title = normalize("NFKC", offer.title)
    brand = (offer.brand or "").strip() or None
    brand_label = _text(brand) if brand is not None else ""
    title_size = package_size(title)
    declared = package_size("", offer.size_value, offer.size_unit)
    size, unit = declared if declared[0] is not None else title_size
    amount = _amount(size) if size is not None else None
    basis = _UNITS[unit][1] if unit is not None else offer.unit_price_unit
    conflict = (declared[0] is not None and title_size[0] is not None and declared != title_size
                or unit is not None and offer.unit_price_unit is not None and basis != offer.unit_price_unit)
    # Кількість одиниць продажу не замінює масу. 2×450 г і 900 г — різні фасування.
    multiplicity = package_multiplicity(title)
    count = offer.pack_count if (offer.pack_count or 0) > 1 and unit != "pcs" else None
    package = (amount, unit, basis, offer.weighted, multiplicity, count or multiplicity)
    label = _text(package_family_title(title, size, unit) if size is not None else title)
    fixed_package = size is not None and not conflict and not offer.weighted

    # Ключі різних рівнів доказів не зшиваються: інакше рядок без GTIN міг би
    # об'єднати два відмінні GTIN, зокрема коли вони прийшли на різних сторінках.
    if not conflict and (gtin := _gtin(offer.ean)):
        group_key = _key("gtin", gtin, package)
    elif fixed_package and brand_label and any(char.isalpha() for char in label):
        group_key = _key("product", label.casefold(), brand_label.casefold(), package)
    else:
        conflict_size = _amount(title_size[0]) if conflict and title_size[0] is not None else None
        group_key = _key("sku", offer.product_key, package, conflict_size, title_size[1] if conflict else None,
                         offer.unit_price_unit if conflict else None, _gtin(offer.ean))

    family_key, family_title = group_key, None
    if fixed_package:
        if brand_label:
            brand_pattern = rf"(?<!\w)(?:тм\s+)?{re.escape(brand_label)}(?!\w)"
            label = _text(re.sub(brand_pattern, " ", label, count=1, flags=re.IGNORECASE))
        if any(char.isalpha() for char in label):
            words = label.casefold().split()
            percentages = [i for i, word in enumerate(words) if _PERCENT.fullmatch(word)]
            # Одиночну жирність пишуть до або після типу; інші слова лишаємо в порядку,
            # щоб, наприклад, не зливати «з цукром без молока» і «без цукру з молоком».
            percentage = words.pop(percentages[0]) if len(percentages) == 1 else None
            family_key = _key("family", words, percentage, package)
            quantity = f"{amount.replace('.', ',')} {_UNITS[unit][0]}"
            if units := multiplicity or count:
                quantity += f" · {units} шт"
            family_title = f"{label} · {quantity}"
    return {"group_key": group_key, "brand": brand, "family_key": family_key, "family_title": family_title}
