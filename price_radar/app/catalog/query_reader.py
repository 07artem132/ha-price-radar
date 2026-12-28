"""Читання каталогу у спільному знімку власників без HTTP провайдерам."""

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from typing import cast

from asyncpg import Connection

from ..analysis import REFERENCE_DAYS, evaluate
from ..clock import KYIV, Clock
from ..db import Database
from ..history.reader import read_batch
from ..product_priorities import read_priority_context
from ..providers.base import Offer, Registry, Stock
from ..settings import PRODUCTS_ENABLED, PolicyRegistry

from .enrichment import ENRICHMENT_SCHEMA, annotate_page
from .query import CatalogField, CatalogPage, CatalogQuery, CatalogReadContext, CatalogRevisions, Order, catalog_query
from .query_sources import CANDIDATE_SQL
from .runs import Runs, Selection
from .targets import publication_targets
from .taxonomy import _PROVIDER_CATEGORIES


_CATEGORY_MAP = json.dumps(_PROVIDER_CATEGORIES, ensure_ascii=False, separators=(',', ':'))
_STORES = """
    SELECT s.chain, s.store_id, s.name, ss.catalog_revision
    FROM store_selection ss JOIN stores s USING (chain, store_id)
    WHERE s.chain = ANY($1::text[]) AND s.gone_at IS NULL
    ORDER BY s.chain, s.store_id
"""
_FIELDS = """
    SELECT f.key, f.category, f.title, f.kind, f.unit, f.basis, f.minimum, f.maximum, f.filters,
           coalesce(d.choices, '{}'::jsonb) AS choices
    FROM catalog_registry_state s
    JOIN catalog_registry_fields f ON f.version = s.active_version
    LEFT JOIN LATERAL (
        SELECT jsonb_object_agg(v.key, v.title ORDER BY v.key) AS choices
        FROM catalog_registry_values v WHERE (v.version,v.field) = (f.version,f.key)
    ) d ON true
    WHERE s.singleton
    ORDER BY f.category COLLATE "C", f.key COLLATE "C"
"""
_PROMOS = """
    SELECT s.chain, s.price_scope, o.store_id, o.product_key, o.price, o.old_price,
           o.stock, o.seen_at, o.promo_from, o.promo_until, o.promotion_ends_at, c.title, c.url
    FROM jsonb_to_recordset($2::text::jsonb) AS s(chain text, store_id text, price_scope text)
    JOIN offers o USING (store_id)
    JOIN products p ON (p.product_key,p.chain) = (o.product_key,s.chain)
    JOIN catalog_cards c ON (c.product_key,c.content_hash) = (o.product_key,o.card_hash)
    WHERE o.price_origin = 'public' AND o.price > 0
      AND (o.old_price > o.price OR EXISTS (
          SELECT FROM prices h WHERE h.product_key = o.product_key
            AND h.scope_id = CASE WHEN s.price_scope = 'chain' THEN '*' ELSE o.store_id END
            AND h.day >= $3 AND h.day < $4))
      AND o.seen_at > $1::timestamptz - interval '24 hours' AND o.seen_at <= $1
      AND (coalesce(o.promotion_ends_at, (o.promo_until + 1)::timestamp AT TIME ZONE 'Europe/Kyiv') > $1
           OR (o.promotion_ends_at IS NULL AND o.promo_until IS NULL))

    ORDER BY o.product_key, o.store_id
"""


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


async def _evaluate_promos(conn: Connection, stores: str, now: datetime, selection: Selection) -> list[dict]:
    today = now.astimezone(KYIV).date()
    results = []
    cursor = await conn.cursor(_PROMOS, now, stores, today - timedelta(days=REFERENCE_DAYS * 2), today)
    while batch := await cursor.fetch(128):
        histories = await read_batch(conn, {(row['product_key'], '*' if row['price_scope'] == 'chain' else row['store_id'])
                                            for row in batch}, today, REFERENCE_DAYS * 2, retention_day=today,
                                     public_as_of=now, completed_only=True)
        for row in batch:
            offer = Offer(row['chain'], row['store_id'], row['price_scope'], row['product_key'].partition(':')[2],
                          row['title'], row['price'], row['url'], cast(Stock, row['stock']), row['seen_at'],
                          old_price=row['old_price'], promo_from=row['promo_from'], promo_until=row['promo_until'],
                          promotion_ends_at=row['promotion_ends_at'])
            threshold = selection.value('min_real_discount', row['chain'])
            ev = evaluate(offer, histories.get((row['product_key'], offer.scope_id), ()), today=today,
                          min_real_discount=threshold, show_promotion_evidence=selection.value('promotion_evidence_enabled'))
            results.append({'product_key': row['product_key'], 'store_id': row['store_id'], 'evaluation': {
                'min_real_discount': threshold,
                **({'promotion_evidence': ev.promotion_evidence} if ev.promotion_evidence is not None else {}),
                'verdict': ev.verdict, 'flags': ev.flags, 'reasons': ev.reasons, 'history_days': ev.history_days,
                **{key: float(value) if value is not None else None for key, value in (
                    ('score', ev.score), ('ref_price', ev.ref_price), ('min_price_90d', ev.min_price_90d),
                    ('pre_promo_min', ev.pre_promo_min), ('real_pct', ev.real_pct), ('claimed_pct', ev.claimed_pct))},
            }})
    return results


