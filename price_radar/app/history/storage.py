"""SQL власника історії; транзакцію й пул надає виконавець сторінки."""

import json
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from asyncpg import Connection

from ..package_history import observation_package
from ..providers.base import Offer
from ..settings import PACKAGE_HISTORY
from .contract import DailyFacts, DailyKey, DailyPoint, DailyQuantityOffer, DailyQuantityTerm, QuantityTier, merge_daily
from .retention import retained_sql

PACKAGE_HISTORY_SQL = (
    f"COALESCE((SELECT value::boolean FROM settings WHERE key = 'policy.{PACKAGE_HISTORY.key}'), false)"
)

_DAILY_FACT_FIELDS = ("price", "old_price", "seen_at", "from_mcp", "winner_source", "conditional_offer", "unit_price_unit",
                      "package", "public_quantity", "quantity_terms", "archive_source")
_DAILY_FIELDS = (*_DAILY_FACT_FIELDS, "watch_seen", "catalog_seen")
_DAILY_COLUMNS = ", ".join(_DAILY_FIELDS)
_UNCHANGED_FACTS = (None,) * len(_DAILY_FACT_FIELDS)
_KEY_ROWS = "unnest($1::text[], $2::text[], $3::date[]) AS keys(product_key, scope_id, day)"


@dataclass(frozen=True, slots=True)
class WriteResult:
    conflicts: tuple[DailyKey, ...] = ()
    expired: tuple[DailyKey, ...] = ()


def watch_observation(offer: Offer, seen_at: datetime, *, package: bool, from_mcp: bool = False) -> DailyPoint:
    quantity = offer.public_quantity
    facts = DailyFacts(
        price=offer.price, old_price=offer.old_price, seen_at=seen_at, from_mcp=from_mcp,
        winner_source="watch", conditional_offer=offer.conditional_offer, unit_price_unit=offer.unit_price_unit,
        package=observation_package(offer, from_mcp) if package else None,
        public_quantity=DailyQuantityOffer.from_public(quantity) if quantity is not None and not from_mcp else None,
    )
    return DailyPoint(offer.product_key, offer.scope_id, facts, watch_seen=True, catalog_seen=False)


def _daily_point(row) -> DailyPoint:
    def decimal(value):
        return Decimal(value) if value is not None else None

    def document(field):
        value = row[field]
        return json.loads(value) if isinstance(value, str) else value

    quantity = document("public_quantity")
    facts = DailyFacts(
        price=row["price"], old_price=row["old_price"], seen_at=row["seen_at"], from_mcp=row["from_mcp"],
        winner_source=row["winner_source"], conditional_offer=row["conditional_offer"],
        unit_price_unit=row["unit_price_unit"], package=document("package"),
        public_quantity=None if quantity is None else DailyQuantityOffer(quantity["text"], tuple(
            DailyQuantityTerm(term["kind"], term["unit"], decimal(term["threshold"]), term["max_bundles"])
            for term in quantity["terms"]
        )),
        quantity_terms=tuple(QuantityTier(
            minimum=Decimal(tier["minimum"]), maximum=decimal(tier["maximum"]), step=Decimal(tier["step"]),
            unit=tier["unit"], pack_size=Decimal(tier["pack_size"]), price=Decimal(tier["price"]), mode=tier["mode"],
        ) for tier in document("quantity_terms")),
    )
    return DailyPoint(row["product_key"], row["scope_id"], facts, row["watch_seen"], row["catalog_seen"],
                      archive_source=row["archive_source"])


def _daily_record(key: DailyKey, point: DailyPoint) -> tuple:
    facts = point.facts
    qty = facts.public_quantity
    return (
        *key, facts.price, facts.old_price, facts.seen_at, facts.from_mcp, facts.winner_source,
        facts.conditional_offer, facts.unit_price_unit, dict(facts.package) if facts.package is not None else None,
        None if qty is None else {"text": qty.text, "terms": [
            {"kind": term.kind, "unit": term.unit, "threshold": str(term.threshold) if term.threshold is not None else None,
             "max_bundles": term.max_bundles} for term in qty.terms
        ]},
        # asyncpg сприймає вкладені списки як додатковий вимір масиву PostgreSQL.
        json.dumps([{"minimum": str(t.minimum), "maximum": str(t.maximum) if t.maximum is not None else None,
                     "step": str(t.step), "unit": t.unit, "pack_size": str(t.pack_size), "price": str(t.price),
                     "mode": t.mode} for t in facts.quantity_terms]) if facts.quantity_terms else "[]",
        point.archive_source, point.watch_seen, point.catalog_seen, True,
    )


