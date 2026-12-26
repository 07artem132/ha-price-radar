"""Публічні картки для архіву та блокування їхніх ключів для власної історії."""

from collections.abc import AsyncIterator, Sequence

from asyncpg import Connection, Record


async def iter_archive_products(connection: Connection) -> AsyncIterator[Record]:
    async for row in connection.cursor("""
        SELECT product_key, chain, product_id, title, brand, ean, size_value, size_unit,
               url, image, category, last_seen
        FROM products ORDER BY product_key
        """, prefetch=128):
        yield row


async def lock_products_for_history(connection: Connection, keys: Sequence[str]) -> None:
    # Для існуючого SKU цей замок серіалізує і створення його першої денної точки.
    # Порядок збігається з Python Unicode для збережених у UTF-8 ключів.
    await connection.execute("""
        SELECT product_key FROM products WHERE product_key = ANY($1::text[])
        ORDER BY product_key COLLATE "C" FOR NO KEY UPDATE
        """, keys)


async def restore_archive_products(connection: Connection, cards: Sequence[str]) -> int:
    return await connection.fetchval("""
        WITH written AS (
            INSERT INTO products (
                chain, product_id, title, title_norm, norm_version, brand, ean, size_value, size_unit,
                url, image, category, last_seen
            )
            SELECT chain, product_id, title, title_norm, 1, brand, ean, size_value, size_unit,
                   url, image, category, last_seen
            FROM jsonb_to_recordset($1::text::jsonb) AS card (
                product_key text, chain text, product_id text, title text, title_norm text, brand text,
                ean text, size_value numeric, size_unit text, url text, image text, category text, last_seen timestamptz
            )
            ORDER BY product_key COLLATE "C"
            ON CONFLICT (product_key) DO UPDATE SET
                title = EXCLUDED.title, title_norm = EXCLUDED.title_norm, norm_version = EXCLUDED.norm_version,
                brand = EXCLUDED.brand, ean = EXCLUDED.ean, size_value = EXCLUDED.size_value,
                size_unit = EXCLUDED.size_unit, url = COALESCE(NULLIF(EXCLUDED.url, ''), products.url),
                image = EXCLUDED.image, category = EXCLUDED.category, last_seen = EXCLUDED.last_seen
            WHERE products.last_seen < EXCLUDED.last_seen
            RETURNING 1
        )
        SELECT count(*) FROM written
        """, "[" + ",".join(cards) + "]")
