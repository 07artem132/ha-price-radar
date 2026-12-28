"""Читання точних публічних пропозицій без пошуку, архіву чи обходу всього каталогу."""

from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime

from ..clock import Clock
from ..db import Database
from ..providers.base import Offer, PriceScope
from ..settings import PolicyRegistry
from .offer_projection import OBSERVED_ROWS_SQL
from .publication import publication_rows_sql
from .query_sql import RANKED_PRICES_SQL
from .runs import Runs
from .targets import publication_targets


@dataclass(frozen=True, slots=True)
class ExactOffer:
    offer: Offer
    valid_until: datetime | None  # Без чинної ціни картка придатна тільки для звірки товару.


_EXACT = f"""
WITH config AS (SELECT $1::timestamptz AS now), requested AS (
    SELECT q.* FROM unnest($3::text[], $4::text[], $5::text[], $6::text[]) q(chain, store_id, product_key, price_scope)
    JOIN store_selection USING (chain, store_id)
    JOIN stores USING (chain, store_id)
    JOIN products p ON (p.chain, p.product_key) = (q.chain, q.product_key)
    WHERE stores.gone_at IS NULL
), owner_rows AS (
    SELECT q.*, 'offers' AS source, o.card_hash, o.price, o.seen_at AS observed_at,
           NULL::timestamptz AS published_at, NULL::timestamptz AS publication_until, o.not_found_since,
           coalesce(o.promotion_ends_at, (o.promo_until + 1)::timestamp AT TIME ZONE 'Europe/Kyiv') AS promo_ends_at,
           o.stock, o.stock_qty
    FROM requested q JOIN offers o USING (product_key, store_id)
    WHERE o.price_origin = 'public'
    UNION ALL
    SELECT q.*, p.source, p.card_hash, p.price, p.observed_at, p.published_at,
           least(p.publication_until, p.published_at + interval '36 hours'), p.not_found_since,
           p.promo_ends_at, p.stock, p.stock_qty
    FROM requested q JOIN ({publication_rows_sql()}) p USING (chain, store_id, product_key)
    WHERE p.published_at + interval '36 hours' > $1
), eligible AS (
    SELECT chain, store_id, product_key, price_scope, source, card_hash, price, observed_at, published_at,
           publication_until, absence_at AS not_found_since, promo_ends_at, current_stock AS stock, current_qty AS stock_qty
    FROM ({OBSERVED_ROWS_SQL}) signals
), {RANKED_PRICES_SQL}
SELECT i.chain, i.store_id, i.price_scope, p.product_id, c.title, c.brand, c.ean, c.size_value, c.size_unit,
       c.sale_kind, c.pack_count, c.weighted, c.url, i.price, i.stock, i.stock_qty, i.observed_at AS seen_at,
       CASE WHEN i.visibility = 'live' THEN i.price_until END AS valid_until
FROM ranked_prices i JOIN products p USING (product_key)
JOIN catalog_cards c ON (c.product_key,c.content_hash) = (i.product_key,i.card_hash)
"""


async def exact_offers(database: Database, policy: PolicyRegistry, clock: Clock, now: datetime,
                       requested: Collection[tuple[str, str, str, PriceScope]]) -> dict[tuple[str, str, str], ExactOffer]:
    if not requested:
        return {}
    async with database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        selection = await Runs(database, policy, clock).selection(conn)
        targets = await publication_targets(conn, selection, now)
        rows = await conn.fetch(_EXACT, now, targets, *zip(*requested, strict=True))
    result = {}
    for row in rows:
        fields = dict(row)
        until = fields.pop("valid_until")
        offer = Offer(**fields)
        result[offer.chain, offer.store_id, offer.product_key] = ExactOffer(offer, until)
    return result
