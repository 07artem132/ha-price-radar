"""Пакетна оцінка, повна публікація й читальна проєкція каталогу.

Планувальник відповідає за допуск (вікно, оренда, поточний обсяг і квота).
Цей модуль не опитує провайдера і не змінює offers чи власну історію.
"""

from datetime import datetime
from decimal import Decimal
from typing import cast

from asyncpg import Connection, Record

from ..analysis import REFERENCE_DAYS, evaluate
from ..clock import KYIV
from ..history.reader import read_batch
from ..providers.base import Offer, Stock


# Чинне evaluate використовує одне 90-денне вікно від сьогодні та друге
# від початку акції; горизонт збігається зі звичайним сканом (180 днів).
_HISTORY_DAYS = REFERENCE_DAYS * 2
_ACTIVE_STATES = ("running", "paused")
QUARANTINE_REASONS = ("quarantine_sku_drop", "quarantine_valid_price_share_drop")
QUARANTINE_REJECTED = "quarantine_rejected"


async def analyze_batch(
    conn: Connection, run_id: int, *, now: datetime, min_real_discount: int | float | Decimal,
    enabled: bool, limit: int = 256,
) -> bool:
    """Обробити не більше limit акцій. True — цей запуск готовий до publish.

    Курсор і результати фіксуються разом. Зміна дня Kyiv або конфігурації
    починає нове покоління аналізу; рядки старого покоління не читаються.
    Можна викликати під зовнішнім guard в короткій транзакції однієї порції.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    today = now.astimezone(KYIV).date()
    threshold = Decimal(str(min_real_discount)) if enabled else None
    async with conn.transaction():
        run = await conn.fetchrow("SELECT * FROM catalog_runs WHERE id = $1 FOR UPDATE", run_id)
        if run is None:
            raise LookupError(run_id)
        if run["state"] not in _ACTIVE_STATES or not run["collected"]:
            return run["state"] == "complete"
        generation, after, as_of = run["analysis_generation"], run["analysis_after"], run["analysis_as_of"]
        if (run["analysis_day"], run["analysis_threshold"]) != (today, threshold):
            generation, after, as_of = generation + 1, None, now
        elif run["analysis_ready"]:
            return True

        ready = not enabled
        if enabled:
            # Окремі запити для початку й продовження зберігають індексований
            # keyset навіть після переходу PostgreSQL на generic plan.
            cursor = "AND s.product_key > $3" if after is not None else ""
            rows = await conn.fetch(f"""
                SELECT s.product_key, s.scope_id, s.price, s.old_price, s.stock,
                       s.observed_at, s.promo_from, s.promo_until, s.promotion_ends_at, c.title, c.url
                FROM catalog_snapshot s
                JOIN catalog_cards c ON (c.product_key, c.content_hash) = (s.product_key, s.card_hash)
                WHERE s.run_id = $1 AND s.old_price > s.price {cursor}
                ORDER BY s.product_key LIMIT $2
                """, run_id, limit + 1, *((after,) if after is not None else ()))
            ready = len(rows) <= limit
            if not ready:
                rows.pop()
            if rows:
                history = await read_batch(
                    conn, {(row["product_key"], row["scope_id"]) for row in rows}, today, _HISTORY_DAYS,
                    retention_day=today, public_as_of=as_of, completed_only=True,
                )
                chain, store_id = run["chain"], run["store_id"]
                evaluations = []
                for row in rows:
                    product_key, scope_id = row["product_key"], row["scope_id"]
                    offer = Offer(
                        chain, store_id, "chain" if scope_id == "*" else "store",
                        product_key.partition(":")[2], row["title"], row["price"], row["url"],
                        cast(Stock, row["stock"]), row["observed_at"], old_price=row["old_price"],
                        promo_from=row["promo_from"], promo_until=row["promo_until"],
                        promotion_ends_at=row["promotion_ends_at"],
                    )
                    result = evaluate(offer, history.get((product_key, scope_id), ()), today=today,
                                      min_real_discount=min_real_discount)
                    # Serialise Decimal directly as a PostgreSQL numeric, not as a rounded float.
                    evaluations.append((
                        run_id, product_key, generation, result.verdict, result.flags, result.reasons,
                        result.score, result.ref_price, result.min_price_90d, result.pre_promo_min,
                        result.real_pct, result.claimed_pct, result.history_days, threshold,
                    ))
                await conn.executemany("""
                    INSERT INTO catalog_evaluations (run_id, product_key, generation, evaluation)
                    VALUES ($1, $2, $3, jsonb_build_object(
                        'verdict', $4::text, 'flags', $5::text[], 'reasons', $6::text[], 'score', $7::numeric,
                        'ref_price', $8::numeric, 'min_price_90d', $9::numeric, 'pre_promo_min', $10::numeric,
                        'real_pct', $11::numeric, 'claimed_pct', $12::numeric, 'history_days', $13::integer,
                        'min_real_discount', $14::numeric
                    )) ON CONFLICT (run_id, product_key) DO UPDATE
                    SET generation = EXCLUDED.generation, evaluation = EXCLUDED.evaluation
                    """, evaluations)
                after = rows[-1]["product_key"]
        await conn.execute("""
            UPDATE catalog_runs SET analysis_generation = $2, analysis_day = $3, analysis_threshold = $4,
                analysis_after = $5, analysis_ready = $6, analysis_as_of = $7
            WHERE id = $1
            """, run_id, generation, today, threshold, after, ready, as_of)
    return ready


def quarantine_reason(skus: int, valid: int, previous_skus: int, previous_valid: int) -> str | None:
    """Порівняти два доведено повні обходи того самого обсягу."""
    # Цілочисельне порівняння часток: рівно 30% не є падінням понад 30%.
    if skus * 10 < previous_skus * 7:
        return "sku_drop"
    if valid * previous_skus * 10 < previous_valid * skus * 7:
        return "valid_price_share_drop"
    return None


async def publish(conn: Connection, run_id: int, *, now: datetime) -> str:
    """Перемкнути повну публікацію в транзакції, де виконавець узяв FOR UPDATE.

    Якщо аналіз не готовий — повернути незмінений стан; карантин — кінцевий
    incomplete з причиною у звіті. Повтор після commit не змінює дати.
    """
    return await _publish(conn, run_id, now, manually=False)


async def accept_quarantined(conn: Connection, run_id: int, *, now: datetime) -> str:
    """Явно прийняти карантин після ручної перевірки під тим самим guard.

    Виконавець також перевіряє адміністративні повноваження й чинність аналізу.
    Структурно недоведений або порожній після непорожнього результат не приймається.
    """
    return await _publish(conn, run_id, now, manually=True)


async def lock_publication(conn: Connection, chain: str, store_id: str) -> None:
    # Оренда захищає один запуск, а покажчик є спільним для всіх запусків магазину.
    await conn.execute("""
        SELECT pg_advisory_xact_lock(hashtextextended(jsonb_build_array($1::text, $2::text)::text, 0))
        """, chain, store_id)


async def _publish(conn: Connection, run_id: int, now: datetime, *, manually: bool) -> str:
    if not conn.is_in_transaction():
        raise RuntimeError("Publication requires the guarded transaction")
    run = await conn.fetchrow("SELECT * FROM catalog_runs WHERE id = $1 FOR UPDATE", run_id)
    if run is None:
        raise LookupError(run_id)
    if manually:
        eligible = (run["state"] == "incomplete" and run["quarantine_basis"] is not None
                    and run["reason"] in QUARANTINE_REASONS)
    else:
        eligible = run["state"] in _ACTIVE_STATES
    if not eligible or not run["collected"] or not run["analysis_ready"]:
        return run["state"]
    if not manually and run["analysis_day"] != now.astimezone(KYIV).date():
        return run["state"]
    chain, store_id = run["chain"], run["store_id"]
    await lock_publication(conn, chain, store_id)
    previous = await _read_publication(conn, chain, store_id)
    if previous is not None and (previous["window_day"], previous["run_id"]) > (run["window_day"], run_id):
        if not manually:
            await _finish(conn, run_id, now, "incomplete", "publication_superseded")
        return "incomplete"

    if manually:
        if await conn.fetchval("""
            SELECT EXISTS (SELECT FROM catalog_runs
                WHERE quarantine_basis = $1 AND state = 'incomplete' AND (window_day, id) > ($2, $3))
            """, run["quarantine_basis"], run["window_day"], run_id):
            return "incomplete"
    else:
        counts = await conn.fetchrow("""
            SELECT (SELECT count(DISTINCT product_key) FROM catalog_members WHERE run_id = $1) AS skus,
                   (SELECT count(*) FROM catalog_snapshot WHERE run_id = $1) AS valid
            """, run_id)
        skus, valid = counts["skus"], counts["valid"]
        reason, basis = await _quarantine(conn, run, skus, valid)
        await conn.execute("""
            UPDATE catalog_runs SET publication_skus = $2, publication_valid_prices = $3,
                quarantine_basis = $4, quarantined_at = CASE WHEN $4::bigint IS NOT NULL THEN $5::timestamptz END
            WHERE id = $1
            """, run_id, skus, valid, basis, now)
        if reason is not None:
            await _finish(conn, run_id, now, "incomplete", reason)
            return "incomplete"

    await _finish(conn, run_id, now, "complete", None)
    await conn.execute("""
        INSERT INTO catalog_publications (chain, store_id, run_id) VALUES ($1, $2, $3)
        ON CONFLICT (chain, store_id) DO UPDATE SET run_id = EXCLUDED.run_id
        """, chain, store_id, run_id)
    return "complete"


async def _quarantine(conn: Connection, run: Record, skus: int, valid: int) -> tuple[str | None, int | None]:
    baseline = await conn.fetchrow("""
        SELECT id, publication_skus, publication_valid_prices FROM catalog_runs
        WHERE chain = $1 AND store_id = $2 AND scope_hash = $3 AND format_version = $4
            AND selection_revision = $5 AND state = 'complete'
        ORDER BY window_day DESC, id DESC LIMIT 1
        """, run["chain"], run["store_id"], run["scope_hash"], run["format_version"], run["selection_revision"])
    if baseline is None:
        return None, None
    if skus == 0 and baseline["publication_skus"] > 0:
        return "empty_catalog", None
    reason = quarantine_reason(skus, valid, baseline["publication_skus"], baseline["publication_valid_prices"])
    if reason is None:
        return None, None
    suspect = await conn.fetchrow("""
        SELECT reason, publication_skus, publication_valid_prices FROM catalog_runs
        WHERE quarantine_basis = $1 AND state = 'incomplete' AND window_day < $2
        ORDER BY window_day DESC, id DESC LIMIT 1
        """, baseline["id"], run["window_day"])
    if (suspect is not None and suspect["reason"] in QUARANTINE_REASONS
            and (suspect["publication_skus"], suspect["publication_valid_prices"]) == (skus, valid)):
        return None, None
    return f"quarantine_{reason}", baseline["id"]


async def _finish(conn: Connection, run_id: int, now: datetime, state: str, reason: str | None) -> None:
    await conn.execute("""
        UPDATE catalog_runs SET state = $3, reason = $4, finished_at = $2, updated_at = $2, retry_at = NULL
        WHERE id = $1
        """, run_id, now, state, reason)


async def _read_publication(conn: Connection, chain: str, store_id: str) -> Record | None:
    return await conn.fetchrow("""
        SELECT p.run_id, r.chain, r.store_id, r.window_day, r.window_day AS last_complete,
               r.finished_at AS published_at, r.scope_hash, r.restricted, r.selection_revision,
               r.policy_revision, r.registry_revision, r.format_version, r.publication_skus,
               r.publication_valid_prices, (r.analysis_threshold IS NOT NULL) AS analyzed
        FROM catalog_publications p JOIN catalog_runs r ON r.id = p.run_id
        WHERE p.chain = $1 AND p.store_id = $2
        """, chain, store_id)


async def read_publication(conn: Connection, chain: str, store_id: str) -> Record | None:
    """Останній прийнятий повний запуск для health, незалежно від свіжості.

    last_complete — дата початку вікна, published_at — точний момент commit.
    Для видачі використовувати тільки publication_rows_sql.
    """
    return await _read_publication(conn, chain, store_id)


def visible_publications_sql(*, targets_parameter: int = 2) -> str:
    """SELECT повних поколінь; $1 = now, параметр цілей = типізований JSONB.

    Передати масив актуальних, дозволених до показу цілей, по одній на
    (chain, store_id), з поточними selection/registry_revision, scope_hash,
    format_version, analysis_enabled та publication_hours (типово 36).
    Перелік обчислюється довіреним кодом у тому самому знімку БД, не з
    параметрів користувача. Відсутня ціль не відкриває дані.
    """
    return f"""
        SELECT p.run_id, p.chain, p.store_id, r.window_day, r.finished_at AS published_at,
               ttl.publication_until, r.analysis_generation, t.analysis_enabled
        FROM jsonb_to_recordset(${targets_parameter}::jsonb) AS t(
            chain text, store_id text, selection_revision bigint, registry_revision bigint,
            scope_hash text, format_version integer, analysis_enabled boolean, publication_hours integer
        )
        JOIN catalog_publications p USING (chain, store_id)
        JOIN catalog_runs r ON r.id = p.run_id
        CROSS JOIN LATERAL (
            SELECT r.finished_at + coalesce(t.publication_hours, 36) * interval '1 hour' AS publication_until
        ) ttl
        WHERE r.state = 'complete' AND r.finished_at <= $1::timestamptz
            AND ttl.publication_until > $1::timestamptz
            AND (r.selection_revision, r.registry_revision, r.scope_hash, r.format_version)
              = (t.selection_revision, t.registry_revision, t.scope_hash, t.format_version)
        """


def publication_rows_sql(*, targets_parameter: int = 2) -> str:
    """Публічні пропозиції чинного покоління для catalog_query.

    Один рядок на (chain, store_id, product_key). Повертає versioned card,
    category_keys та публічні ціну/запас/акцію/відгук і, якщо ввімкнено, оцінку.
    Порт catalog_query додає підтверджені identity та D8, об'єднує стани
    джерел перед фільтрами ціни й перевіряє 24h, відсутність та promo_ends_at.
    """
    return f"""
        SELECT p.chain, p.store_id, p.run_id, s.product_key, s.scope_id, s.card_hash,
               concat_ws(' ', c.title, c.brand, c.ean) AS search_text,
               'catalog'::text AS source, TRUE AS public_evidence, TRUE AS collection_visible,
               s.category_keys, to_jsonb(c) AS card, s.stock, s.stock_qty, s.price, s.old_price,
               s.unit_price, s.unit_price_unit, s.conditional_offer, s.public_quantity, s.observed_at,
               p.published_at, p.publication_until, NULL::timestamptz AS not_found_since,
               s.promo_from, s.promo_until,
               coalesce(s.promotion_ends_at, (s.promo_until + 1)::timestamp AT TIME ZONE 'Europe/Kyiv') AS promo_ends_at,
               s.review, e.evaluation, e.evaluation->>'verdict' AS verdict
        FROM ({visible_publications_sql(targets_parameter=targets_parameter)}) p
        JOIN catalog_snapshot s USING (run_id)
        JOIN catalog_cards c ON (c.product_key, c.content_hash) = (s.product_key, s.card_hash)
        LEFT JOIN catalog_evaluations e ON p.analysis_enabled AND
            (e.run_id, e.product_key, e.generation) = (s.run_id, s.product_key, p.analysis_generation)
        WHERE s.observed_at <= $1::timestamptz
        """


VISIBLE_PUBLICATIONS_SQL = visible_publications_sql(targets_parameter=8)
PUBLICATION_ROWS_SQL = publication_rows_sql(targets_parameter=8)


async def prune_snapshots(conn: Connection, *, limit: int = 256) -> int:
    """Видалити до limit рядків пропозицій і членства одного старого знімка.

    Покажчики, останній ще прийнятний карантин, звіти, картки і денні ціни
    лишаються. Оцінки вилучаються через FK; GC не зачіпає запуски, які
    можуть продовжитися з уже підтверджених сторінок.
    """
    if limit < 1:
        raise ValueError("limit must be positive")
    async with conn.transaction():
        run_id = await conn.fetchval("""
            SELECT r.id FROM catalog_runs r
            WHERE r.state IN ('complete', 'incomplete')
                AND NOT EXISTS (SELECT FROM catalog_publications WHERE run_id = r.id)
                AND (r.reason IS DISTINCT FROM 'superseded'
                    OR EXISTS (SELECT FROM catalog_windows WHERE window_day > r.window_day))
                AND (r.state = 'complete' OR r.quarantine_basis IS NULL
                    OR EXISTS (SELECT FROM catalog_publications p JOIN catalog_runs newer ON newer.id = p.run_id
                               WHERE (p.chain, p.store_id) = (r.chain, r.store_id)
                                   AND (newer.window_day, newer.id) > (r.window_day, r.id))
                    OR EXISTS (SELECT FROM catalog_runs newer
                               WHERE newer.quarantine_basis = r.quarantine_basis AND newer.state = 'incomplete'
                                   AND (newer.window_day, newer.id) > (r.window_day, r.id)))
                AND (EXISTS (SELECT FROM catalog_snapshot WHERE run_id = r.id)
                     OR EXISTS (SELECT FROM catalog_members WHERE run_id = r.id))
            ORDER BY r.id LIMIT 1 FOR UPDATE OF r SKIP LOCKED
            """)
        if run_id is None:
            return 0
        return await conn.fetchval("""
            WITH removed AS (
                DELETE FROM catalog_snapshot WHERE (run_id, product_key) IN (
                    SELECT run_id, product_key FROM catalog_snapshot WHERE run_id = $1 ORDER BY product_key LIMIT $2
                ) RETURNING 1
            ), remaining AS (
                SELECT count(*) AS deleted FROM removed
            ), members AS (
                DELETE FROM catalog_members WHERE (run_id, root, product_key) IN (
                    SELECT run_id, root, product_key FROM catalog_members WHERE run_id = $1
                    ORDER BY root, product_key LIMIT ($2 - (SELECT deleted FROM remaining))
                ) RETURNING 1
            ) SELECT deleted + (SELECT count(*) FROM members) FROM remaining
            """, run_id, limit)
