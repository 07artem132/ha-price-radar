"""Фасування конкретного спостереження й перевірювані переходи між GTIN."""

import hashlib
import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
from itertools import combinations
from unicodedata import normalize
from urllib.parse import urlsplit

from .normalize import gtin13, package_family_title
from .providers.base import Offer

_UNITS = {"g": ("kg", 1000), "ml": ("l", 1000), "pcs": ("pcs", 1)}
_CENT = Decimal("0.01")
_TENTH = Decimal("0.1")


def checked_gtin(value: str | None) -> str | None:
    code = gtin13(value) if value else None
    if code and sum(int(digit) * weight for digit, weight in zip(code, (1, 3) * 6 + (1,), strict=True)) % 10 == 0:
        return code
    return None


def _label(value: str | None) -> str:
    return " ".join(normalize("NFKC", value or "").casefold().split()).strip(" ,;–-()")


def observation_package(offer: Offer, from_mcp: bool) -> dict:
    size = (offer.size_value if offer.explicit_package and offer.sale_kind == "packaged"
            and not offer.weighted and offer.size_unit in _UNITS else None)
    gtin = checked_gtin(offer.ean)
    promotion = "unknown"
    if offer.old_price is not None and offer.price < offer.old_price:
        promotion = "yes"
    elif not from_mcp and offer.regular_price and not (offer.conditional_offer or offer.promotion_ends_at):
        promotion = "no"
    brand, category = _label(offer.brand), _label(offer.category)
    family = None
    if gtin and size and brand and category:
        line = _label(package_family_title(offer.title, size, offer.size_unit))
        # Смак, жирність, тара й інші частини назви мають збігатися без нечіткого пошуку.
        if line:
            family = json.dumps([brand, category, line], ensure_ascii=False)
    try:
        parsed = urlsplit(offer.url)
        url = offer.url if parsed.scheme in ("http", "https") and parsed.hostname else None
    except ValueError:
        url = None
    return {
        "gtin": gtin, "size_value": format(size, "f") if size is not None else None,
        "size_unit": offer.size_unit if size is not None else None,
        "pack_count": offer.explicit_pack_count if size is not None else None,
        "promotion": promotion, "source": "mcp" if from_mcp else "public", "store_id": offer.store_id,
        "available": offer.stock in ("in_stock", "running_out"), "family": family,
        "title": offer.title, "url": url,
    }


def public_package(package: dict | None, price: Decimal) -> dict | None:
    if package is None:
        return None
    visible = {key: value for key, value in package.items() if key not in ("family", "available")}
    if (amount := package["size_value"]) is not None:
        unit, factor = _UNITS[package["size_unit"]]
        size = Decimal(amount)
        visible["size_value"] = float(size)
        visible["unit_price"] = float((price * factor / size).quantize(_CENT))
        visible["unit_price_unit"] = unit
    return visible


def _point(row: dict) -> dict:
    return {"day": row["day"].isoformat(), "price": float(row["price"]),
            "package": public_package(row["package"], row["price"])}


def _change(before: Decimal, after: Decimal) -> float:
    return float(((after / before - 1) * 100).quantize(_TENTH))


@dataclass(slots=True)
class _Version:
    rows: list[dict]
    gtin: str | None
    size: Decimal | None
    unit: str | None


