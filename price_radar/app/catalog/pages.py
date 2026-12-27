"""Одна підтверджена сторінка: облік джерела до D13, запис дозволеного після D13."""

from collections import Counter
from datetime import datetime
from hashlib import sha256

from asyncpg import Connection, Record

from ..clock import KYIV
from ..history.contract import DailyFacts, DailyPoint, DailyQuantityOffer
from ..history.storage import write_page
from ..package_history import observation_package
from ..product_store import remember_public_cards
from ..providers.base import Offer
from ..providers.catalog import CatalogPage
from .food_store import pin_food_registry, remember_offer_features
from .offer_projection import remember_public_display_keys
from .scope import CollectionScope
from .taxonomy import category_for


class IncompletePage(Exception):
    """Відкотити всю сторінку, не перемикати покоління."""


def _digest(value: str) -> bytes:
    return sha256(value.encode()).digest()


def _fingerprint(o: Offer) -> bytes:
    # Порівнюємо факти, а не час читання різних коренів або шлях до категорії.
    return _digest(repr((o.scope_id, o.title, o.brand, o.ean, o.size_value, o.size_unit, o.sale_kind,
                         o.pack_count, o.weighted, o.explicit_package, o.explicit_pack_count,
                         o.price, o.old_price, o.stock, o.stock_qty, o.unit_price, o.unit_price_unit,
                         o.conditional_offer, o.promo_from, o.promo_until, o.promotion_ends_at,
                         DailyQuantityOffer.from_public(o.public_quantity) if o.public_quantity else None)))


def _point(o: Offer, package: bool) -> DailyPoint:
    facts = DailyFacts(
        price=o.price, old_price=o.old_price, seen_at=o.seen_at, from_mcp=False, winner_source='catalog',
        conditional_offer=o.conditional_offer, unit_price_unit=o.unit_price_unit,
        package=observation_package(o, False) if package else None,
        public_quantity=DailyQuantityOffer.from_public(o.public_quantity) if o.public_quantity else None,
    )
    return DailyPoint(o.product_key, o.scope_id, facts, watch_seen=False, catalog_seen=True)


async def _receipt(conn: Connection, run: Record, page: CatalogPage, now: datetime) -> None:
    if (page.chain, page.store_id) != (run['chain'], run['store_id']) or any(
        (o.chain, o.store_id) != (page.chain, page.store_id) or o.personal
        for o in page.offers
    ):
        raise IncompletePage('wrong_scope')
    end = page.next_cursor is None
    seen = run['received'] + page.row_count
    if (page.total is not None and (seen > page.total or end != (seen == page.total))
            or run['pages'] and run['total'] != page.total):
        raise IncompletePage('total_changed')
    root = page.root or ''
    if root:
        previous = await conn.fetchrow("""
            SELECT sum(received) AS received, bool_or(root_done) AS done, min(root_total) AS total
            FROM catalog_pages WHERE run_id=$1 AND root=$2
        """, run['id'], root)
        count = (previous['received'] or 0) + page.row_count
        if (previous['done'] or page.root_total is None or count > page.root_total
                or page.root_done != (count == page.root_total) or end and not page.root_done
                or previous['total'] is not None and previous['total'] != page.root_total):
            raise IncompletePage('root_changed')
    if not page.row_count and not (end or root and page.root_done):
        raise IncompletePage('empty_page')
    ids = sorted(item.product_id for rows in (page.offers, page.skipped) for item in rows)
    if len(set(ids)) != page.row_count:
        raise IncompletePage('duplicate_sku')
    # Хеш сторінки, не перелік ідентифікаторів відкинутих позицій.
    saved = await conn.fetchval("""
        INSERT INTO catalog_pages (run_id, page, cursor_hash, content_hash, root, received,
                                   root_total, root_done, committed_at)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9) ON CONFLICT DO NOTHING RETURNING true
    """, run['id'], run['pages'] + 1, _digest(run['cursor'] or ''), _digest('\0'.join(ids)),
        root, page.row_count, page.root_total, page.root_done, now)
    if not saved or not end and await conn.fetchval(
        'SELECT true FROM catalog_pages WHERE run_id=$1 AND cursor_hash=$2', run['id'], _digest(page.next_cursor),
    ):
        raise IncompletePage('page_cycle')
    # Навіть невеликий зсув offset може повторити лише ОДИН відкинутий
    # товар: хеш усієї сторінки та членства дозволених SKU цього не виявлять.
    finished = end or (root and page.root_done)
    if ids and (run['pages'] or not finished):
        prefix = f"{run['id']}\0{root}\0"
        fingerprints = [_digest(prefix + sku)[:16] for sku in ids]
        inserted = await conn.fetchval("""
            WITH added AS (
                INSERT INTO catalog_page_fingerprints (run_id, root, fingerprint)
                SELECT $1, $2, unnest($3::bytea[]) ON CONFLICT DO NOTHING RETURNING 1
            ) SELECT count(*) FROM added
        """, run['id'], root, fingerprints)
        if inserted != len(ids):
            raise IncompletePage('duplicate_sku')
        if finished:
            await conn.execute("DELETE FROM catalog_page_fingerprints WHERE run_id=$1 AND root=$2", run['id'], root)
    if end and root and await conn.fetchval("""
        SELECT true FROM catalog_pages WHERE run_id=$1 GROUP BY root HAVING NOT bool_or(root_done) LIMIT 1
    """, run['id']):
        raise IncompletePage('missing_root')


