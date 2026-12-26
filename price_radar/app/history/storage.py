"""SQL власника історії; транзакцію й пул надає виконавець сторінки."""

import json
from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from decimal import Decimal

from asyncpg import Connection

from ..analysis import PricePoint, history_window_start
from ..package_history import observation_package
from ..providers.base import Offer
from ..settings import HISTORY_RETENTION, PACKAGE_HISTORY
from .contract import DailyFacts, DailyKey, DailyPoint, DailyQuantityOffer, DailyQuantityTerm, QuantityTier, merge_daily

HISTORY_DAYS_SQL = (
    f"(SELECT NULLIF(value, '\"{HISTORY_RETENTION.default}\"'::jsonb)::int "
    f"FROM settings WHERE key = 'policy.{HISTORY_RETENTION.key}')"
)
PACKAGE_HISTORY_SQL = (
    f"COALESCE((SELECT value::boolean FROM settings WHERE key = 'policy.{PACKAGE_HISTORY.key}'), false)"
)

_DAILY_FIELDS = ("price", "old_price", "seen_at", "from_mcp", "winner_source", "conditional_offer", "unit_price_unit",
                 "package", "public_quantity", "quantity_terms", "watch_seen", "catalog_seen")
_DAILY_COLUMNS = ", ".join(_DAILY_FIELDS)
_KEY_ROWS = "unnest($1::text[], $2::text[], $3::date[]) AS keys(product_key, scope_id, day)"


def history_start_sql(day: str) -> str:
    # За відсутності строку (NULL) LEAST обирає найранішу дату Python.
    return f"{day}::date - LEAST({HISTORY_DAYS_SQL} - 1, {day}::date - DATE '0001-01-01')"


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

    quantity = row["public_quantity"]
    facts = DailyFacts(
        price=row["price"], old_price=row["old_price"], seen_at=row["seen_at"], from_mcp=row["from_mcp"],
        winner_source=row["winner_source"], conditional_offer=row["conditional_offer"],
        unit_price_unit=row["unit_price_unit"], package=row["package"],
        public_quantity=None if quantity is None else DailyQuantityOffer(quantity["text"], tuple(
            DailyQuantityTerm(term["kind"], term["unit"], decimal(term["threshold"]), term["max_bundles"])
            for term in quantity["terms"]
        )),
        quantity_terms=tuple(QuantityTier(
            minimum=Decimal(tier["minimum"]), maximum=decimal(tier["maximum"]), step=Decimal(tier["step"]),
            unit=tier["unit"], pack_size=Decimal(tier["pack_size"]), price=Decimal(tier["price"]), mode=tier["mode"],
        ) for tier in row["quantity_terms"]),
    )
    return DailyPoint(row["product_key"], row["scope_id"], facts, row["watch_seen"], row["catalog_seen"])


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
        point.watch_seen, point.catalog_seen,
    )


async def write_page(connection: Connection, points: Iterable[DailyPoint]) -> tuple[DailyKey, ...]:
    """Злити денні точки пакетно; повернути ключі конфліктів, не змінюючи їхні пакети.

    Виконавець надає транзакцію READ COMMITTED та забезпечує наявність products.
    Членства об'єднуються і для конфліктів; рішення про строки належить сховищу.
    """
    by_key: dict[DailyKey, list[DailyPoint]] = defaultdict(list)
    for point in points:
        by_key[point.key].append(point)
    if not by_key:
        return ()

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

    if records:
        assignments = ", ".join(f"{field} = EXCLUDED.{field}" for field in _DAILY_FIELDS)
        await connection.execute(f"""
            INSERT INTO prices (product_key, scope_id, day, {_DAILY_COLUMNS})
            SELECT * FROM unnest($1::text[], $2::text[], $3::date[], $4::numeric[], $5::numeric[],
                                 $6::timestamptz[], $7::boolean[], $8::text[], $9::text[], $10::text[],
                                 $11::jsonb[], $12::jsonb[], $13::text[]::jsonb[], $14::boolean[], $15::boolean[])
            ON CONFLICT (product_key, scope_id, day) DO UPDATE SET {assignments}
            """, *zip(*records, strict=True))
    return tuple(sorted(conflicts))


async def prune_before(connection: Connection, day: date) -> None:
    """Прибрати прострочені точки в транзакції зміни політики."""
    await connection.execute("DELETE FROM prices WHERE day < $1 AND NOT catalog_seen", day)


def history_query(
    product_key: str, scope_id: str, today: date, days: int | None, *, retention_day: date,
    include_package: bool, public_as_of: datetime | None, include_facts: bool = False,
) -> tuple[str, tuple]:
    package = f", CASE WHEN {PACKAGE_HISTORY_SQL} THEN package END AS package" if include_package else ""
    facts = (", seen_at, from_mcp, winner_source, watch_seen, catalog_seen, conditional_offer, unit_price_unit,"
             " public_quantity, quantity_terms") if include_facts else ""
    public_filter = "AND NOT from_mcp AND seen_at <= $6" if public_as_of is not None else ""
    params = (product_key, scope_id, history_window_start(today, days), retention_day, today)
    return f"""
        SELECT day, price, old_price{package}{facts} FROM prices
        WHERE product_key = $1 AND scope_id = $2
          AND day >= $3 AND day <= $5
          AND (catalog_seen OR day >= {history_start_sql('$4')})
          {public_filter}
        ORDER BY day
        """, params + (public_as_of,) if public_as_of is not None else params


async def read_public_batch(
    connection: Connection, scopes: Iterable[tuple[str, str]], today: date, days: int, now: datetime,
) -> dict[tuple[str, str], list[PricePoint]]:
    """Читати попередні публічні дні для аналізу однією вибіркою без повторів області."""
    keys = set(scopes)
    if not keys:
        return {}
    rows = await connection.fetch(f"""
        SELECT h.product_key, h.scope_id, h.day, h.price, h.old_price
        FROM unnest($1::text[], $2::text[]) AS s(product_key, scope_id)
        JOIN prices h USING (product_key, scope_id)
        WHERE NOT h.from_mcp AND h.day >= $5 AND h.day < $3 AND h.seen_at <= $4
          AND (h.catalog_seen OR h.day >= {history_start_sql('$3')})
        ORDER BY h.day
        """, *zip(*keys, strict=True), today, now, history_window_start(today, days))
    histories = defaultdict(list)
    for row in rows:
        histories[row["product_key"], row["scope_id"]].append(
            {"day": row["day"], "price": row["price"], "old_price": row["old_price"]}
        )
    return histories
