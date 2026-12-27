"""Рішення щодо доведеного карантину лише в адміністративному ingress."""

import hmac
import json
import re
from datetime import datetime, time, timedelta
from decimal import Decimal
from secrets import token_bytes

from aiohttp import web
from asyncpg import Connection, Record

from ..catalog_access import CatalogAccess
from ..clock import KYIV
from .calendar import target_revision
from .capacity import storage_gate
from .publication import (
    QUARANTINE_REASONS, QUARANTINE_REJECTED, accept_quarantined, lock_publication,
    quarantine_reason, visible_publications_sql,
)
from .runs import Runs, Selection
from .targets import publication_targets

REVIEW_PATH = '/products/catalog/review'
_NO_STORE = {'Cache-Control': 'no-store'}
_ID = re.compile(r'[1-9][0-9]{0,18}')
_PROOF = re.compile(r'[0-9a-f]{64}')

# Вибрати останній карантин цієї публікації навіть після відхилення. Якщо
# його вже не можна переглянути, не повертатися до старішого кандидата.
_REVIEWS = f"""
    SELECT b.id AS base_id, b.window_day AS base_day,
           b.publication_skus AS base_skus, b.publication_valid_prices AS base_prices,
           live.publication_until, s.name AS store_name, s.address AS store_address,
           q.id, q.chain, q.store_id, q.window_day, q.selection_revision, q.registry_revision,
           q.policy_revision, q.scope_hash, q.format_version, q.restricted, q.reason, q.quarantined_at,
           q.analysis_generation, q.analysis_day, q.analysis_threshold, q.publication_skus, q.publication_valid_prices
    FROM ({visible_publications_sql()}) live
    JOIN catalog_runs b ON b.id = live.run_id
    JOIN stores s ON (s.chain, s.store_id) = (b.chain, b.store_id)
    CROSS JOIN LATERAL (
        SELECT r.* FROM catalog_runs r
        WHERE r.quarantine_basis = b.id AND r.state = 'incomplete'
        ORDER BY r.window_day DESC, r.id DESC LIMIT 1
    ) q
    WHERE ($3::bigint IS NULL OR q.id = $3) AND q.reason = ANY($4::text[])
        AND (q.chain, q.store_id, q.selection_revision, q.registry_revision, q.scope_hash, q.format_version,
             q.restricted) = (b.chain, b.store_id, b.selection_revision, b.registry_revision, b.scope_hash,
                             b.format_version, b.restricted)
        AND (q.window_day, q.id) > (b.window_day, b.id)
        AND q.policy_revision = $5 AND q.restricted = $6
        AND q.collected AND q.analysis_ready AND q.cursor IS NULL AND q.pages > 0
        AND q.quarantined_at = q.finished_at AND q.quarantined_at BETWEEN live.published_at AND $1
        AND q.analysis_as_of <= q.quarantined_at
        AND q.publication_skus > 0 AND q.publication_valid_prices BETWEEN 0 AND q.publication_skus
        AND b.publication_skus > 0 AND b.publication_valid_prices BETWEEN 0 AND b.publication_skus
    ORDER BY b.chain, b.store_id
"""


async def _decision(request, loads) -> tuple[int, str, str]:
    if request.content_type != 'application/json':
        raise web.HTTPUnsupportedMediaType()
    try:
        data = await request.json(loads=loads)
        if (not isinstance(data, dict) or data.keys() != {'run_id', 'review', 'decision', 'confirm'}
                or data['confirm'] is not True):
            raise ValueError
        ident, proof, decision = data['run_id'], data['review'], data['decision']
        if not isinstance(ident, str) or not _ID.fullmatch(ident) or (run_id := int(ident)) >= 2**63:
            raise ValueError
        if not isinstance(proof, str) or not _PROOF.fullmatch(proof) or decision not in ('approve', 'reject'):
            raise ValueError
    except (ValueError, RecursionError, LookupError):
        raise web.HTTPBadRequest() from None
    return run_id, proof, decision