async def _snapshot(conn, run_id, offers, versions, fingerprints, categories):
    def values(o):
        key = o.product_key
        review = None if o.review is None else {
            'source': o.chain, 'observed_at': o.seen_at.isoformat(), 'mean': float(o.review.mean), 'count': o.review.count,
        }
        return (key, versions[key], o.scope_id, categories[key], o.price, o.old_price, o.stock, o.stock_qty,
                o.unit_price, o.unit_price_unit, o.conditional_offer, o.promo_from, o.promo_until,
                o.promotion_ends_at, o.seen_at, review, fingerprints[key],
                o.public_quantity.to_record() if o.public_quantity is not None else None)

    await conn.execute("""
        INSERT INTO catalog_snapshot (run_id, product_key, card_hash, scope_id, category_keys, price, old_price,
            stock, stock_qty, unit_price, unit_price_unit, conditional_offer, promo_from, promo_until,
            promotion_ends_at, observed_at, review, fact_hash, public_quantity)
        SELECT $1, sku, card, scope, array_remove(ARRAY[category], NULL), price, old_price, stock, stock_qty,
               unit_price, price_unit, conditions, promo_from, promo_until, ends_at, observed_at, review, fact_hash, terms
        FROM unnest($2::text[], $3::text[], $4::text[], $5::text[], $6::numeric[], $7::numeric[],
                    $8::text[], $9::numeric[], $10::numeric[], $11::text[], $12::text[], $13::date[],
                    $14::date[], $15::timestamptz[], $16::timestamptz[], $17::jsonb[], $18::bytea[], $19::jsonb[])
             AS v(sku, card, scope, category, price, old_price, stock, stock_qty, unit_price, price_unit,
                  conditions, promo_from, promo_until, ends_at, observed_at, review, fact_hash, terms)
    """, run_id, *zip(*(values(o) for o in offers), strict=True))


async def commit_page(conn: Connection, run: Record, page: CatalogPage, scope: CollectionScope, *,
                      now: datetime, package: bool) -> None:
    """Під чинною орендою та блокуванням вибору. Порушення відкидає транзакцію, не лише рядок."""
    await _receipt(conn, run, page, now)
    counts = Counter()
    members = []
    categories = {}
    accepted = []
    for rows in (page.offers, page.skipped):
        for row in rows:
            category = category_for(page.chain, row.category)
            decision = scope.decide((category,))
            if decision != 'accepted':
                counts[decision] += 1
                continue
            key = f'{page.chain}:{row.product_id}'
            members.append(key)
            if isinstance(row, Offer):
                accepted.append(row)
                categories[key] = category
            else:
                counts['missing' if row.reason == 'no_price' else 'invalid'] += 1

    run_id = run['id']
    fresh = []
    if members:
        previous = {row['product_key']: row for row in await conn.fetch("""
            SELECT DISTINCT m.product_key, s.fact_hash, s.category_keys
            FROM catalog_members m LEFT JOIN catalog_snapshot s USING (run_id, product_key)
            WHERE m.run_id=$1 AND m.product_key=ANY($2::text[])
        """, run_id, members)}
        count = await conn.fetchval("""
            WITH inserted AS (
                INSERT INTO catalog_members (run_id, root, product_key)
                SELECT $1, $2, unnest($3::text[]) ON CONFLICT DO NOTHING RETURNING 1
            ) SELECT count(*) FROM inserted
        """, run_id, page.root or '', members)
        if count != len(members):
            raise IncompletePage('duplicate_sku')
        fingerprints = {o.product_key: _fingerprint(o) for o in accepted}
        for key, prior in previous.items():
            if fingerprints.get(key) != prior['fact_hash']:
                raise IncompletePage('conflicting_sku')
        fresh = [o for o in accepted if o.product_key not in previous]
        counts['duplicate_count'] = len(accepted) - len(fresh)
        if fresh:
            registry = await pin_food_registry(conn)
            versions = await remember_public_cards(conn, fresh)
            result = await write_page(conn, (_point(o, package) for o in fresh), retention_day=now.astimezone(KYIV).date())
            if result.conflicts or result.expired:
                raise IncompletePage('history_conflict')
            cards = [(o.product_key, versions[o.product_key], o) for o in fresh]
            await remember_public_display_keys(conn, cards)
            await remember_offer_features(conn, cards, observed_at=now, registry=registry)
            await _snapshot(conn, run_id, fresh, versions, fingerprints, categories)

    end = page.next_cursor is None
    reason = None
    if end:
        if run['unclassified'] + counts['unclassified']:
            reason = 'unclassified'
        elif run['invalid'] + counts['invalid']:
            reason = 'invalid_rows'
        elif not run['accepted'] and not fresh:
            reason = 'empty_catalog'
    await conn.execute("""
        UPDATE catalog_runs SET updated_at=$2, cursor=$3, total=$4, pages=pages+1,
            received=received+$5, accepted=accepted+$6, excluded=excluded+$7,
            unselected=unselected+$8, unclassified=unclassified+$9, missing=missing+$10,
            invalid=invalid+$11, duplicate_count=duplicate_count+$12, collected=$13,
            reason=$14, state=CASE WHEN $14::text IS NULL THEN 'running' ELSE 'incomplete' END,
            finished_at=CASE WHEN $14::text IS NOT NULL THEN $2::timestamptz END, retry_at=NULL
        WHERE id=$1
    """, run_id, now, page.next_cursor, page.total, page.row_count, len(fresh), counts['excluded'],
        counts['unselected'], counts['unclassified'], counts['missing'], counts['invalid'],
        counts['duplicate_count'], end, reason)
