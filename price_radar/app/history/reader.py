"""Пакетне й потокове читання єдиної денної історії D2."""

from collections import defaultdict
from collections.abc import AsyncIterator, Collection, Set
from datetime import date, datetime
from typing import Literal

from asyncpg import Connection, Record

from ..analysis import PricePoint, history_window_start
from .contract import DailyPoint
from .retention import CATALOG_DAYS_SQL, HISTORY_DAYS_SQL, retained_sql
from .storage import PACKAGE_HISTORY_SQL, _DAILY_FIELDS, _daily_point

ScopeKey = tuple[str, str]
PriceClass = Literal["watch", "catalog"]
_CLASS_FILTERS = {"watch": "AND h.watch_seen", "catalog": "AND h.catalog_seen"}
_PUBLIC_FACT = "NOT h.from_mcp AND h.winner_source <> 'unknown'"
_ARCHIVE_FIELDS = ", ".join(f"h.{field}" for field in _DAILY_FIELDS)
_HTTP_FACTS = """, h.seen_at, h.from_mcp, h.winner_source, h.watch_seen, h.catalog_seen,
                    h.conditional_offer, h.unit_price_unit, h.public_quantity, h.quantity_terms"""


def _scope_query(
    scopes: Collection[ScopeKey], today: date, days: int | None, *, retention_day: date,
    public_as_of: datetime | None, completed_only: bool, select: str, price_class: PriceClass | None = None,
) -> tuple[str, tuple]:
    keys, areas = zip(*scopes, strict=True)
    params = (keys, areas, history_window_start(today, days), retention_day, today)
    public = f"AND {_PUBLIC_FACT} AND h.seen_at <= $6" if public_as_of is not None else ""
    membership = _CLASS_FILTERS[price_class] if price_class is not None else ""
    upper = "<" if completed_only else "<="
    return f"""
        SELECT {select}
        FROM unnest($1::text[], $2::text[]) AS wanted(product_key, scope_id)
        JOIN prices h USING (product_key, scope_id)
        WHERE h.day >= $3 AND h.day {upper} $5 AND {retained_sql('$4', row='h')}
          {public} {membership}
        ORDER BY h.product_key, h.scope_id, h.day
        """, params + (public_as_of,) if public_as_of is not None else params


async def read_batch(
    connection: Connection, scopes: Collection[ScopeKey], today: date, days: int | None, *,
    retention_day: date, public_as_of: datetime | None = None, completed_only: bool = False,
    price_class: PriceClass | None = None,
) -> dict[ScopeKey, list[PricePoint]]:
    """Будь-яка кількість пар одним SELECT; відсутні пари не мають штучних точок."""
    if not scopes:
        return {}
    unique_scopes = scopes if isinstance(scopes, Set) else set(scopes)
    sql, params = _scope_query(unique_scopes, today, days, retention_day=retention_day, public_as_of=public_as_of,
                               completed_only=completed_only, price_class=price_class,
                               select="h.product_key, h.scope_id, h.day, h.price, h.old_price")
    histories = defaultdict(list)
    for row in await connection.fetch(sql, *params):
        histories[row["product_key"], row["scope_id"]].append(
            {"day": row["day"], "price": row["price"], "old_price": row["old_price"]}
        )
    return histories


async def iter_scope(
    connection: Connection, scope: ScopeKey, today: date, days: int | None, *, retention_day: date,
    include_package: bool = False, public_as_of: datetime | None = None, include_facts: bool = False,
    price_class: PriceClass | None = None,
) -> AsyncIterator[PricePoint]:
    """Потокова проєкція однієї області для графіка й HTTP в транзакції викликача."""
    select = "h.day, h.price, h.old_price, h.archive_source"
    if include_package:
        select += f", CASE WHEN {PACKAGE_HISTORY_SQL} THEN h.package END AS package"
    if include_facts:
        select += _HTTP_FACTS
    sql, params = _scope_query((scope,), today, days, retention_day=retention_day, public_as_of=public_as_of,
                               completed_only=False, price_class=price_class, select=select)
    async for row in connection.cursor(sql, *params):
        point = dict(row)
        if point["archive_source"] is None:
            del point["archive_source"]
        else:
            point["origin"] = "B"
        yield point


