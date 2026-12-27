"""D9: відновлюваний відбір з публікацій й окремі атрибутовані докази без запису цін."""

import json
from datetime import timedelta
from hashlib import sha256
from uuid import UUID

from ..clock import KYIV, Clock
from ..db import Database
from ..http import catalog_attempt_budget
from ..media import ImageCache, is_provider_cdn
from ..reference.public import branch_price_checks
from .capacity import storage_gate
from .enrichment_source import OpenFoodFacts, SourceUnavailable, Variant
from .publication import visible_publications_sql
from .runs import Runs, Selection
from .targets import publication_targets
from .taxonomy import CATEGORIES, category_descendants

ENRICHMENT_SCHEMA = 55
_BATCH = 32
_LEASE = timedelta(minutes=2)
_SWEEP = timedelta(hours=1)
_RETRY = timedelta(hours=6)
_MISSING = timedelta(days=7)
_FRESH = timedelta(days=30)
_EVIDENCE_AGE = 3 * _FRESH
_SOURCE = 'open_food_facts'
_FOOD = category_descendants(CATEGORIES, ('dairy', 'eggs', 'meat', 'fish', 'produce', 'pantry'))
_VISIBLE = f'WITH visible AS ({visible_publications_sql()})'
_CARD = '''SELECT c.*, s.category_keys, s.run_id, s.review, p.chain, p.store_id,
                  s.observed_at, s.price AS snapshot_price,
                  s.scope_id=p.store_id AND s.stock IN ('in_stock','running_out')
                      AND s.old_price IS NULL AND s.conditional_offer IS NULL AND s.public_quantity IS NULL
                      AND s.promo_from IS NULL AND s.promo_until IS NULL AND s.promotion_ends_at IS NULL AS regular
           FROM visible p'''
_WRITE = '''
    INSERT INTO catalog_enrichment_evidence
        (subject, source, field, value_hash, value, url, ean, product_key, card_hash,
         confidence, observed_at, source_updated_at, valid_until)
    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)
    ON CONFLICT (subject, source, field, value_hash) DO UPDATE
    SET observed_at=EXCLUDED.observed_at, source_updated_at=EXCLUDED.source_updated_at, valid_until=EXCLUDED.valid_until,
        product_key=EXCLUDED.product_key, card_hash=EXCLUDED.card_hash, url=EXCLUDED.url
'''


class _Stopped(Exception):
    """Скан, політика або вичерпана квота зупинили саме цю роботу."""


def _encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def _subject(value) -> str:
    return sha256(_encode(value).encode()).hexdigest()


def _subjects(card, variant: Variant) -> tuple[str, str]:
    off = _subject((variant.ean, variant.brand, variant.title, str(variant.size.normalize()), variant.unit, 'uk'))
    return _subject((off, card['chain'], card['image'])), off


def _eligible(card, selection: Selection) -> bool:
    chains = selection.value('chains')
    chain = card['chain']
    return ((not chains or chain in chains) and selection.value('catalog_enabled', chain)
            and selection.value('catalog_show_enabled', chain) and not _FOOD.isdisjoint(card['category_keys'])
            and selection.scope.decide(card['category_keys']) == 'accepted')


