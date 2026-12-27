"""Публічні оманливі акції завершених обходів; без профілів і побічних дій."""

import base64
import binascii
import json
from datetime import datetime
from decimal import Decimal, InvalidOperation

from asyncpg import Connection

from ..payloads import json_fields
from ..settings import InvalidSettings
from .publication import PUBLICATION_ROWS_SQL, VISIBLE_PUBLICATIONS_SQL

MAX_PAGE = 100

# Спочатку найновіший публічний стан, потім наявність і свіжість;
# старіша ціна не є запасною.
# $2 — пари звичайних знімків, $3..$5 — останній ключ, $6 — limit,
# $7 — ревізія політики, $8 — довірені актуальні цілі публікації.
_SQL = f"""
WITH publications AS MATERIALIZED ({VISIBLE_PUBLICATIONS_SQL}),
coverage AS (
    SELECT least(p.publication_until, coalesce(s.observed_at, p.published_at) + interval '24 hours') AS deadline
    FROM publications p
    JOIN catalog_runs r ON r.id = p.run_id
    CROSS JOIN LATERAL (
        SELECT max(observed_at) AS observed_at FROM catalog_snapshot
        WHERE run_id = p.run_id AND observed_at <= $1
    ) s
    WHERE p.analysis_enabled AND r.analysis_threshold IS NOT NULL
), candidates AS MATERIALIZED (
    SELECT c.chain, c.store_id, c.product_key, c.scope_id, c.run_id, c.card_hash, c.observed_at,
           c.stock, c.price, c.old_price, c.stock_qty, c.unit_price, c.unit_price_unit,
           c.promo_ends_at, c.evaluation, (c.evaluation->>'claimed_pct')::numeric AS claimed,
           least(c.publication_until, c.observed_at + interval '24 hours', c.promo_ends_at) AS deadline
    FROM ({PUBLICATION_ROWS_SQL}) c
    WHERE c.verdict = 'fake'
), ordinary AS MATERIALIZED (
    SELECT c.product_key, c.store_id
    FROM candidates c
    LEFT JOIN offers o ON (o.product_key, o.store_id) = (c.product_key, c.store_id)
        AND o.price_origin = 'public' AND (o.seen_at BETWEEN c.observed_at AND $1
                                           OR o.not_found_since BETWEEN c.observed_at AND $1)
    LEFT JOIN catalog_offer_absences a ON (a.product_key, a.store_id) = (c.product_key, c.store_id)
        AND a.observed_at BETWEEN c.observed_at AND $1
    WHERE o.product_key IS NOT NULL OR a.product_key IS NOT NULL
), watch AS MATERIALIZED (
    SELECT w.product_key, w.scope_id FROM jsonb_to_recordset($2::jsonb) AS w(product_key text, scope_id text)
    WHERE EXISTS (SELECT FROM candidates c WHERE (c.product_key, c.scope_id) = (w.product_key, w.scope_id))
), live AS (
    SELECT c.* FROM candidates c
    WHERE c.stock IN ('in_stock', 'running_out') AND c.price > 0 AND c.deadline > $1
      AND NOT EXISTS (SELECT FROM watch w WHERE (w.product_key, w.scope_id) = (c.product_key, c.scope_id))
      AND NOT EXISTS (
          SELECT FROM ordinary o WHERE (o.product_key, o.store_id) = (c.product_key, c.store_id)
      )
), unique_fakes AS MATERIALIZED (
    SELECT DISTINCT ON (product_key, scope_id) * FROM live
    ORDER BY product_key, scope_id, observed_at DESC, run_id DESC, store_id
), page AS (
    SELECT * FROM unique_fakes u
    WHERE $3::numeric IS NULL OR (-u.claimed, u.product_key COLLATE "C", u.scope_id COLLATE "C")
                              > (-$3, $4::text COLLATE "C", $5::text COLLATE "C")
    ORDER BY claimed DESC, product_key COLLATE "C", scope_id COLLATE "C" LIMIT ($6::integer + 1)
), summary AS (
    SELECT CASE WHEN coverage.deadline IS NOT NULL THEN (SELECT count(*) FROM unique_fakes) END AS total,
           CASE WHEN coverage.deadline IS NOT NULL
                THEN coalesce((SELECT min(deadline) FROM unique_fakes), coverage.deadline) END AS valid_until,
           CASE WHEN coverage.deadline IS NOT NULL THEN md5(jsonb_build_array(
               $7::bigint, $8::jsonb,
               (SELECT jsonb_agg(to_jsonb(p) ORDER BY p.run_id) FROM publications p),
               (SELECT jsonb_agg(to_jsonb(w) ORDER BY w.product_key, w.scope_id) FROM watch w),
               (SELECT jsonb_agg(to_jsonb(o) ORDER BY o.product_key, o.store_id) FROM ordinary o)
           )::text) END AS revision
    FROM (SELECT min(deadline) AS deadline FROM coverage WHERE deadline > $1) coverage
)
SELECT summary.*, page.*, c.title, c.url, c.image
FROM summary LEFT JOIN page ON summary.total IS NOT NULL
LEFT JOIN catalog_cards c ON (c.product_key, c.content_hash) = (page.product_key, page.card_hash)
ORDER BY page.claimed DESC, page.product_key COLLATE "C", page.scope_id COLLATE "C"
"""


