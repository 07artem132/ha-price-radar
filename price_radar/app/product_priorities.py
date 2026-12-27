"""Особисті пріоритети, оцінки точних варіантів і винятки категорій D12."""

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .db import Database

if TYPE_CHECKING:
    from asyncpg import Connection

_VARIANT = re.compile(r"(?:gtin|product|sku|food-exact-v1):[0-9a-f]{64}")
_CATEGORY = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CRITERIA = frozenset({"price", "composition", "public", "experience"})
_PROFILE = "(SELECT profile FROM product_priority_profiles WHERE ha_user_id = $1)"
_HIDDEN = "ARRAY(SELECT category FROM product_hidden_categories WHERE ha_user_id = $1 ORDER BY category)"
_REVISION = "(SELECT revision FROM product_priority_revisions WHERE ha_user_id = $1)"


@dataclass(frozen=True, slots=True)
class PriorityContext:
    hidden: list[str]
    weights: dict[str, int]
    order: str
    revision: int


def _profile(value: object) -> bool:
    if not isinstance(value, dict) or value.keys() != {"order", "weights"}:
        return False
    weights = value["weights"]
    return (value["order"] in ("default", "priorities") and isinstance(weights, dict)
            and weights.keys() == _CRITERIA
            and all(type(weight) is int and 0 <= weight <= 100 for weight in weights.values()))


def _entry(value: object) -> bool:
    if not isinstance(value, dict) or value.keys() != {"ingredients", "composition", "experience"}:
        return False
    text = value["ingredients"]
    if not isinstance(text, str) or len(text) > 1000 or re.search(r"[\x00\ud800-\udfff]", text):
        return False
    for rating in (value["experience"], value["composition"]):
        if rating is not None and not (type(rating) is int and 1 <= rating <= 5):
            return False
    return bool(text.strip()) or (value["composition"] is None and value["experience"] is not None)


async def read_priority_context(conn: 'Connection', owner: str) -> PriorityContext:
    """Знімок профілю для видачі без читання оцінок усіх варіантів."""
    row = await conn.fetchrow(f"""
        SELECT {_PROFILE} AS profile, {_HIDDEN} AS hidden, COALESCE({_REVISION}, 0) AS revision
    """, owner)
    profile = row["profile"]
    return PriorityContext(row["hidden"], profile["weights"] if profile else dict.fromkeys(_CRITERIA, 25),
                           profile["order"] if profile else "default", row["revision"])


async def read_priorities(database: Database, owner: str) -> dict:
    async with database.acquire() as conn:
        return dict(await conn.fetchrow(f"""
            SELECT {_PROFILE} AS profile, {_HIDDEN} AS hidden_categories,
                   COALESCE(jsonb_object_agg(variant_key, entry), '{{}}'::jsonb) AS entries
            FROM product_personal_entries WHERE ha_user_id = $1
        """, owner))


def _changes(payload: dict) -> tuple[tuple[str, tuple], ...] | None:
    match payload:
        case {"profile": profile} if len(payload) == 1 and _profile(profile):
            return (("""
                INSERT INTO product_priority_profiles (ha_user_id, profile) VALUES ($1, $2)
                ON CONFLICT (ha_user_id) DO UPDATE SET profile = excluded.profile
                WHERE product_priority_profiles.profile IS DISTINCT FROM excluded.profile
            """, (profile,)),)
        case {"key": str() as key, "entry": entry} if len(payload) == 2 and _VARIANT.fullmatch(key):
            if entry is None:
                return (("DELETE FROM product_personal_entries WHERE ha_user_id = $1 AND variant_key = $2", (key,)),)
            if _entry(entry):
                return (("""
                    INSERT INTO product_personal_entries (ha_user_id, variant_key, entry) VALUES ($1, $2, $3)
                    ON CONFLICT (ha_user_id, variant_key) DO UPDATE SET entry = excluded.entry
                    WHERE product_personal_entries.entry IS DISTINCT FROM excluded.entry
                """, (key, entry)),)
        case {"category": str() as category, "hidden": bool() as hidden} if len(payload) == 2 and _CATEGORY.fullmatch(category):
            if hidden:
                return (("""
                    INSERT INTO product_hidden_categories (ha_user_id, category) VALUES ($1, $2)
                    ON CONFLICT DO NOTHING
                """, (category,)),)
            return (("DELETE FROM product_hidden_categories WHERE ha_user_id = $1 AND category = $2", (category,)),)
        case {"import": {"profile": profile, "entries": dict() as entries}} if len(payload) == 1:
            if len(payload["import"]) != 2 or (profile is not None and not _profile(profile)):
                return None
            if not all(isinstance(key, str) and _VARIANT.fullmatch(key) and _entry(entry)
                       for key, entry in entries.items()):
                return None
            changes = []
            if profile is not None:
                changes.append(("""
                    INSERT INTO product_priority_profiles (ha_user_id, profile) VALUES ($1, $2)
                    ON CONFLICT DO NOTHING
                """, (profile,)))
            if entries:
                changes.append(("""
                    INSERT INTO product_personal_entries (ha_user_id, variant_key, entry)
                    SELECT $1, key, value FROM jsonb_each($2::jsonb) ORDER BY key ON CONFLICT DO NOTHING
                """, (entries,)))
            return tuple(changes)
    return None


async def save_priorities(database: Database, owner: str, payload: dict) -> bool:
    changes = _changes(payload)
    if changes is None:
        return False
    if not changes:
        return True
    async with database.acquire() as conn, conn.transaction():
        if payload.get("hidden") is True and not await conn.fetchval("""
            SELECT 1 FROM catalog_registry_state s
            JOIN catalog_registry_categories c ON c.version = s.active_version
            WHERE s.singleton AND c.key = $1 FOR SHARE OF s
        """, payload["category"]):
            return False
        changed = False
        for sql, args in changes:
            result = await conn.execute(sql, owner, *args)
            changed |= not result.endswith(" 0")
        if changed:
            await conn.execute("""
                INSERT INTO product_priority_revisions (ha_user_id, revision) VALUES ($1, 1)
                ON CONFLICT (ha_user_id) DO UPDATE SET revision = product_priority_revisions.revision + 1
            """, owner)
    return True
