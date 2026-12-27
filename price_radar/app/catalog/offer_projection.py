"""Точний публічний стан відсутності, спільний для читачів каталогу."""

from collections.abc import Sequence
from datetime import datetime

from asyncpg import Connection

from ..providers.base import Offer


async def record_public_absence(conn: Connection, product_key: str, store_id: str, now: datetime) -> None:
    """Зберегти явний негатив провайдера, навіть якщо звичайної ціни ще немає."""
    # Як і запис публічної ціни, спершу заблокувати товар. Пізній старий
    # негатив не повертає запис, який вже зняло новіше спостереження.
    if not await conn.fetchval("SELECT true FROM products WHERE product_key = $1 FOR NO KEY UPDATE", product_key):
        return
    await conn.execute("""
        INSERT INTO catalog_offer_absences (product_key, store_id, observed_at)
        SELECT $1, $2, $3
        WHERE NOT EXISTS (
            SELECT FROM offers o WHERE o.product_key = $1 AND o.store_id = $2
                AND o.price_origin = 'public' AND o.seen_at > $3
        )
        ON CONFLICT (product_key, store_id) DO UPDATE SET observed_at = EXCLUDED.observed_at
        WHERE catalog_offer_absences.observed_at < EXCLUDED.observed_at
        """, product_key, store_id, now)


async def clear_public_absences(conn: Connection, offers: Sequence[Offer], now: datetime) -> None:
    """Нове публічне спостереження скасовує попередній негатив того самого магазину."""
    await conn.execute("""
        DELETE FROM catalog_offer_absences a
        USING unnest($1::text[], $2::text[]) AS seen(product_key, store_id)
        JOIN offers o USING (product_key, store_id)
        WHERE (a.product_key, a.store_id) = (seen.product_key, seen.store_id)
            AND a.observed_at < $3 AND o.price_origin = 'public' AND o.seen_at > a.observed_at
        """, [offer.product_key for offer in offers], [offer.store_id for offer in offers], now)
