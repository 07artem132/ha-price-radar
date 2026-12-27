"""Адміністративний реєстр D8 і спільний транзакційний знімок D13."""

from collections import defaultdict
from datetime import datetime
from itertools import batched
from typing import TYPE_CHECKING

from .catalog.taxonomy import INITIAL_CATEGORIES, TAXONOMY_V2_ADDITIONS, Category, provider_category_keys
from .catalog_contracts import categories, example_results, fields, json_number, label
from .settings import CATALOG_EXCLUSIONS, CATALOG_INCLUSIONS, InvalidSettings

if TYPE_CHECKING:
    from asyncpg import Connection

    from .db import Database

_BATCH_SIZE = 256
_POLICY_KEYS = (CATALOG_EXCLUSIONS.key, CATALOG_INCLUSIONS.key)
_IDENTITY = ("category", "kind", "unit", "basis", "multiple", "matching_role", "handler")


def _revision(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**63 - 1


async def _insert(conn: 'Connection', sql: str, rows) -> None:
    for batch in batched(rows, _BATCH_SIZE):
        await conn.executemany(sql, batch)


async def _write_version(conn: 'Connection', tree: tuple[Category, ...], descriptors: dict,
                         base: int, author: str, reason: str, now: datetime) -> int:
    version = await conn.fetchval("""
        INSERT INTO catalog_registry_versions (base_revision, author, reason, created_at)
        VALUES ($1, $2, $3, $4) RETURNING version
        """, base, author, reason, now)
    await _insert(conn, """
        INSERT INTO catalog_registry_categories (version, position, key, title, parent) VALUES ($1, $2, $3, $4, $5)
        """, ((version, pos, node.key, node.title, node.parent) for pos, node in enumerate(tree)))
    await _insert(conn, """
        INSERT INTO catalog_registry_fields (version, key, category, title, kind, unit, basis, multiple,
                                             minimum, maximum, filters, matching_role, handler)
        VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
        """, ((version, key, info["category"], info["title"], info["kind"], info["unit"], info["basis"],
              info["multiple"], info["minimum"], info["maximum"], info["filters"], info["matching_role"], info["handler"])
              for key, info in descriptors.items()))
    await _insert(conn, """
        INSERT INTO catalog_registry_values (version, field, key, title) VALUES ($1, $2, $3, $4)
        """, ((version, key, option, data["title"]) for key, info in descriptors.items()
              for option, data in info["values"].items()))
    await _insert(conn, """
        INSERT INTO catalog_registry_labels (version, field, value_key, locale, title) VALUES ($1, $2, $3, $4, $5)
        """, ((version, key, option, locale, title) for key, info in descriptors.items()
              for option, data in (("", info), *info["values"].items()) for locale, title in data["labels"].items()))
    await conn.execute("INSERT INTO catalog_registry_seals (version) VALUES ($1)", version)
    return version


async def _audit(conn: 'Connection', action: str, revision: int, version: int, author: str,
                 reason: str, now: datetime, report: dict | None = None) -> None:
    await conn.execute("""
        INSERT INTO catalog_registry_audit (action, revision, version, author, reason, at, report)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        """, action, revision, version, author, reason, now, report)


async def _build_projection(conn: 'Connection', version: int, previous: int | None,
                            tree: tuple[Category, ...], descriptors: dict) -> None:
    if await conn.fetchval("SELECT EXISTS (SELECT FROM catalog_registry_projections WHERE version = $1)", version):
        return
    if descriptors:
        for keys in batched((node.key for node in tree), _BATCH_SIZE):
            await conn.execute("""
                WITH RECURSIVE ancestry(category, ancestor) AS (
                    SELECT key, key FROM catalog_registry_categories WHERE version = $1 AND key = ANY($2::text[])
                    UNION ALL
                    SELECT a.category, c.parent FROM ancestry a
                    JOIN catalog_registry_categories c ON c.version = $1 AND c.key = a.ancestor
                    WHERE c.parent IS NOT NULL
                )
                INSERT INTO catalog_registry_projected_fields (version, category, field)
                SELECT $1, a.category, f.key FROM ancestry a
                JOIN catalog_registry_fields f ON f.version = $1 AND f.category = a.ancestor
                """, version, keys)
    await conn.execute("INSERT INTO catalog_registry_projections (version, previous_version) VALUES ($1, $2)",
                       version, previous)


async def seed_catalog_registry(conn: 'Connection', now: datetime) -> None:
    """Запускається лише в транзакції міграції реєстру."""
    reason = "Початковий довідник категорій"
    version = await _write_version(conn, INITIAL_CATEGORIES, {}, 0, "system", reason, now)
    await _build_projection(conn, version, None, INITIAL_CATEGORIES, {})
    await conn.execute("INSERT INTO catalog_registry_state (revision, active_version) VALUES (1, $1)", version)
    await _audit(conn, "seed", 1, version, "system", reason, now)


async def _tree(conn: 'Connection', version: int) -> tuple[Category, ...]:
    return tuple(Category(*row) for row in await conn.fetch("""
        SELECT key, title, parent FROM catalog_registry_categories WHERE version = $1 ORDER BY position
        """, version))


async def active_catalog_version(conn: 'Connection', *, lock: bool) -> tuple[int, int]:
    """Під час перевірки вже завантаженого дерева достатньо його ревізії."""
    query = "SELECT active_version, revision FROM catalog_registry_state WHERE singleton"
    version, revision = await conn.fetchrow(query + " FOR SHARE" if lock else query)
    return version, revision


async def active_catalog_tree(conn: 'Connection', *, lock: bool = False) -> tuple[tuple[Category, ...], int]:
    """Знімок дерева і ревізія; lock=True тримає активацію до завершення транзакції запису."""
    version, revision = await active_catalog_version(conn, lock=lock)
    return await _tree(conn, version), revision


async def validate_collection_keys(conn: 'Connection', values: dict, previous: dict) -> None:
    changed = {key: values[key] for key in _POLICY_KEYS if key in values and values[key] != previous.get(key)}
    if any(changed.values()):
        tree, _ = await active_catalog_tree(conn, lock=True)
        known = {category.key for category in tree}
        for key, configured in changed.items():
            if not known.issuperset(configured):
                raise InvalidSettings("unknown_catalog_policy_category", field=key)


async def _descriptors(conn: 'Connection', version: int) -> dict[str, dict]:
    result = {}
    for row in await conn.fetch("""
        SELECT key, category, title, kind, unit, basis, multiple, minimum, maximum, filters, matching_role, handler
        FROM catalog_registry_fields WHERE version = $1 ORDER BY key
        """, version):
        field = dict(row)
        result[field.pop("key")] = {**field, "values": {}, "labels": {}}
    if result:
        for field, key, title in await conn.fetch("""
            SELECT field, key, title FROM catalog_registry_values WHERE version = $1 ORDER BY field, key
            """, version):
            result[field]["values"][key] = {"title": title, "labels": {}}
        for field, key, locale, title in await conn.fetch("""
            SELECT field, value_key, locale, title FROM catalog_registry_labels WHERE version = $1
            """, version):
            target = result[field]["values"][key] if key else result[field]
            target["labels"][locale] = title
    return result


def _content(tree: tuple[Category, ...], descriptors: dict) -> dict:
    return {"categories": [{"key": node.key, "title": node.title, "parent": node.parent} for node in tree],
            "fields": [{**field, "key": key, "minimum": json_number(field["kind"], field["minimum"]),
                        "maximum": json_number(field["kind"], field["maximum"]),
                        "values": [{"key": option, **value} for option, value in field["values"].items()]}
                       for key, field in descriptors.items()]}


async def _version(conn: 'Connection', version: int) -> dict:
    meta = await conn.fetchrow("""
        SELECT base_revision, author, reason, created_at FROM catalog_registry_versions WHERE version = $1
        """, version)
    if meta is None:
        raise InvalidSettings("unknown_catalog_version", status=404)
    category_fields = dict(await conn.fetch("""
        SELECT category, array_agg(field ORDER BY field) FROM catalog_registry_projected_fields
        WHERE version = $1 GROUP BY category
        """, version))
    return {"version": version, **dict(meta), "created_at": meta["created_at"].isoformat(),
            **_content(await _tree(conn, version), await _descriptors(conn, version)), "category_fields": category_fields}


async def _state(conn: 'Connection', *, edit: bool = False):
    query = "SELECT revision, active_version, draft_revision, draft_version FROM catalog_registry_state WHERE singleton"
    return await conn.fetchrow(query + " FOR UPDATE" if edit else query)


async def upgrade_catalog_taxonomy(conn: 'Connection', now: datetime) -> None:
    """0054: доповнює реєстр один раз, не переписуючи опубліковані описи чи правила."""
    state = await _state(conn, edit=True)
    active, draft, revision = state["active_version"], state["draft_version"], state["revision"]
    tree = await _tree(conn, active)
    draft_tree = await _tree(conn, draft) if draft is not None else ()
    parents = {node.key: node.parent for node in tree}
    draft_parents = {node.key: node.parent for node in draft_tree}
    published = {row["key"] for row in await conn.fetch("""
        SELECT DISTINCT c.key FROM catalog_registry_categories c WHERE c.key = ANY($1::text[])
          AND EXISTS (SELECT FROM catalog_registry_audit a
                      WHERE a.version = c.version AND a.action IN ('seed', 'activate', 'taxonomy'))
        """, [node.key for node in TAXONOMY_V2_ADDITIONS])}

    compatible = provider_category_keys(parents)
    additions = []
    for node in TAXONOMY_V2_ADDITIONS:
        # Не відновлюємо відкочений вузол і не привласнюємо ключ із власною семантикою.
        if (node.key in parents or node.key in published
                or draft_parents.get(node.key, node.parent) != node.parent
                or (node.parent is not None and node.parent not in compatible)):
            continue
        additions.append(node)
        compatible.add(node.key)
    if not additions:
        return

    reason = "Розширення довідника за перевіреними категоріями магазинів"
    tree += tuple(additions)
    descriptors = await _descriptors(conn, active)
    version = await _write_version(conn, tree, descriptors, revision, "system", reason, now)
    await _build_projection(conn, version, active, tree, descriptors)
    revision += 1
    await _audit(conn, "taxonomy", revision, version, "system", reason, now)

    if draft is not None:
        meta = await conn.fetchrow("SELECT author, reason FROM catalog_registry_versions WHERE version = $1", draft)
        draft_tree += tuple(node for node in additions if node.key not in draft_parents)
        draft = await _write_version(conn, draft_tree, await _descriptors(conn, draft),
                                     revision, meta["author"], meta["reason"], now)
        await _audit(conn, "draft", revision, draft, "system", reason, now)

    await conn.execute("""
        UPDATE catalog_registry_state SET revision = $1, active_version = $2, draft_version = $3,
            draft_revision = draft_revision + 1 WHERE singleton
        """, revision, version, draft)


async def _report(conn: 'Connection', version: int) -> dict | None:
    return await conn.fetchval("""
        SELECT report FROM catalog_registry_audit WHERE version = $1 AND action = 'check' ORDER BY id DESC LIMIT 1
        """, version)


async def _draft(conn: 'Connection', state) -> dict:
    version = state["draft_version"]
    if version is None:
        active = await _version(conn, state["active_version"])
        draft = {"version": None, "categories": active["categories"], "fields": active["fields"],
                 "category_fields": active["category_fields"], "report": None}
    else:
        draft = {**await _version(conn, version), "report": await _report(conn, version)}
    return {**draft, "revision": state["draft_revision"], "base_revision": state["revision"],
            "active_version": state["active_version"]}


async def registry_draft(database: 'Database') -> dict:
    async with database.acquire() as conn, conn.transaction(isolation="repeatable_read", readonly=True):
        return await _draft(conn, await _state(conn))


async def registry_active(database: 'Database') -> dict:
    async with database.acquire() as conn:
        state = await _state(conn)
        return {**await _version(conn, state["active_version"]), "revision": state["revision"]}


async def registry_version(database: 'Database', version: int) -> dict:
    async with database.acquire() as conn:
        return await _version(conn, version)


async def registry_history(database: 'Database') -> dict:
    async with database.acquire() as conn:
        rows = await conn.fetch("""
            SELECT id, action, revision, version, author, reason, at, report FROM catalog_registry_audit ORDER BY id DESC
            """)
        return {"events": [{**dict(row), "at": row["at"].isoformat()} for row in rows]}


async def _compatible(conn: 'Connection', active: int, tree: tuple[Category, ...], descriptors: dict) -> None:
    parents = {node.key: node.parent for node in tree}
    # Ключі чинного дерева не можна прибрати під час публікації; старі ключі після відкату не можна перевизначити.
    for key, parent, current in await conn.fetch("""
        SELECT DISTINCT c.key, c.parent, c.version = $1 AS is_active FROM catalog_registry_categories c
        WHERE EXISTS (SELECT FROM catalog_registry_audit a
                      WHERE a.version = c.version AND a.action IN ('seed', 'activate', 'taxonomy'))
        """, active):
        if (current and key not in parents) or (key in parents and parent != parents[key]):
            raise InvalidSettings("incompatible_catalog_category", field=key)
    for row in await conn.fetch("""
        SELECT DISTINCT f.key, f.category, f.kind, f.unit, f.basis, f.multiple, f.matching_role, f.handler
        FROM catalog_registry_fields f WHERE f.key = ANY($1::text[]) AND EXISTS (
            SELECT FROM catalog_registry_audit a WHERE a.version = f.version AND a.action IN ('activate', 'taxonomy'))
        """, list(descriptors)):
        field = descriptors[row["key"]]
        if any(field[attr] != row[attr] for attr in _IDENTITY):
            raise InvalidSettings("incompatible_catalog_field", field=row["key"])
    for key, option in await conn.fetch("""
        SELECT DISTINCT v.field, v.key FROM catalog_registry_values v WHERE v.field = ANY($1::text[]) AND EXISTS (
            SELECT FROM catalog_registry_audit a WHERE a.version = v.version AND a.action IN ('activate', 'taxonomy'))
        """, list(descriptors)):
        if option not in descriptors[key]["values"]:
            raise InvalidSettings("incompatible_catalog_value", field=key)


async def save_registry_draft(database: 'Database', data: dict, author: str, now: datetime) -> dict:
    if (not {"revision", "reason", "categories"} <= data.keys()
            or data.keys() - {"revision", "reason", "categories", "fields"}
            or not _revision(data["revision"]) or not label(data["reason"], 500)):
        raise InvalidSettings("invalid_registry_draft")
    tree = categories(data["categories"])
    async with database.acquire() as conn, conn.transaction():
        state = await _state(conn, edit=True)
        if data["revision"] != state["draft_revision"]:
            raise InvalidSettings("stale_registry_draft", status=409)
        source = state["draft_version"] or state["active_version"]
        descriptors = fields(data["fields"], tree) if "fields" in data else await _descriptors(conn, source)
        if "fields" not in data:
            known = {node.key for node in tree}
            if any(field["category"] not in known for field in descriptors.values()):
                raise InvalidSettings("invalid_catalog_field")
        await _compatible(conn, state["active_version"], tree, descriptors)
        revision, reason = state["revision"], data["reason"]
        version = await _write_version(conn, tree, descriptors, revision, author, reason, now)
        changed = await conn.fetchrow("""
            UPDATE catalog_registry_state SET draft_version = $1, draft_revision = draft_revision + 1
            WHERE singleton RETURNING revision, active_version, draft_revision, draft_version
            """, version)
        await _audit(conn, "draft", revision, version, author, reason, now)
        return await _draft(conn, changed)


def _changed_groups(previous_tree, tree, previous_fields, descriptors) -> list[str]:
    old = {category.key: category for category in previous_tree}
    new = {category.key: category for category in tree}
    changed = {key for key in old.keys() | new.keys() if old.get(key) != new.get(key)}
    impacted = {(descriptors.get(key) or previous_fields[key])["category"]
                for key in previous_fields.keys() | descriptors.keys() if previous_fields.get(key) != descriptors.get(key)}
    if impacted:
        children = defaultdict(list)
        for node in tree:
            children[node.parent].append(node.key)
        pending = list(impacted)
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in impacted:
                    impacted.add(child)
                    pending.append(child)
    return sorted(changed | impacted)


async def check_registry_draft(database: 'Database', data: dict, author: str, now: datetime) -> dict:
    if (data.keys() != {"revision", "examples"} or not _revision(data["revision"])
            or not isinstance(data["examples"], list) or not data["examples"]):
        raise InvalidSettings("invalid_registry_check")
    async with database.acquire() as conn, conn.transaction():
        state = await _state(conn, edit=True)
        version = state["draft_version"]
        if version is None or data["revision"] != state["draft_revision"]:
            raise InvalidSettings("stale_registry_draft", status=409)
        tree, descriptors = await _tree(conn, version), await _descriptors(conn, version)
        examples = data["examples"]
        results = example_results(examples, tree, descriptors)
        active = state["active_version"]
        previous_fields = await _descriptors(conn, active)
        uncovered = {key for key, field in descriptors.items() if previous_fields.get(key) != field}
        for result in results:
            if result.get("passed"):
                uncovered.difference_update(examples[result["index"]]["values"])
        report = {"revision": data["revision"], "base_revision": state["revision"], "version": version,
                  "passed": not uncovered and all(result.get("passed", False) for result in results),
                  "examples": results, "uncovered_fields": sorted(uncovered),
                  "changed_groups": _changed_groups(await _tree(conn, active), tree, previous_fields, descriptors)}
        if report["passed"]:
            await _build_projection(conn, version, active, tree, descriptors)
        reason = await conn.fetchval("SELECT reason FROM catalog_registry_versions WHERE version = $1", version)
        await _audit(conn, "check", state["revision"], version, author, reason, now, report)
        return report


async def _switch(conn: 'Connection', action: str, revision: int, version: int, author: str,
                  reason: str, now: datetime) -> dict:
    revision += 1
    await conn.execute("""
        UPDATE catalog_registry_state SET revision = $1, active_version = $2,
            draft_version = NULL, draft_revision = draft_revision + 1 WHERE singleton
        """, revision, version)
    await _audit(conn, action, revision, version, author, reason, now)
    return {"revision": revision, "version": version}


async def activate_registry(database: 'Database', data: dict, author: str, now: datetime) -> dict:
    if (data.keys() != {"revision", "draft_revision", "reason"} or not _revision(data["revision"])
            or not _revision(data["draft_revision"]) or not label(data["reason"], 500)):
        raise InvalidSettings("invalid_registry_activation")
    async with database.acquire() as conn, conn.transaction():
        state = await _state(conn, edit=True)
        if data["revision"] != state["revision"]:
            raise InvalidSettings("stale_catalog_revision", status=409)
        version = state["draft_version"]
        if version is None or data["draft_revision"] != state["draft_revision"]:
            raise InvalidSettings("stale_registry_draft", status=409)
        report = await _report(conn, version)
        if report is None or not report["passed"]:
            raise InvalidSettings("unchecked_registry_draft", status=409)
        return await _switch(conn, "activate", state["revision"], version, author, data["reason"], now)


async def rollback_registry(database: 'Database', data: dict, author: str, now: datetime) -> dict:
    if data.keys() != {"revision", "reason"} or not _revision(data["revision"]) or not label(data["reason"], 500):
        raise InvalidSettings("invalid_registry_rollback")
    async with database.acquire() as conn, conn.transaction():
        state = await _state(conn, edit=True)
        revision, active = state["revision"], state["active_version"]
        if data["revision"] != revision:
            raise InvalidSettings("stale_catalog_revision", status=409)
        target = await conn.fetchval("SELECT previous_version FROM catalog_registry_projections WHERE version = $1", active)
        if target is None:
            raise InvalidSettings("no_catalog_rollback", status=409)
        lost = {node.key for node in await _tree(conn, active)} - {node.key for node in await _tree(conn, target)}
        if lost:
            policy = await conn.fetch("SELECT value FROM settings WHERE key = ANY($1::text[])",
                                      [f"policy.{key}" for key in _POLICY_KEYS])
            if any(not lost.isdisjoint(row["value"]) for row in policy):
                raise InvalidSettings("catalog_rollback_policy_conflict", status=409)
        return await _switch(conn, "rollback", revision, target, author, data["reason"], now)