async def annotate_page(conn, selection: Selection, items, now, *, labels: bool) -> None:
    """Позначаємо лише підтверджені картки готової сторінки, без мережі й окремих запитів на SKU."""
    offers = [o for item in items for o in item['offers'] if o['source'] == 'catalog' and o['card'].get('card_version')]
    if not offers:
        return
    cards = await conn.fetch('''
        SELECT c.*, r.idx FROM unnest($1::text[], $2::text[]) WITH ORDINALITY r(product_key, card_hash, idx)
        JOIN catalog_cards c ON (c.product_key, c.content_hash) = (r.product_key, r.card_hash)
    ''', [o['product_key'] for o in offers], [o['card']['card_version'] for o in offers])
    by_subject = {}
    for record in cards:
        offer = offers[record['idx'] - 1]
        if not _eligible(offer, selection) or (variant := Variant.from_card(record)) is None:
            continue
        offer['card']['catalog_enrichment'] = True
        for subject in _subjects({'chain': offer['chain'], 'image': record['image']}, variant):
            by_subject.setdefault(subject, []).append(offer['card'])
    if not by_subject:
        return
    if not labels:
        for row in await conn.fetch('''
            SELECT DISTINCT subject FROM catalog_enrichment_evidence
            WHERE subject=ANY($1::text[]) AND field='photo' AND valid_until>$2
        ''', list(by_subject), now):
            for card in by_subject[row['subject']]:
                card['catalog_photo'] = True
        return
    records = await conn.fetch('''
        SELECT subject, source, field, value, url, confidence, observed_at, source_updated_at, valid_until
        FROM catalog_enrichment_evidence
        WHERE subject=ANY($1::text[]) AND valid_until>$2
            AND field IN ('photo', 'ingredients', 'allergens')
        ORDER BY subject, field, source, observed_at DESC, value_hash
    ''', list(by_subject), now)
    by_label = {}
    for row in records:
        subject = row['subject']
        if row['field'] == 'photo':
            for card in by_subject[subject]:
                card['catalog_photo'] = True
        else:
            fields = by_label.setdefault(subject, {})
            fields.setdefault(row['field'], []).append(_public(row, row['value']))
    for subject, fields in by_label.items():
        evidence = _field_states(fields)
        for card in by_subject[subject]:
            card['label_evidence'] = evidence