def _view(row: Record, selection: Selection, now: datetime, key: bytes, owner: str) -> tuple[dict, datetime] | None:
    chain = row['chain']
    analysis = selection.value('catalog_analysis_enabled', chain)
    threshold = Decimal(str(selection.value('min_real_discount', chain))) if analysis else None
    if row['analysis_threshold'] != threshold:
        return None
    expires = row['publication_until']
    if analysis:
        day = row['analysis_day']
        if day != now.astimezone(KYIV).date():
            return None
        expires = min(expires, datetime.combine(day + timedelta(days=1), time.min, tzinfo=KYIV))
    if quarantine_reason(row['publication_skus'], row['publication_valid_prices'],
                         row['base_skus'], row['base_prices']) != row['reason'].removeprefix('quarantine_'):
        return None
    mode = selection.value('catalog_collection_mode')
    report = {
        'chain': chain, 'store_id': row['store_id'], 'store_name': row['store_name'],
        'store_address': row['store_address'], 'restricted': row['restricted'], 'reason': row['reason'],
        'scope': {'mode': mode,
                  'included': selection.value('catalog_included_categories') if mode == 'selected' else [],
                  'excluded': selection.value('catalog_excluded_categories')},
        'quarantined_at': row['quarantined_at'].isoformat(), 'expires_at': expires.isoformat(),
        'previous': {'run_id': str(row['base_id']), 'window_day': row['base_day'].isoformat(),
                     'skus': row['base_skus'], 'valid_prices': row['base_prices']},
        'candidate': {'run_id': str(row['id']), 'window_day': row['window_day'].isoformat(),
                      'skus': row['publication_skus'], 'valid_prices': row['publication_valid_prices']},
    }
    context = (owner, row['selection_revision'], row['policy_revision'], row['registry_revision'],
               row['scope_hash'], row['format_version'], row['analysis_generation'], report)
    report['review'] = hmac.digest(key, json.dumps(context, sort_keys=True).encode(), 'sha256').hex()
    return report, expires


async def _reviews(conn, selection, now, key, owner, *, run_id=None):
    targets = await publication_targets(conn, selection, now)
    if not targets:
        return []
    return [view for row in await conn.fetch(_REVIEWS, now, targets, run_id, QUARANTINE_REASONS,
                                            selection.policy['revision'], selection.scope.restricted)
            if (view := _view(row, selection, now, key, owner)) is not None]


async def _record_capacity(conn: Connection, run_id: int, run: Record, now: datetime, approved: bool) -> None:
    # Редакція календаря не дорівнює ревізії політики. Беремо саме календар
    # на момент карантину й не переписуємо закритий звіт навіть після публікації.
    await conn.execute('''
        UPDATE catalog_capacity_targets t
        SET attempts = greatest(t.attempts, cw.attempts), pages = greatest(t.pages, r.pages),
            status = $4, reason = $5, fresh = CASE WHEN $4 = 'complete' THEN r.accepted ELSE 0 END, stale = 0
        FROM catalog_runs r JOIN catalog_windows w USING (window_day)
        JOIN catalog_chain_windows cw USING (window_day, chain)
        CROSS JOIN LATERAL (
            SELECT revision, schedule FROM catalog_schedule_history WHERE valid_from <= r.quarantined_at
            ORDER BY valid_from DESC, revision DESC LIMIT 1
        ) calendar
        JOIN catalog_capacity_windows cap ON cap.schedule_revision = calendar.revision
        WHERE r.id = $1 AND (calendar.schedule->>'policy')::bigint = r.policy_revision
            AND (t.window_start, t.schedule_revision) = (w.starts_at, cap.schedule_revision)
            AND cap.window_start = w.starts_at AND t.target_id = r.chain || ':' || r.store_id AND t.supported
            AND t.mode = CASE WHEN r.chain = 'atb' OR r.restricted THEN 'sample' ELSE 'full' END
            AND t.target_revision = $3 AND t.status <> 'complete'
            AND (t.status <> 'missed' OR t.reason = ANY($6::text[]))
            AND $2 < least(cw.allowed_until, w.allowed_until, t.deadline, cap.window_end)
    ''', run_id, now, target_revision(run['scope_hash'], run['selection_revision']),
                       'complete' if approved else 'missed', None if approved else QUARANTINE_REJECTED,
                       QUARANTINE_REASONS)


