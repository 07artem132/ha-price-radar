"""Чернетка дерева категорій. Зміна чернетки не публікує новий довідник."""

import re
from datetime import datetime

from .db import Database
from .settings import InvalidSettings

_KEY = re.compile(r"[a-z][a-z0-9_]{0,63}")
_DRAFT = "catalog.registry.draft"


def _label(value: object, limit: int) -> bool:
    return isinstance(value, str) and 0 < len(value) <= limit and value.strip() == value and value.isprintable()


def _categories(value: object) -> list[dict]:
    if not isinstance(value, list) or not value:
        raise InvalidSettings("invalid_catalog_categories")
    parents = {}
    for category in value:
        if not isinstance(category, dict) or category.keys() != {"key", "title", "parent"}:
            raise InvalidSettings("invalid_catalog_category")
        key, parent = category["key"], category["parent"]
        if (not isinstance(key, str) or not _KEY.fullmatch(key) or key in parents
                or not _label(category["title"], 160) or parent is not None and not isinstance(parent, str)):
            raise InvalidSettings("invalid_catalog_category")
        parents[key] = parent
    resolved = set()
    for key in parents:
        path = set()
        while key is not None and key not in resolved:
            if key in path or key not in parents:
                raise InvalidSettings("invalid_category_parent")
            path.add(key)
            key = parents[key]
        resolved.update(path)
    return value


async def registry_draft(database: Database) -> dict:
    async with database.acquire() as conn:
        return await conn.fetchval("SELECT value - 'author' FROM settings WHERE key = $1", _DRAFT) or {
            "revision": 0, "categories": [],
        }


async def save_registry_draft(database: Database, data: dict, author: str, now: datetime) -> dict:
    if (data.keys() != {"revision", "reason", "categories"} or type(data["revision"]) is not int
            or not 0 <= data["revision"] < 2**63 - 1 or not _label(data["reason"], 500)):
        raise InvalidSettings("invalid_registry_draft")
    revision = data["revision"]
    draft = {"revision": revision + 1, "categories": _categories(data["categories"]),
             "reason": data["reason"], "edited_at": now.isoformat()}
    async with database.acquire() as conn:
        if revision == 0:
            changed = await conn.fetchval("""
                INSERT INTO settings (key, value) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING true
            """, _DRAFT, {**draft, "author": author})
        else:
            changed = await conn.fetchval("""
                UPDATE settings SET value = $2 WHERE key = $1 AND (value->>'revision')::bigint = $3 RETURNING true
            """, _DRAFT, {**draft, "author": author}, revision)
        if not changed:
            raise InvalidSettings("stale_registry_draft", status=409)
    return draft