class CatalogEnrichment:
    """Один орендований елемент, пакетний курсор і квота фактичних HTTP-відправок у PostgreSQL."""

    def __init__(self, database: Database, runs: Runs, clock: Clock, source: OpenFoodFacts, images: ImageCache):
        self._db, self._runs, self._clock = database, runs, clock
        self._source, self._images = source, images

    async def _claim(self, selection):
        now = self._clock.now()
        async with self._db.acquire() as conn, conn.transaction():
            lease = await conn.fetchrow('''
                UPDATE catalog_enrichment_cursor SET lease=lease+1, lease_until=$1::timestamptz+$2::interval,
                    chain=CASE WHEN scope_hash=$3 THEN chain ELSE '' END,
                    store_id=CASE WHEN scope_hash=$3 THEN store_id ELSE '' END,
                    product_key=CASE WHEN scope_hash=$3 THEN product_key ELSE '' END,
                    resume_at=CASE WHEN scope_hash=$3 THEN resume_at ELSE '-infinity'::timestamptz END, scope_hash=$3
                WHERE singleton AND (lease_until IS NULL OR lease_until <= $1)
                    AND (resume_at <= $1 OR scope_hash<>$3)
                RETURNING lease, chain, store_id, product_key
            ''', now, _LEASE, selection.scope_hash)
            if lease is None:
                return None, ()
            targets = await publication_targets(conn, selection, now)
            cards = await conn.fetch(f'''{_VISIBLE} {_CARD}
                CROSS JOIN LATERAL (
                    SELECT s.* FROM catalog_snapshot s WHERE s.run_id=p.run_id
                        AND s.product_key>CASE WHEN (p.chain,p.store_id)=($3,$4) THEN $5::text ELSE '' END
                    ORDER BY s.product_key LIMIT $6
                ) s JOIN catalog_cards c ON (c.product_key,c.content_hash)=(s.product_key,s.card_hash)
                WHERE (p.chain,p.store_id)>=($3,$4)
                ORDER BY p.chain,p.store_id,s.product_key LIMIT $6
            ''', now, targets, lease['chain'], lease['store_id'], lease['product_key'], _BATCH) if targets else ()
            if not cards:
                await conn.execute('''
                    UPDATE catalog_enrichment_cursor SET chain='', store_id='', product_key='', resume_at=$1, lease_until=NULL
                    WHERE singleton
                ''', now + _SWEEP)
                await conn.execute('''
                    DELETE FROM catalog_enrichment_evidence WHERE ctid IN (
                        SELECT ctid FROM catalog_enrichment_evidence WHERE valid_until<=$1
                        ORDER BY valid_until LIMIT 256
                    )
                ''', now)
                await conn.execute('''
                    DELETE FROM catalog_enrichment_checks WHERE ctid IN (
                        SELECT ctid FROM catalog_enrichment_checks WHERE retry_at<=$1
                        ORDER BY retry_at LIMIT 256
                    )
                ''', now - _EVIDENCE_AGE)
            return lease['lease'] if cards else None, cards

    async def _guard(self, conn, lease, card, expected, permit):
        if not permit():
            raise _Stopped
        selection = await self._runs.selection(conn, lock=True)
        if (not selection.value('catalog_enrichment_enabled') or selection.scope_hash != expected.scope_hash
                or selection.policy['revision'] != expected.policy['revision'] or not _eligible(card, selection)):
            raise _Stopped
        now = self._clock.now()
        if not await conn.fetchval('''
            SELECT true FROM catalog_enrichment_cursor WHERE singleton AND lease=$1 AND lease_until>$2 FOR UPDATE
        ''', lease, now):
            raise _Stopped
        if not await conn.fetchval('''
            SELECT true FROM catalog_publications p JOIN catalog_runs r ON r.id=p.run_id
            JOIN store_selection ss ON (ss.chain,ss.store_id)=(p.chain,p.store_id)
            JOIN stores b ON (b.chain,b.store_id)=(p.chain,p.store_id)
            WHERE p.run_id=$1 AND b.gone_at IS NULL AND ss.catalog_revision=r.selection_revision
                AND r.finished_at<=$2::timestamptz
                AND r.finished_at > $2::timestamptz - $3::integer * interval '1 hour'
            FOR SHARE OF p,ss,b
        ''', card['run_id'], now, selection.value('catalog_publication_hours')):
            raise _Stopped
        if not permit():
            raise _Stopped
        return now, selection

    async def _charge(self, lease, card, expected, permit):
        async with self._db.acquire() as conn, conn.transaction():
            now, selection = await self._guard(conn, lease, card, expected, permit)
            limit = selection.value('catalog_enrichment_daily_budget')
            if not limit or await storage_gate(conn) or not await conn.fetchval('''
                INSERT INTO catalog_enrichment_budget AS b (day, attempts) VALUES ($1,1)
                ON CONFLICT (singleton) DO UPDATE SET day=$1, attempts=CASE WHEN b.day<$1 THEN 1 ELSE b.attempts+1 END
                WHERE b.day<$1 OR b.day=$1 AND b.attempts<$2 RETURNING true
            ''', now.astimezone(KYIV).date(), limit):
                raise _Stopped
        if not permit():
            raise _Stopped

    async def _save(self, lease, card, expected, permit, subject, step, retry, *, source=None, url=None,
                    updated_at=None, values=None):
        async with self._db.acquire() as conn, conn.transaction():
            now, _ = await self._guard(conn, lease, card, expected, permit)
            if values:
                confidence = 'exact_variant' if source == _SOURCE else 'public_card'
                rows = []
                for field, value in values.items():
                    encoded = _encode(value)
                    expires = _EVIDENCE_AGE if field in ('ingredients', 'allergens') else _FRESH
                    rows.append((subject, source, field, sha256(encoded.encode()).digest(), value, url, card['ean'],
                                 card['product_key'], card['content_hash'], confidence, now, updated_at, now + expires))
                await conn.executemany(_WRITE, rows)
            await conn.execute('''
                INSERT INTO catalog_enrichment_checks VALUES ($1,$2,$3)
                ON CONFLICT (subject,step) DO UPDATE SET retry_at=excluded.retry_at
            ''', subject, step, now + retry)

    async def _checks(self, shop, off):
        async with self._db.acquire() as conn:
            return {row['step'] for row in await conn.fetch('''
                SELECT step FROM catalog_enrichment_checks WHERE subject=ANY($1::text[]) AND retry_at>$2
            ''', [shop, off], self._clock.now())}

    async def _candidate(self, off):
        async with self._db.acquire() as conn:
            return await conn.fetchrow('''
                SELECT value, url, source_updated_at FROM catalog_enrichment_evidence
                WHERE subject=$1 AND field='photo_candidate' AND valid_until>$2
                ORDER BY observed_at DESC, value_hash LIMIT 1
            ''', off, self._clock.now())

    async def _process(self, lease, card, selection, permit, variant):
        shop, off = _subjects(card, variant)
        checked = await self._checks(shop, off)
        store_photo = card['image'] if is_provider_cdn(card['image']) else None
        store_ok = False
        if store_photo:
            if 'store_photo' not in checked:
                store_ok = await self._images.product_photo(store_photo, fetch=True) is not None
                await self._save(lease, card, selection, permit, shop, 'store_photo', _FRESH if store_ok else _RETRY,
                                 source=card['chain'], url=store_photo, values={'photo': store_photo} if store_ok else None)
            else:
                store_ok = await self._images.has_product_photo(store_photo)
        if 'off' not in checked:
            try:
                facts = await self._source.lookup(variant)
            except SourceUnavailable:
                await self._save(lease, card, selection, permit, off, 'off', _RETRY)
            else:
                await self._save(lease, card, selection, permit, off, 'off', _FRESH if facts else _MISSING, source=_SOURCE,
                                 url=facts.url if facts else None, updated_at=facts.updated_at if facts else None,
                                 values=facts.values if facts else None)
                if facts and (image := facts.values.get('photo_candidate')) and not store_ok:
                    await self._photo(lease, card, selection, permit, off, image, facts.url, facts.updated_at)
                    return
        if not store_ok and 'off_photo' not in checked and (candidate := await self._candidate(off)):
            await self._photo(lease, card, selection, permit, off, candidate['value'], candidate['url'],
                              candidate['source_updated_at'])

    async def _photo(self, lease, card, selection, permit, off, image, url, updated_at):
        ok = await self._images.product_photo(image, fetch=True, enrichment=True) is not None
        await self._save(lease, card, selection, permit, off, 'off_photo', _FRESH if ok else _RETRY,
                         source=_SOURCE, url=url, updated_at=updated_at, values={'photo': image} if ok else None)

    async def run_once(self, selection: Selection, *, permit) -> bool:
        if (self._db.schema_version < ENRICHMENT_SCHEMA or not permit() or selection.scope.empty
                or not selection.value('catalog_enrichment_enabled') or not selection.value('catalog_enrichment_daily_budget')):
            return False
        lease, cards = await self._claim(selection)
        if lease is None:
            return False
        try:
            for card in cards:
                if _eligible(card, selection) and (variant := Variant.from_card(card)) is not None:
                    async def charge(_host):
                        await self._charge(lease, card, selection, permit)
                    # Усі запити, навіть на фото або з втраченим з'єднанням, списуються HttpClient до відправлення.
                    with catalog_attempt_budget(charge):
                        await self._process(lease, card, selection, permit, variant)
                    break
            async with self._db.acquire() as conn:
                await conn.execute('''
                    UPDATE catalog_enrichment_cursor SET chain=$2, store_id=$3, product_key=$4 WHERE singleton AND lease=$1
                ''', lease, card['chain'], card['store_id'], card['product_key'])
            return True
        except _Stopped:
            return False
        finally:
            async with self._db.acquire() as conn:
                await conn.execute('''
                    UPDATE catalog_enrichment_cursor SET lease_until=NULL WHERE singleton AND lease=$1
                ''', lease)

    async def read_card(
        self, chain: str, store_id: str, product_key: str, card_version: str, *, photo: bool = False,
        reference_session: UUID | None = None,
    ) -> dict | bytes | None:
        """Локальне читання доказів або закешованого фото точної опублікованої картки."""
        if self._db.schema_version < ENRICHMENT_SCHEMA:
            return None
        async with self._db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
            selection = await self._runs.selection(conn)
            if not selection.value('catalog_enrichment_enabled') or not selection.value('catalog_show_enabled', chain):
                return None
            now = self._clock.now()
            targets = await publication_targets(conn, selection, now)
            card = await conn.fetchrow(f'''{_VISIBLE} {_CARD}
                JOIN catalog_snapshot s ON s.run_id=p.run_id
                JOIN catalog_cards c ON (c.product_key,c.content_hash)=(s.product_key,s.card_hash)
                WHERE p.chain=$3 AND p.store_id=$4 AND s.product_key=$5 AND s.card_hash=$6
            ''', now, targets, chain, store_id, product_key, card_version) if targets else None
            if card is None or not _eligible(card, selection) or (variant := Variant.from_card(card)) is None:
                return None
            records = await conn.fetch('''
                SELECT source, field, value, url, confidence, observed_at, source_updated_at, valid_until
                FROM catalog_enrichment_evidence WHERE subject=ANY($1::text[]) AND valid_until>$2
                    AND field<>'photo_candidate' ORDER BY field, source, observed_at DESC, value_hash
            ''', list(_subjects(card, variant)), now)
            checks = []
            if (not photo and reference_session and card['regular']
                    and now - timedelta(hours=24) < card['observed_at'] <= now):
                day = card['observed_at'].astimezone(KYIV).date()
                comparisons = await branch_price_checks(conn, chain=chain, store_id=store_id, gtin=variant.ean,
                                                       day=day, session_id=reference_session)
                checks = [{'source': row['source'], 'url': row['source_url'], 'day': day.isoformat(),
                           'price': str(row['price']), 'catalog_price': str(card['snapshot_price']),
                           'agrees': row['price'] == card['snapshot_price']} for row in comparisons]
        image_rows = sorted((row for row in records if row['field'] == 'photo'), key=lambda row: row['source'] == _SOURCE)
        if photo:
            for row in image_rows:
                body = await self._images.product_photo(row['value'], fetch=False,
                                                         enrichment=row['source'] == _SOURCE)
                if body is not None:
                    return body
            return None
        fields = {}
        for row in records:
            field = row['field']
            if field != 'photo':
                fields.setdefault(field, []).append(_public(row, row['value']))
        for row in image_rows:
            if await self._images.has_product_photo(row['value'], enrichment=row['source'] == _SOURCE):
                fields['photo'] = [_public(row, None)]
                break
        if card['review']:
            review = card['review']
            fields['rating'] = [{'source': review['source'], 'observed_at': review['observed_at'],
                                 'confidence': 'public_card', 'url': card['url'],
                                 'value': {'mean': review['mean'], 'count': review['count'], 'scale': 5}}]
        return {'card_version': card_version, 'price_checks': checks, 'fields': _field_states(fields)}


def _field_states(fields):
    return {
        field: {'state': 'conflict' if len({_encode(entry['value']) for entry in entries}) > 1 else 'known',
                'evidence': entries} for field, entries in fields.items()
    }


def _public(row, value):
    return {'source': row['source'], 'url': row['url'], 'confidence': row['confidence'], 'value': value,
            'observed_at': row['observed_at'].isoformat(), 'valid_until': row['valid_until'].isoformat(),
            'source_updated_at': row['source_updated_at'].isoformat() if row['source_updated_at'] else None,
            **({'attribution': 'Open Food Facts', 'license': 'CC BY-SA 3.0' if row['field'] == 'photo' else 'ODbL / DbCL'}
               if row['source'] == _SOURCE else {})}