def review_routes(runs: Runs | None, access: CatalogAccess | None, *, loads, check_ingress) -> tuple[web.RouteDef, ...]:
    key = token_bytes(32)

    async def handle(request: web.Request) -> web.Response:
        if access is None:
            raise web.HTTPForbidden()
        owner = await access.require(request, admin=True)
        check_ingress(request)
        if runs is None:
            raise web.HTTPServiceUnavailable()
        if request.query:
            raise web.HTTPBadRequest()
        if request.method != 'POST':
            async with runs.db.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
                selection = await runs.selection(conn)
                reviews = await _reviews(conn, selection, runs.clock.now(), key, owner)
                approval_blocked = await storage_gate(conn) if reviews else None
            return web.json_response({'reviews': [item for item, _ in reviews],
                                      'approval_blocked': approval_blocked}, headers=_NO_STORE)

        run_id, proof, decision = await _decision(request, loads)
        if await decide(runs, owner, run_id, proof, approve=decision == 'approve'):
            return web.json_response({'state': 'complete' if decision == 'approve' else 'rejected',
                                      'run_id': str(run_id)}, headers=_NO_STORE)
        return web.json_response({'error': 'review_changed'}, status=409, headers=_NO_STORE)

    async def decide(runs: Runs, owner: str, run_id: int, proof: str, *, approve: bool) -> bool:
        async with runs.db.acquire() as conn, conn.transaction():
            selection = await runs.selection(conn, lock=True)
            # Активація відкладеного строку історії теж змінює ревізію політики.
            live_revision = await conn.fetchval('''
                SELECT (value #>> '{}')::bigint FROM settings WHERE key = 'policy_revision' FOR SHARE
            ''')
            if (live_revision or 0) != selection.policy['revision']:
                return False
            run = await conn.fetchrow('''
                SELECT r.chain, r.store_id, r.scope_hash, r.selection_revision FROM catalog_runs r
                JOIN store_selection sel USING (chain, store_id) JOIN stores s USING (chain, store_id)
                WHERE r.id = $1 AND r.state = 'incomplete' AND r.reason = ANY($2::text[])
                    AND r.quarantine_basis IS NOT NULL AND r.selection_revision = sel.catalog_revision
                    AND s.gone_at IS NULL
                FOR SHARE OF sel, s FOR UPDATE OF r
            ''', run_id, QUARANTINE_REASONS)
            if run is None:
                return False
            # Як в автоматичній публікації: спочатку запуск, потім магазин.
            await lock_publication(conn, run['chain'], run['store_id'])
            reviews = await _reviews(conn, selection, runs.clock.now(), key, owner, run_id=run_id)
            if not reviews:
                return False
            (review, expires), = reviews
            if not hmac.compare_digest(proof, review['review']):
                return False
            if approve:
                # Не перемикати покажчик, поки змінюються квота й резерв.
                await conn.fetchval('SELECT revision FROM catalog_storage_revision FOR SHARE')
                if await storage_gate(conn):
                    raise web.HTTPServiceUnavailable()
            # GC теж бере блокування запуску; після його прибирання показані
            # числа не можуть бути підставою для рішення.
            skus, prices = await conn.fetchrow('''
                SELECT (SELECT count(DISTINCT product_key) FROM catalog_members WHERE run_id = $1),
                       (SELECT count(*) FROM catalog_snapshot WHERE run_id = $1)
            ''', run_id)
            now = runs.clock.now()
            if now >= expires or (skus, prices) != (review['candidate']['skus'], review['candidate']['valid_prices']):
                return False
            if approve:
                if await accept_quarantined(conn, run_id, now=now) != 'complete':
                    return False
            else:
                await conn.execute('UPDATE catalog_runs SET reason = $2, updated_at = $3 WHERE id = $1',
                                   run_id, QUARANTINE_REJECTED, now)
            await _record_capacity(conn, run_id, run, now, approve)
            return True

    return web.get(REVIEW_PATH, handle), web.post(REVIEW_PATH, handle)
