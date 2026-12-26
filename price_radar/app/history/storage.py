"""SQL власника історії; транзакцію й пул надає виконавець сторінки."""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime

from asyncpg import Connection

from ..analysis import PricePoint, history_window_start
from ..package_history import observation_package
from ..providers.base import Offer
from ..settings import HISTORY_RETENTION, PACKAGE_HISTORY
from .contract import DailyFacts, DailyKey, DailyPoint, DailyQuantityOffer

HISTORY_DAYS_SQL = (
    f"(SELECT NULLIF(value, '\"{HISTORY_RETENTION.default}\"'::jsonb)::int "
    f"FROM settings WHERE key = 'policy.{HISTORY_RETENTION.key}')"
)
PACKAGE_HISTORY_SQL = (
    f"COALESCE((SELECT value::boolean FROM settings WHERE key = 'policy.{PACKAGE_HISTORY.key}'), false)"
)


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


async def write_page(connection: Connection, points: Iterable[DailyPoint]) -> None:
    """Записати денні ключі одним запитом у транзакції виконавця.

    До міграції D2 сховище приймає лише спостереження стежень і відтворює
    чинний пріоритет: публічна ціна, новіший момент, останній запис за нічиєї.
    """
    winners: dict[DailyKey, DailyFacts] = {}
    for point in points:
        if not point.watch_seen or point.catalog_seen or point.facts.winner_source != "watch":
            raise ValueError("legacy_history_requires_watch_observation")
        facts = point.facts
        key = point.key
        previous = winners.get(key)
        if previous is None or (not facts.from_mcp, facts.seen_at) >= (not previous.from_mcp, previous.seen_at):
            winners[key] = facts
    if not winners:
        return
    records = ((*key, facts.price, facts.old_price, facts.seen_at, facts.from_mcp,
                dict(facts.package) if facts.package is not None else None) for key, facts in winners.items())
    await connection.execute(f"""
        INSERT INTO prices (product_key, scope_id, day, price, old_price, seen_at, from_mcp, package)
        SELECT product_key, scope_id, day, price, old_price, seen_at, from_mcp,
               CASE WHEN {PACKAGE_HISTORY_SQL} THEN package END
        FROM unnest($1::text[], $2::text[], $3::date[], $4::numeric[], $5::numeric[],
                    $6::timestamptz[], $7::boolean[], $8::jsonb[])
             AS p(product_key, scope_id, day, price, old_price, seen_at, from_mcp, package)
        ORDER BY product_key, scope_id, day
        ON CONFLICT (product_key, scope_id, day) DO UPDATE SET
            price = EXCLUDED.price, old_price = EXCLUDED.old_price, seen_at = EXCLUDED.seen_at,
            from_mcp = EXCLUDED.from_mcp, package = EXCLUDED.package
        WHERE (prices.from_mcp AND NOT EXCLUDED.from_mcp)
           OR (prices.from_mcp = EXCLUDED.from_mcp AND prices.seen_at <= EXCLUDED.seen_at)
    """, *zip(*records, strict=True))


async def prune_before(connection: Connection, day: date) -> None:
    """Прибрати прострочені точки в транзакції зміни політики."""
    await connection.execute("DELETE FROM prices WHERE day < $1", day)


def history_query(
    product_key: str, scope_id: str, today: date, days: int | None, *, retention_day: date,
    include_package: bool, public_as_of: datetime | None,
) -> tuple[str, tuple]:
    package = f", CASE WHEN {PACKAGE_HISTORY_SQL} THEN package END AS package" if include_package else ""
    public_filter = "AND NOT from_mcp AND seen_at <= $6" if public_as_of is not None else ""
    params = (product_key, scope_id, history_window_start(today, days), retention_day, today)
    return f"""
        SELECT day, price, old_price{package} FROM prices
        WHERE product_key = $1 AND scope_id = $2
          AND day >= GREATEST($3::date, {history_start_sql('$4')}) AND day <= $5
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
        WHERE NOT h.from_mcp AND h.day >= GREATEST($5::date, {history_start_sql('$3')})
          AND h.day < $3 AND h.seen_at <= $4
        ORDER BY h.day
        """, *zip(*keys, strict=True), today, now, history_window_start(today, days))
    histories = defaultdict(list)
    for row in rows:
        histories[row["product_key"], row["scope_id"]].append(
            {"day": row["day"], "price": row["price"], "old_price": row["old_price"]}
        )
    return histories