def _cursor(raw: str | None) -> tuple[str, datetime, int, Decimal, str, str] | None:
    if raw is None:
        return None
    try:
        if len(raw) > 2048:
            raise ValueError
        version, revision, deadline, limit, claimed, product, scope = json.loads(
            base64.b64decode(raw, altchars=b"-_", validate=True)
        )
        if (version != 1 or not isinstance(revision, str) or len(revision) != 32
                or type(limit) is not int or not 1 <= limit <= MAX_PAGE
                or not all(isinstance(value, str) and value and "\0" not in value
                           for value in (product, scope, deadline, claimed))):
            raise ValueError
        until, pct = datetime.fromisoformat(deadline), Decimal(claimed)
        if until.utcoffset() is None or not pct.is_finite() or not 0 <= pct <= 100:
            raise ValueError
        return revision, until, limit, pct, product, scope
    except (ValueError, TypeError, InvalidOperation, binascii.Error) as exc:
        raise InvalidSettings("invalid_cursor", status=400) from exc


def _entry(row) -> dict:
    offer = {field: row[field] for field in ("chain", "store_id", "product_key", "scope_id", "title", "url", "image",
                                             "price", "old_price", "stock", "stock_qty", "unit_price", "unit_price_unit")}
    offer.update(price_scope="chain" if row["scope_id"] == "*" else "store", seen_at=row["observed_at"],
                 last_seen=row["observed_at"], promotion_ends_at=row["promo_ends_at"])
    return {"id": f"catalog:{row['product_key']}:{row['scope_id']}", "source": "catalog",
            "offer": json_fields(offer), "evaluation": row["evaluation"]}


async def read_catalog_fakes(conn: Connection, *, targets: list[dict], watches: list[dict], now: datetime,
                             policy_revision: int, default_limit: int, raw_limit: str | None,
                             raw_cursor: str | None) -> dict:
    cursor = _cursor(raw_cursor)
    if raw_limit is not None:
        if not raw_limit.isascii() or not raw_limit.isdecimal() or len(raw_limit) > 3:
            raise InvalidSettings("invalid_limit", status=400)
        limit = int(raw_limit)
        if not 1 <= limit <= MAX_PAGE:
            raise InvalidSettings("invalid_limit", status=400)
    else:
        limit = cursor[2] if cursor else default_limit
    if cursor and (cursor[1] <= now or cursor[2] != limit):
        raise InvalidSettings("selection_changed", status=409)
    if not targets:
        if cursor:
            raise InvalidSettings("selection_changed", status=409)
        return {"total": None, "items": [], "truncated": False, "next_cursor": None, "valid_until": None,
                "revision": None, "observed_at": now.isoformat(), "policy_revision": policy_revision}

    keys = sorted({(row["offer"]["product_key"], row["offer"]["store_id"] if row["offer"]["price_scope"] == "store" else "*")
                   for row in watches})
    rows = await conn.fetch(_SQL, now, [dict(product_key=key, scope_id=scope) for key, scope in keys],
                            *(cursor[3:] if cursor else (None, None, None)), limit, policy_revision,
                            sorted(targets, key=lambda target: (target["chain"], target["store_id"])))
    first = rows[0]
    revision, until, total = first["revision"], first["valid_until"], first["total"]
    if cursor and (revision != cursor[0] or until != cursor[1]):
        raise InvalidSettings("selection_changed", status=409)
    more = first["total"] is not None and len(rows) > limit and first["product_key"] is not None
    if more:
        rows.pop()
    items = [_entry(row) for row in rows if row["product_key"] is not None]
    next_cursor = None
    if more and items:
        last = rows[-1]
        token = [1, revision, until.isoformat(), limit, str(last["claimed"]), last["product_key"], last["scope_id"]]
        next_cursor = base64.urlsafe_b64encode(json.dumps(token, separators=(",", ":")).encode()).decode()
    return {"total": total, "items": items, "truncated": more, "next_cursor": next_cursor,
            "valid_until": until.isoformat() if until else None, "revision": revision,
            "observed_at": now.isoformat(), "policy_revision": policy_revision}
