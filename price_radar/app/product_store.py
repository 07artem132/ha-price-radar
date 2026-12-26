"""Пакет публічних карток. Власник products не змінює стан пропозицій скану."""

from collections.abc import Sequence

from asyncpg import Connection

from .media import is_provider_cdn
from .providers.base import Offer


_ROWS = """
    SELECT * FROM unnest(
        $1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::text[],
        $7::numeric[], $8::text[], $9::text[], $10::text[], $11::text[], $12::timestamptz[]
    ) AS v(chain, product_id, title, title_norm, brand, ean, size_value, size_unit, url, image, category, last_seen)
"""


async def remember_public_cards(conn: Connection, offers: Sequence[Offer]) -> dict[str, str]:
    """Одна сторінка різних SKU. Серіалізуємося за ключами до запису денної історії."""
    if not offers:
        return {}
    columns = tuple(zip(*((
        o.chain, o.product_id, o.title, ' '.join(o.title.casefold().split()), o.brand, o.ean,
        o.size_value, o.size_unit, o.url, o.image if is_provider_cdn(o.image) else None,
        o.category, o.seen_at, o.sale_kind, o.pack_count, o.weighted, o.explicit_package, o.explicit_pack_count,
    ) for o in offers), strict=True))
    # Відсутній атрибут списку не стирає відомої інформації з картки магазину.
    # Розмірність і кількість оновлюються разом. Старіша сторінка не перемагає скан.
    await conn.execute(f"""
        WITH incoming AS ({_ROWS})
        INSERT INTO products AS p (
            chain, product_id, title, title_norm, norm_version, brand, ean, size_value, size_unit,
            url, image, category, last_seen
        ) SELECT chain, product_id, title, title_norm, 1, brand, ean, size_value, size_unit,
                 url, image, category, last_seen FROM incoming
          ORDER BY (chain || ':' || product_id) COLLATE "C"
        ON CONFLICT (product_key) DO UPDATE SET
            title = excluded.title, title_norm = excluded.title_norm, norm_version = excluded.norm_version,
            brand = COALESCE(excluded.brand, p.brand), ean = COALESCE(excluded.ean, p.ean),
            size_value = CASE WHEN excluded.size_unit IS NOT NULL AND excluded.size_value IS NOT NULL
                              THEN excluded.size_value ELSE p.size_value END,
            size_unit = CASE WHEN excluded.size_unit IS NOT NULL AND excluded.size_value IS NOT NULL
                             THEN excluded.size_unit ELSE p.size_unit END,
            url = excluded.url, image = COALESCE(excluded.image, p.image),
            category = COALESCE(excluded.category, p.category), last_seen = excluded.last_seen
        WHERE p.last_seen <= excluded.last_seen
    """, *columns[:12])
    # Знімок містить виключно факти цієї відповіді. Не переносимо на нього ані
    # відомого раніше фасування з products, ані характеристик іншої філії.
    versions = await conn.fetch("""
        SELECT chain || ':' || product_id, remember_catalog_card(
            chain || ':' || product_id, title, brand, ean, size_value, size_unit, url, image, category,
            sale_kind, pack_count, weighted, explicit_package, explicit_pack_count
        ) FROM unnest(
            $1::text[], $2::text[], $3::text[], $4::text[], $5::text[], $6::numeric[], $7::text[],
            $8::text[], $9::text[], $10::text[], $11::text[], $12::integer[], $13::boolean[],
            $14::boolean[], $15::integer[]
        ) AS v(chain, product_id, title, brand, ean, size_value, size_unit, url, image, category,
               sale_kind, pack_count, weighted, explicit_package, explicit_pack_count)
    """, *columns[:3], *columns[4:11], *columns[12:])
    return dict(versions)
