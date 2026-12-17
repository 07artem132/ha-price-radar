"""Приватна політика порівняння й оцінки точних варіантів, незалежні від каталогу."""

import re

from .db import Database

_VARIANT = re.compile(r"(?:gtin|product|sku):[0-9a-f]{64}")
_CRITERIA = {"price", "composition", "public", "experience"}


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


async def read_priorities(database: Database, owner: str) -> dict:
    async with database.acquire() as conn:
        return dict(await conn.fetchrow("""
            SELECT (SELECT profile FROM product_priority_profiles WHERE ha_user_id = $1) AS profile,
                   COALESCE(jsonb_object_agg(variant_key, entry), '{}'::jsonb) AS entries
              FROM product_personal_entries WHERE ha_user_id = $1
        """, owner))


async def save_priorities(database: Database, owner: str, payload: dict) -> bool:
    match payload:
        case {"profile": profile} if len(payload) == 1 and _profile(profile):
            async with database.acquire() as conn:
                await conn.execute("""
                    INSERT INTO product_priority_profiles (ha_user_id, profile) VALUES ($1, $2)
                    ON CONFLICT (ha_user_id) DO UPDATE SET profile = excluded.profile
                """, owner, profile)
        case {"key": str() as key, "entry": entry} if len(payload) == 2 and _VARIANT.fullmatch(key):
            if entry is not None and not _entry(entry):
                return False
            async with database.acquire() as conn:
                if entry is None:
                    await conn.execute("DELETE FROM product_personal_entries WHERE ha_user_id = $1 AND variant_key = $2",
                                       owner, key)
                else:
                    await conn.execute("""
                        INSERT INTO product_personal_entries (ha_user_id, variant_key, entry) VALUES ($1, $2, $3)
                        ON CONFLICT (ha_user_id, variant_key) DO UPDATE SET entry = excluded.entry
                    """, owner, key, entry)
        case {"import": {"profile": profile, "entries": dict() as entries}} if len(payload) == 1:
            if len(payload["import"]) != 2 or (profile is not None and not _profile(profile)):
                return False
            if not all(_VARIANT.fullmatch(key) and _entry(entry) for key, entry in entries.items()):
                return False
            async with database.acquire() as conn, conn.transaction():
                if profile is not None:
                    await conn.execute("""
                        INSERT INTO product_priority_profiles (ha_user_id, profile) VALUES ($1, $2)
                        ON CONFLICT DO NOTHING
                    """, owner, profile)
                await conn.execute("""
                    INSERT INTO product_personal_entries (ha_user_id, variant_key, entry)
                    SELECT $1, key, value FROM jsonb_each($2::jsonb) ORDER BY key ON CONFLICT DO NOTHING
                """, owner, entries)
        case _:
            return False
    return True