class CatalogQueries:
    def __init__(self, database: Database, policy: PolicyRegistry, clock: Clock, *, registry: Registry) -> None:
        self._db = database
        self._clock = clock
        self._runs = Runs(database, policy, clock)
        self._registry = registry

    async def query(self, query: CatalogQuery, *, owner: str | None = None) -> CatalogPage:
        async with self._db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
            now = self._clock.now().astimezone(UTC)
            selection = await self._runs.selection(conn)
            categories = selection.categories
            revisions = dict(await conn.fetch('SELECT domain, revision FROM catalog_query_revisions'))
            food, archive = await conn.fetchrow("""
                SELECT (SELECT revision FROM catalog_food_clock WHERE singleton),
                       (SELECT cards_revision FROM bootstrap_state WHERE singleton)
                """)
            fields = []
            operators = {'equals': ('eq',), 'range': ('gte', 'lte'), 'contains': ('contains',)}
            for row in await conn.fetch(_FIELDS):
                fields.append(CatalogField(row['category'], row['key'], row['title'], row['kind'],
                                           tuple(op for flag in row['filters'] for op in operators[flag]),
                                           row['choices'], row['minimum'], row['maximum'], unit=row['unit'], basis=row['basis']))
            enabled = selection.value(PRODUCTS_ENABLED.key)
            chains = self._registry.keys()
            selected_names = selection.value('chains')
            selected = await conn.fetch(_STORES, [chain for chain in chains if not selected_names or chain in selected_names]) if enabled else ()
            stores = [{'chain': row['chain'], 'chain_name': self._registry[row['chain']].name,
                       'store_id': row['store_id'], 'name': row['name']} for row in selected]
            source_stores = _json([{'chain': row['chain'], 'store_id': row['store_id'],
                                    'price_scope': self._registry[row['chain']].price_scope} for row in selected])
            targets = await publication_targets(conn, selection, now) if selected else []
            evaluations = _json(await _evaluate_promos(conn, source_stores, now, selection)) if selected else '[]'
            scope = defaultdict(list)
            for category in categories:
                scope[selection.scope.decide((category.key,))].append(category.key)
            archive_scope = _json({'restricted': selection.scope.restricted, 'allowed': scope['accepted'],
                                   'blocked': scope['excluded'],
                                   'enrich': selection.value('catalog_enrichment_enabled')})
            fingerprint = sha256(_json([enabled, selection.policy['revision'], selection.scope_hash,
                                       [(r['chain'], r['store_id'], r['name'], r['catalog_revision']) for r in selected],
                                       targets, sha256(evaluations.encode()).hexdigest()]).encode()).hexdigest()
            private = await read_priority_context(conn, owner) if owner is not None else None
            snapshot = CatalogReadContext(
                conn, CANDIDATE_SQL, CatalogRevisions(
                    generation=revisions['generation'], offers=revisions['offers'], availability=revisions['availability'],
                    watch=revisions['watch'], registry=f'{selection.registry_revision}:{food}:{revisions["identity"]}',
                    public_reviews=revisions['reviews'], archive=archive if query.include_archive else 0,
                    policy=fingerprint, profile=private.revision if private is not None else 0,
                ), tuple((row['chain'], row['store_id']) for row in selected), categories, fields, owner,
                tuple(private.hidden) if private is not None else (), private.weights if private is not None else {},
                cast(Order, private.order) if private is not None else 'default',
                (targets, source_stores, evaluations, _CATEGORY_MAP, archive_scope),
            )
            page = await catalog_query(query, snapshot, self._clock, now=now)
            if selection.value('catalog_enrichment_enabled') and self._db.schema_version >= ENRICHMENT_SCHEMA:
                await annotate_page(conn, selection, page['items'], now, labels=query.mode == 'recommendations')
            return {**page, 'enabled': enabled, 'stores': stores,
                    'categories': [{'key': c.key, 'title': c.title, 'parent': c.parent} for c in categories]}