async def write_page(
    connection: Connection, points: Iterable[DailyPoint], *, retention_day: date,
) -> WriteResult:
    """Злити денні точки пакетно; повернути ключі конфліктів і прострочень.

    Виконавець надає транзакцію READ COMMITTED, наявні products і поточну київську дату.
    Строк перевіряється лише після OR усіх членств, зокрема за конфлікту фактів.
    """
    by_key: dict[DailyKey, list[DailyPoint]] = defaultdict(list)
    for point in points:
        by_key[point.key].append(point)
    if not by_key:
        return WriteResult()

    keys = tuple(zip(*by_key, strict=True))
    # Рядка ще може не бути. Усі внески серіалізуємо за ключем, а однаковий
    # порядок замків — навіть для сторінок, які частково перетинаються.
    await connection.execute(f"""
        SELECT pg_advisory_xact_lock(lock_id)
        FROM (
            SELECT DISTINCT hashtextextended(jsonb_build_array('daily_history', current_schema(),
                                    product_key, scope_id, day - DATE '0001-01-01')::text, 0) AS lock_id
            FROM {_KEY_ROWS}
        ) locks ORDER BY lock_id
        """, *keys)
    rows = await connection.fetch(f"""
        SELECT product_key, scope_id, day, {_DAILY_COLUMNS}
        FROM {_KEY_ROWS} JOIN prices USING (product_key, scope_id, day)
        ORDER BY product_key, scope_id, day
        FOR UPDATE OF prices
        """, *keys)
    existing = {(row["product_key"], row["scope_id"], row["day"]): _daily_point(row) for row in rows}

    conflicts = []
    records = []
    for key, incoming in by_key.items():
        previous = point = existing.get(key)
        conflict = False
        for contribution in incoming:
            merged = merge_daily(point, contribution)
            point = merged.point
            conflict |= merged.conflict
        if conflict:
            conflicts.append(key)
        if point != previous:
            records.append(_daily_record(key, point))
        elif key[2] < retention_day:
            # Повтор може стосуватися точки, якої ще не прибрало фонове очищення.
            records.append((*key, *_UNCHANGED_FACTS, point.watch_seen, point.catalog_seen, False))

    if not records:
        return WriteResult(conflicts=tuple(sorted(conflicts)))
    assignments = ", ".join(f"{field} = EXCLUDED.{field}" for field in _DAILY_FIELDS)
    expired = await connection.fetch(f"""
        WITH classified AS (
            SELECT merged.*, {retained_sql('$18', row='merged')} AS retained
            FROM unnest($1::text[], $2::text[], $3::date[], $4::numeric[], $5::numeric[],
                        $6::timestamptz[], $7::boolean[], $8::text[], $9::text[], $10::text[],
                        $11::jsonb[], $12::jsonb[], $13::text[]::jsonb[], $14::text[],
                        $15::boolean[], $16::boolean[], $17::boolean[])
                AS merged(product_key, scope_id, day, {_DAILY_COLUMNS}, changed)
        ), saved AS (
            INSERT INTO prices (product_key, scope_id, day, {_DAILY_COLUMNS})
            SELECT product_key, scope_id, day, {_DAILY_COLUMNS} FROM classified WHERE retained AND changed
            ON CONFLICT (product_key, scope_id, day) DO UPDATE SET {assignments}
        )
        SELECT product_key, scope_id, day FROM classified WHERE NOT retained ORDER BY product_key, scope_id, day
        """, *zip(*records, strict=True), retention_day)
    return WriteResult(tuple(sorted(conflicts)), tuple(tuple(row) for row in expired))
