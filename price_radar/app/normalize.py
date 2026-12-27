"""Спільні одиниці виміру для фасування та ціни."""

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

SaleKind = Literal["piece", "packaged", "weighted", "unknown"]

_AMOUNT = r"(?P<amount>[0-9]+(?:[.,][0-9]+)?)\s*(?P<unit>кг|гр|г|мл|л|шт|kg|g|ml|l|pcs)\b"
_MULTIPACK = re.compile(r"(?<!\w)(?P<count>[0-9]+)\s*[xх×]\s*" + _AMOUNT, re.IGNORECASE)
_SINGLE = re.compile(r"(?<![\w.,])" + _AMOUNT, re.IGNORECASE)
_PACKAGED = re.compile(r"\b(?:упаковк\w*|фасован\w*|пачк\w*|сітк\w*|пучок|пучк\w*|набір)\b", re.IGNORECASE)
_PIECE = re.compile(r"\bпоштучно\b", re.IGNORECASE)
_UNITS = {
    "г": ("g", 1), "гр": ("g", 1), "g": ("g", 1), "кг": ("g", 1000), "kg": ("g", 1000),
    "мл": ("ml", 1), "ml": ("ml", 1), "л": ("ml", 1000), "l": ("ml", 1000),
    "шт": ("pcs", 1), "pcs": ("pcs", 1),
}
_PRICE_UNITS = {"g": ("kg", 1000), "ml": ("l", 1000), "pcs": ("pcs", 1)}
_CENT = Decimal("0.01")


@dataclass(frozen=True, slots=True)
class Normalized:
    price: Decimal
    old_price: Decimal | None
    size_value: Decimal | None
    size_unit: str | None
    unit_price: Decimal | None
    unit_price_unit: str | None
    sale_kind: SaleKind
    pack_count: int | None
    explicit_package: bool
    explicit_pack_count: int | None


def gtin13(value: str) -> str | None:
    code = value.strip()
    if not code.isascii() or not code.isdecimal():
        return None
    if len(code) == 14 and code.startswith("0"):
        return code[1:]
    if len(code) == 12:
        # Не сприймати 12-цифровий артикул як UPC-A без дійсної контрольної цифри.
        checksum = sum(int(digit) * (3 if i % 2 else 1) for i, digit in enumerate(reversed(code)))
        return "0" + code if checksum % 10 == 0 and code != "000000000000" else None
    return code if len(code) == 13 else None


def without_package(title: str) -> str:
    return _SINGLE.sub(" ", _MULTIPACK.sub(" ", title))


def package_family_title(title: str, size: Decimal, unit: str) -> str:
    """Remove a single matching net-size annotation, not other quantities in the product name."""
    multipacks = list(_MULTIPACK.finditer(title))
    singles = (match for match in _SINGLE.finditer(title)
               if not any(pack.start() <= match.start() < pack.end() for pack in multipacks))
    matches = [match for match in (*multipacks, *singles) if package_size(match[0]) == (size, unit)]
    if len(matches) == 1:
        match = matches[0]
        return title[:match.start()] + " " + title[match.end():]
    return title


def package_size(
    title: str, value: Decimal | int | float | None = None, unit: str | None = None,
) -> tuple[Decimal | None, str | None]:
    if value is not None and unit in _UNITS:
        amount = Decimal(str(value))
        if amount.is_finite() and amount > 0:
            base, factor = _UNITS[unit]
            return amount * factor, base
    match = _MULTIPACK.search(title) or _SINGLE.search(title)
    if match:
        base, factor = _UNITS[match["unit"].lower()]
        size = Decimal(match["amount"].replace(",", ".")) * factor * int(match.groupdict().get("count", 1))
        if size > 0:
            return size, base
    return None, None


def package_multiplicity(title: str) -> int | None:
    match = _MULTIPACK.search(title)
    if match and (count := int(match["count"])) > 1:
        return count
    return None


def _package_count(label: str) -> int | None:
    multipack = _MULTIPACK.search(label)
    if multipack:
        amount = Decimal(multipack["amount"].replace(",", "."))
        if amount == 0:
            return None
        count = Decimal(multipack["count"])
        if _UNITS[multipack["unit"].lower()][0] == "pcs":
            count *= amount
    else:
        match = next((m for m in _SINGLE.finditer(label) if _UNITS[m["unit"].lower()][0] == "pcs"), None)
        if match is None:
            return None
        count = Decimal(match["amount"].replace(",", "."))
    if 0 < count <= 2_147_483_647 and count == count.to_integral_value():
        return int(count)
    return None


def _sale(
    title: str, size: Decimal | None, unit: str | None, *, weighted: bool, pack_label: str,
    count: int | None,
) -> tuple[SaleKind, int | None]:
    if weighted:
        return "weighted", None
    if count is None:
        if unit == "pcs" and size is not None and 0 < size <= 2_147_483_647 and size == size.to_integral_value():
            count = int(size)
        else:
            count = _package_count(title)
    if (count is not None and count > 1) or _PACKAGED.search(title) or (pack_label and _PACKAGED.search(pack_label)):
        return "packaged", count
    if _PIECE.search(title) or (pack_label and _PIECE.search(pack_label)):
        return "piece", 1
    if unit in {"g", "ml"}:
        return "packaged", count
    if count == 1:
        return "piece", 1
    return "unknown", None


def unit_basis(
    size_value: Decimal | None, size_unit: str | None, *, weighted: bool,
) -> tuple[str, int, Decimal] | None:
    if weighted:
        return "kg", 1, Decimal(1)
    if (size_value is None or not size_value.is_finite() or size_value <= 0
            or (measure := _PRICE_UNITS.get(size_unit)) is None):
        return None
    unit, factor = measure
    return unit, factor, size_value


def _per_unit(
    price: Decimal, size_value: Decimal | None, size_unit: str | None, *, weighted: bool,
) -> tuple[Decimal | None, str | None]:
    if (basis := unit_basis(size_value, size_unit, weighted=weighted)) is None:
        return None, None
    unit, factor, quantity = basis
    return (price if weighted else (price * factor / quantity).quantize(_CENT)), unit


def normalize(
    title: str, price: Decimal, *, old_price: Decimal | None = None,
    size_value: Decimal | int | float | None = None, size_unit: str | None = None,
    weighted: bool = False, price_weight_g: int = 1000,
    pack_label: str = "",
) -> Normalized:
    size, unit = package_size(pack_label) if pack_label else (None, None)
    if size is None:
        size, unit = package_size("", size_value, size_unit)
    explicit_package = size is not None
    if not explicit_package:
        size, unit = package_size(title)
    if weighted and price_weight_g != 1000:
        price = (price * 1000 / price_weight_g).quantize(_CENT)
        if old_price is not None:
            old_price = (old_price * 1000 / price_weight_g).quantize(_CENT)
    unit_price, unit_price_unit = _per_unit(price, size, unit, weighted=weighted)
    label_count = _package_count(pack_label) if pack_label else None
    sale_kind, count = _sale(title, size, unit, weighted=weighted, pack_label=pack_label, count=label_count)
    return Normalized(price, old_price, size, unit, unit_price, unit_price_unit, sale_kind, count, explicit_package,
                      count if explicit_package and unit == "pcs" else label_count)