def package_view(key: str, rows: Iterable[dict], decisions: dict[tuple[str, str, str], str]) -> dict:
    versions = {}
    sizes_by_gtin = defaultdict(set)
    for row in rows:
        package = row["package"] or {}
        gtin, unit = package.get("gtin"), package.get("size_unit")
        amount = package.get("size_value")
        size = Decimal(amount) if amount is not None else None
        identity = (row["product_key"], gtin, size, unit, package.get("family"), package.get("pack_count"))
        if identity not in versions:
            versions[identity] = _Version([], gtin, size, unit)
        versions[identity].rows.append(row)
        if gtin and size is not None:
            sizes_by_gtin[gtin].add((size, unit))

    inconsistent = {gtin for gtin, sizes in sizes_by_gtin.items() if len(sizes) > 1}
    shown = {(sku, gtin) for sku, gtin, *_ in versions if sku == key or gtin in inconsistent}
    by_family = defaultdict(dict)
    for (sku, gtin, size, unit, family, count), version in versions.items():
        if not family or gtin in inconsistent:
            continue
        related = by_family[(family, unit, None if unit == "pcs" else count)]
        if gtin not in related:
            related[gtin] = _Version([], gtin, size, unit)
        related[gtin].rows.extend(row for row in version.rows
                                  if row["package"]["source"] == "public" and row["package"]["available"])

    alternatives = []
    candidates = []
    for (family, _, _), related in by_family.items():
        witnessed = [version for version in related.values() if version.rows]
        for version in witnessed:
            version.rows.sort(key=lambda row: (row["day"], row["product_key"]))
        for left, right in combinations(witnessed, 2):
            if left.size == right.size or not any(row["product_key"] == key for version in (left, right)
                                                 for row in version.rows):
                continue
            before, after = (left, right) if left.size > right.size else (right, left)
            old_rows, new_rows = before.rows, after.rows
            old_last, new_first = old_rows[-1], new_rows[0]
            if old_last["day"] >= new_first["day"]:
                if old_rows[0]["day"] <= new_rows[-1]["day"]:
                    old_dates = {row["day"]: row for row in old_rows}
                    same = next((row for row in new_rows if row["day"] in old_dates), None)
                    alternatives.append({"larger": _point(old_dates[same["day"]] if same else old_last),
                                         "smaller": _point(same or new_first)})
                    shown.update((row["product_key"], version.gtin) for version in (before, after) for row in version.rows)
                continue
            ordinary_before = next((row for row in reversed(old_rows)
                                    if row["package"]["promotion"] == "no" and row["price"] > 0), None)
            ordinary_after = next((row for row in new_rows if row["package"]["promotion"] == "no" and row["price"] > 0), None)
            gap = (new_first["day"] - old_last["day"]).days - 1
            candidate = {"before_gtin": before.gtin, "after_gtin": after.gtin,
                         "before_key": old_last["product_key"], "after_key": new_first["product_key"],
                         "identity": json.loads(family),
                         "before": _point(old_last), "after": _point(new_first), "gap_days": gap,
                         "size_change": _change(before.size, after.size)}
            if ordinary_before and ordinary_after:
                old_price, new_price = ordinary_before["price"], ordinary_after["price"]
                unit, factor = _UNITS[before.unit]
                old_rate, new_rate = old_price * factor / before.size, new_price * factor / after.size
                candidate["regular"] = {
                    "before_day": ordinary_before["day"].isoformat(), "after_day": ordinary_after["day"].isoformat(),
                    "before_price": float(old_price), "after_price": float(new_price),
                    "before_unit_price": float(old_rate.quantize(_CENT)), "after_unit_price": float(new_rate.quantize(_CENT)),
                    "unit": unit, "pack_change": _change(old_price, new_price), "unit_change": _change(old_rate, new_rate),
                }
            evidence = hashlib.sha256(json.dumps(candidate, sort_keys=True).encode()).hexdigest()
            decision = decisions.get((before.gtin, after.gtin, evidence))
            if decision != "rejected":
                candidates.append({**candidate, "evidence": evidence, "decision": decision})
                shown.update((row["product_key"], version.gtin) for version in (before, after) for row in version.rows)
    visible = [{"product_key": sku, "gtin": gtin, "size_value": float(size) if size is not None else None,
                "size_unit": unit, "inconsistent": gtin in inconsistent, "points": [_point(row) for row in version.rows]}
               for (sku, gtin, size, unit, _, _), version in versions.items() if (sku, gtin) in shown]
    return {"versions": visible, "candidates": candidates, "alternatives": alternatives}
