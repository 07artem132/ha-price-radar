"""Строгі докази публічної ціни та переходи порівняльної епохи."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import TYPE_CHECKING
from uuid import UUID

from .normalize import unit_basis
from .price_targets import target_issues

if TYPE_CHECKING:
    from .providers.base import Offer, Stock

TARGET_AGE = timedelta(hours=24)
type Location = tuple[str, str]
type References = dict[str, list]


@dataclass(frozen=True, slots=True)
class TargetResult:
    id: UUID
    epoch: int
    previous_at: datetime | None
    observed_at: datetime
    references: References
    coverage: dict
    evaluation: dict
    valid_until: datetime | None


def cell_key(watch_id: int, chain: str, store_id: str) -> str:
    return f"{watch_id}:{chain}:{store_id}"


def cell_specs(definition: dict):
    items = (definition,) if definition["kind"] == "unit" else definition["items"]
    for item in items:
        for store in definition["stores"]:
            yield item, store, cell_key(item["watch_id"], store["chain"], store["store_id"])


def public_fact(offer: Offer | None, at: datetime, *, stock: Stock | None = None,
                stock_at: datetime | None = None, stock_until: datetime | None = None) -> dict:
    until = at + TARGET_AGE
    if offer is None:
        return {"until": until.isoformat()}
    if stock is None:
        stock, qty = offer.stock, offer.stock_qty
    else:
        qty = None
    until = min(until, offer.seen_at + TARGET_AGE)
    if stock_at is not None:
        until = min(until, stock_at + TARGET_AGE)
    if stock_until is not None:
        until = min(until, stock_until)
    if stock == "out_of_stock" or (qty is not None and qty <= 0):
        return {"until": until.isoformat()}
    if stock == "unknown":
        return {"issue": "unknown_stock"}
    if offer.promotion_ends_at is not None:
        until = min(until, offer.promotion_ends_at)
    if offer.price <= 0:
        return {"issue": "collection_error"}
    return {
        "until": until.isoformat(), "price": str(offer.price), "product_key": offer.product_key,
        "size": str(offer.size_value) if offer.size_value is not None else None, "size_unit": offer.size_unit,
        "weighted": offer.weighted, "pack_count": offer.pack_count, "sale_kind": offer.sale_kind,
        "stock_qty": str(qty) if qty is not None else None, "pickup_mode": offer.pickup_mode,
    }


def _form_issue(code: str, item: dict, store: dict) -> dict:
    return {"code": code, "watch_id": item["watch_id"], **store}


def coverage_facts(definition: dict, coverage: dict, refs: References, now: datetime):
    """Return proven facts, contextual gaps and the earliest proof expiry."""
    facts, issues, until = [], [], None
    for item, store, cell in cell_specs(definition):
        evidence = coverage.get(cell)
        if evidence is None or cell not in refs or evidence["reference"] != refs[cell]:
            issues.append(_form_issue("insufficient_coverage", item, store))
            continue
        for fact in evidence["facts"]:
            if (code := fact.get("issue")) is not None:
                issues.append(_form_issue(code, item, store))
                continue
            expiry = datetime.fromisoformat(fact["until"])
            if now >= expiry:
                issues.append(_form_issue("stale", item, store))
                continue
            until = expiry if until is None else min(until, expiry)
            if "price" in fact:
                facts.append((item, store, fact))
    return facts, issues, until


def unit_price(fact: dict, unit: str) -> tuple[Fraction | None, bool]:
    """Exact UAH per requested unit; mark an otherwise viable unknown size."""
    size = Decimal(fact["size"]) if fact["size"] is not None else None
    if unit == "pcs" and not fact["weighted"] and (count := fact["pack_count"]) is not None and count > 0:
        basis = "pcs", 1, Decimal(count)
    else:
        basis = unit_basis(size, fact["size_unit"], weighted=fact["weighted"])
    if basis is None:
        return None, True
    dimension, scale, quantity = basis
    if dimension != unit:
        return None, unit == "pcs" and not fact["weighted"]
    return Fraction(Decimal(fact["price"])) * scale / Fraction(quantity), False


def display_money(amount: Fraction) -> str:
    cents, tail = divmod(amount.numerator * 100, amount.denominator)
    cents += tail * 2 >= amount.denominator
    whole, remainder = divmod(cents, 100)
    return f"{whole}.{remainder:02}"


def evaluate_unit(row: Mapping, refs: References, coverage: dict, now: datetime) -> tuple[dict, datetime | None]:
    definition = row["definition"]
    unit = definition["unit"]
    facts, issues, until = coverage_facts(definition, coverage, refs, now)
    matches = []
    for item, store, fact in facts:
        amount, unknown = unit_price(fact, unit)
        if unknown:
            issues.append(_form_issue("unknown_unit", item, store))
        elif amount is not None:
            matches.append((amount, store["chain"], store["store_id"], fact["product_key"], fact["pickup_mode"]))
    if issues or not matches:
        return {"status": "incomplete", "issues": issues or [{"code": "insufficient_coverage"}]}, None
    amount, chain, store_id, key, pickup = min(matches)
    return {"status": "above" if amount * 100 > row["threshold_cents"] else "at_or_below",
            "amount_uah": display_money(amount), "unit": unit, "pickup_mode": pickup,
            "store": {"chain": chain, "store_id": store_id}, "product_key": key}, until


def advance(row: Mapping, evaluation: dict, now: datetime) -> tuple[bool | None, int, datetime | None, dict | None]:
    previous = row["last_complete_above"]
    seq, crossed = row["crossing_seq"], row["crossed_at"]
    status = evaluation["status"]
    if status == "incomplete":
        return previous, seq, crossed, row["last_complete"]
    above = status == "above"
    if above:
        crossed = None
    elif previous is True:
        seq += 1
        crossed = now
    return above, seq, crossed, {**evaluation, "observed_at": now.isoformat()}


def current_evaluation(row: Mapping, enabled: bool, watches: dict[int, str | None],
                       stores: set[Location], refs: References, now: datetime) -> dict:
    if not enabled or not row["enabled"]:
        return {"status": "disabled"}
    if issues := list(target_issues(row["definition"], watches, stores)):
        return {"status": "incomplete", "issues": issues}
    evaluation = row["evaluation"]
    if evaluation is None:
        return {"status": "incomplete", "issues": [{"code": "insufficient_coverage"}]}
    for _, _, cell in cell_specs(row["definition"]):
        if row["coverage"].get(cell, {}).get("reference") != refs.get(cell):
            return {"status": "incomplete", "issues": [{"code": "insufficient_coverage"}]}
    if evaluation["status"] != "incomplete" and now >= row["valid_until"]:
        _, issues, _ = coverage_facts(row["definition"], row["coverage"], refs, now)
        return {"status": "incomplete", "issues": issues or [{"code": "stale"}]}
    return {**evaluation, "observed_at": row["observed_at"].isoformat(),
            "valid_until": row["valid_until"].isoformat() if row["valid_until"] is not None else None}


def candidate_payload(row: Mapping, current: dict, now: datetime) -> dict | None:
    if current["status"] != "at_or_below" or (crossed := row["crossed_at"]) is None:
        return None
    until = min(crossed + TARGET_AGE, row["valid_until"])
    if now >= until:
        return None
    target_id = str(row["id"])
    return {"key": f"{target_id}:{row['epoch']}:{row['crossing_seq']}", "target_id": target_id,
            "name": row["name"], "kind": row["definition"]["kind"], "amount_uah": current["amount_uah"],
            "threshold_uah": display_money(Fraction(row["threshold_cents"], 100)), "unit": current["unit"],
            "crossed_at": crossed.isoformat(), "valid_until": until.isoformat(),
            "link": f"?tab=targets&target={target_id}"}