async def iter_archive(
    connection: Connection, *, today: date, product_keys: Collection[str] | None = None,
) -> AsyncIterator[DailyPoint]:
    """Лише власні видимі факти, у порядку ключа D2; транзакцію надає експорт.

    None не обмежує товари; порожня вибірка не потребує запиту.
    Пакет факту неподільний; списком полів зовнішнього JSONL володіє формат архіву.
    """
    if product_keys is not None and not product_keys:
        return
    products = "AND h.product_key = ANY($2::text[])" if product_keys is not None else ""
    params = (today, list(product_keys)) if product_keys is not None else (today,)
    async for row in connection.cursor(f"""
        SELECT h.product_key, h.scope_id, {_ARCHIVE_FIELDS}
        FROM prices h
        WHERE h.day <= $1 AND {retained_sql('$1', row='h')} {products}
        ORDER BY h.product_key, h.scope_id, h.day
        """, *params):
        yield _daily_point(row)


async def scope_retention_days(connection: Connection, scope: ScopeKey, now: datetime, today: date) -> int | None:
    """Горизонт публічної панелі; каталог може подовжити або замінити горизонт стежень."""
    visible = (f"h.product_key = $1 AND h.scope_id = $2 AND h.day <= $4 AND h.seen_at <= $3"
               f" AND {_PUBLIC_FACT} AND {retained_sql('$4', row='h')}")
    return await connection.fetchval(f"""
        WITH limits AS (SELECT {HISTORY_DAYS_SQL} AS watch, {CATALOG_DAYS_SQL} AS catalog)
        SELECT CASE
            WHEN watch IS NOT DISTINCT FROM catalog THEN watch
            WHEN NOT EXISTS (SELECT FROM prices h WHERE h.catalog_seen AND {visible}) THEN watch
            WHEN NOT EXISTS (SELECT FROM prices h WHERE h.watch_seen AND {visible}) THEN catalog
            WHEN watch IS NULL OR catalog IS NULL THEN NULL
            ELSE GREATEST(watch, catalog) END
        FROM limits
        """, *scope, now, today)


async def package_watches(connection: Connection, product_key: str | None, today: date) -> list[Record]:
    """Знайти доступні області для списку фасувань одним груповим запитом."""
    return await connection.fetch(f"""
        WITH watched AS (
            SELECT p.product_key, p.title, p.chain FROM products p
            WHERE ($2::text IS NULL OR p.product_key = $2) AND EXISTS (
                SELECT FROM watch_products wp JOIN watches w ON w.id = wp.watch_id
                WHERE wp.product_key = p.product_key AND wp.role <> 'excluded' AND NOT w.dismissed
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
            )
        ), areas AS (
            SELECT DISTINCT h.product_key, h.scope_id
            FROM watched w JOIN prices h USING (product_key)
            WHERE h.day <= $1 AND {retained_sql('$1', row='h')}
        )
        SELECT w.product_key, w.title, COALESCE(array_agg(jsonb_build_object('id', a.scope_id, 'label',
            CASE WHEN a.scope_id = '*' THEN 'Мережа в цілому' ELSE COALESCE(s.name, a.scope_id) END)
            ORDER BY a.scope_id) FILTER (WHERE a.scope_id IS NOT NULL), '{{}}'::jsonb[]) AS scopes
        FROM watched w LEFT JOIN areas a USING (product_key)
        LEFT JOIN stores s ON s.chain = w.chain AND s.store_id = a.scope_id
        GROUP BY w.product_key, w.title ORDER BY w.title, w.product_key
        """, today, product_key)


async def read_package_rows(connection: Connection, key: str, scope: str, today: date) -> list[Record]:
    """Власні версії фасування та пов'язані історичні GTIN тієї самої області."""
    visible = f"h.scope_id = $2 AND h.day <= $3 AND {retained_sql('$3', row='h')}"
    return await connection.fetch(f"""
        WITH history AS (
            SELECT h.product_key, h.day, h.price, h.package FROM prices h
            WHERE h.product_key = $1 AND {visible}
        ), families AS (
            SELECT DISTINCT package->>'family' AS family FROM history WHERE package->>'family' IS NOT NULL
        ), matching_gtins AS (
            SELECT DISTINCT h.package->>'gtin' AS gtin
            FROM families JOIN prices h ON h.package->>'family' = families.family
            JOIN products p ON p.product_key = h.product_key
            WHERE {visible} AND p.chain = split_part($1, ':', 1)
        )
        SELECT * FROM history
        UNION ALL
        SELECT h.product_key, h.day, h.price, h.package
        FROM matching_gtins JOIN prices h ON h.package->>'gtin' = matching_gtins.gtin
        JOIN products p ON p.product_key = h.product_key
        WHERE {visible} AND h.product_key <> $1 AND p.chain = split_part($1, ':', 1)
        ORDER BY day, product_key
        """, key, scope, today)
