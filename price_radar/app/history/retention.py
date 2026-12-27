"""Спільна межа доступності й фонове очищення денних цін PostgreSQL."""

from datetime import date, datetime, timedelta

from asyncpg import Connection

from ..clock import KYIV
from ..settings import CATALOG_RETENTION, HISTORY_RETENTION, PolicyField

_ORPHAN_PRODUCT_SQL = """
    NOT EXISTS (SELECT FROM prices h WHERE h.product_key = p.product_key)
    AND NOT EXISTS (SELECT FROM watches w WHERE w.product_key = p.product_key)
    AND NOT EXISTS (SELECT FROM watch_products wp WHERE wp.product_key = p.product_key)
    AND NOT EXISTS (SELECT FROM purchases b WHERE b.product_key = p.product_key)
    AND NOT EXISTS (SELECT FROM product_bookmarks b WHERE b.product_key = p.product_key)
    AND NOT EXISTS (SELECT FROM local_cart_lines c WHERE c.product_key = p.product_key)
    AND NOT EXISTS (SELECT FROM recipe_query_memory q WHERE q.product_key = p.product_key)
    AND NOT EXISTS (
        SELECT FROM personal_offers o WHERE o.chain = p.chain AND o.product_key = p.product_key
    )
"""


def _limit_sql(field: PolicyField) -> str:
    return (f"(SELECT NULLIF(value, '\"{field.default}\"'::jsonb)::int "
            f"FROM settings WHERE key = 'policy.{field.key}')")


# Один ключ для запису й очищення. TimescaleDB не блокує стиснені рядки через FOR UPDATE.
DAILY_LOCK_SQL = """hashtextextended(jsonb_build_array('daily_history', current_schema(),
                                    product_key, scope_id, day - DATE '0001-01-01')::text, 0)"""

HISTORY_DAYS_SQL = _limit_sql(HISTORY_RETENTION)
CATALOG_DAYS_SQL = _limit_sql(CATALOG_RETENTION)


def _start_sql(day: str, limit: str) -> str:
    # NULL означає безстроково; LEAST також не дозволяє вийти за межі Python date.
    return f"({day})::date - LEAST({limit} - 1, ({day})::date - DATE '0001-01-01')"


def retained_sql(day: str, *, row: str) -> str:
    """Предикат для SQL-виразу дати зрізу й псевдоніма вже злитої денної точки."""
    watch = _start_sql(day, HISTORY_DAYS_SQL)
    catalog = _start_sql(day, CATALOG_DAYS_SQL)
    return (f"(({row}.watch_seen AND {row}.day >= {watch}) OR "
            f"({row}.catalog_seen AND {row}.day >= {catalog}))")


def _expired_candidates_sql(membership: str, bound: str, limit: str) -> str:
    return f"""
        SELECT p.product_key, p.scope_id, p.day FROM prices p
        WHERE {membership} AND p.day < {bound} AND NOT {retained_sql('$1', row='p')}
        ORDER BY p.day LIMIT ({limit})
        """


_WATCH_START_SQL = _start_sql("$1", HISTORY_DAYS_SQL)
_CATALOG_START_SQL = _start_sql("$1", CATALOG_DAYS_SQL)
# Окремий частковий індекс для кожного класу не змушує обходити безстрокові точки іншого класу.
_EXPIRED_WATCH_SQL = _expired_candidates_sql("p.watch_seen AND NOT p.catalog_seen", _WATCH_START_SQL, "$2::bigint")
_EXPIRED_CATALOG_SQL = _expired_candidates_sql(
    "p.catalog_seen AND NOT p.watch_seen", _CATALOG_START_SQL, "$2::bigint - (SELECT count(*) FROM watch_expired)"
)
_EXPIRED_SHARED_SQL = _expired_candidates_sql(
    "p.watch_seen AND p.catalog_seen", f"LEAST({_WATCH_START_SQL}, {_CATALOG_START_SQL})",
    "$2::bigint - (SELECT count(*) FROM watch_expired) - (SELECT count(*) FROM catalog_expired)",
)


async def _prune_prices(connection: Connection, today: date, size: int) -> int:
    async with connection.transaction():
        keys = await connection.fetch(f"""
            WITH watch_expired AS MATERIALIZED ({_EXPIRED_WATCH_SQL}),
                 catalog_expired AS MATERIALIZED ({_EXPIRED_CATALOG_SQL}),
                 shared_expired AS ({_EXPIRED_SHARED_SQL}),
                 expired AS MATERIALIZED (
                     SELECT * FROM watch_expired UNION ALL SELECT * FROM catalog_expired
                     UNION ALL SELECT * FROM shared_expired
                 )
            SELECT * FROM expired WHERE pg_try_advisory_xact_lock({DAILY_LOCK_SQL})
            """, today, size)
        if not keys:
            return 0
        # Після вибору кандидата й до захоплення ключа точка могла отримати
        # нове членство. Перевіряємо обидва строки на свіжому знімку READ COMMITTED.
        result = await connection.execute(f"""
            DELETE FROM prices p USING unnest($2::text[], $3::text[], $4::date[]) e(product_key, scope_id, day)
            WHERE (p.product_key, p.scope_id, p.day) = (e.product_key, e.scope_id, e.day)
                AND NOT {retained_sql('$1', row='p')}
            """, today, *zip(*keys, strict=True))
    return int(result.rsplit(" ", 1)[1])


async def prune_batch(
    connection: Connection, now: datetime, *, batch_size: int, stale_product_days: int,
) -> tuple[int, int]:
    """Фоновий пакет цін і сиріт; з’єднання має бути поза транзакцією."""
    removed_prices = await _prune_prices(connection, now.astimezone(KYIV).date(), batch_size)
    if stale_product_days >= now.date().toordinal():
        return removed_prices, 0
    cutoff = now - timedelta(days=stale_product_days)
    async with connection.transaction():
        keys = await connection.fetch(f"""
            SELECT p.product_key FROM products p
            WHERE p.last_seen < $1 AND {_ORPHAN_PRODUCT_SQL}
            ORDER BY p.last_seen, p.product_key LIMIT $2 FOR UPDATE OF p SKIP LOCKED
            """, cutoff, batch_size)
        if not keys:
            return removed_prices, 0
        # Окремий знімок після блокування батьків: FK міг отримати
        # посилання перед блокуванням, вже після початку SELECT.
        result = await connection.execute(f"""
            DELETE FROM products p WHERE p.product_key = ANY($1::text[]) AND {_ORPHAN_PRODUCT_SQL}
            """, [row["product_key"] for row in keys])
        return removed_prices, int(result.rsplit(" ", 1)[1])
