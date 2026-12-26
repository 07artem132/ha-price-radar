"""Адміністративний попередній перегляд без запису та без звернень до магазинів."""

from ..db import Database
from ..discovery import Discovery
from ..settings import CATALOG_POLICY_FIELDS, SCHEMA_VERSION, InvalidSettings
from .scope import CollectionScope
from .taxonomy import CATEGORIES, CLASSIFICATION_VERSION, category_for

SETTINGS = {field.key.removeprefix('catalog_'): field.key for field in CATALOG_POLICY_FIELDS}


def scope_patch(data: dict) -> dict:
    keys = data.keys() - {'revision'}
    if 'revision' not in data or not keys or not keys <= SETTINGS.keys():
        raise InvalidSettings('invalid_collection_scope')
    return {'schema_version': SCHEMA_VERSION, 'revision': data['revision'],
            'values': {SETTINGS[key]: data[key] for key in keys}}


async def preview(database: Database, discovery: Discovery, data: dict) -> dict:
    config, current = await database.settings_state()
    projected = discovery.policy.patch(current, scope_patch(data), is_admin=True)
    view = discovery.policy.response(projected, config, include_admin=True)
    scope = CollectionScope.from_policy(view)
    chains = {store.chain for store in await discovery.selected_stores()}
    affected = set()
    if scope.restricted and chains:
        async with database.acquire() as connection:
            rows = await connection.fetch('''
                SELECT DISTINCT w.id, w.title, p.chain, p.category
                FROM watch_products wp JOIN products p USING (product_key) JOIN watches w ON w.id = wp.watch_id
                WHERE wp.role <> 'excluded' AND NOT w.dismissed AND p.chain = ANY($1::text[])
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
            ''', list(chains))
        for row in rows:
            if scope.decide((category_for(row['chain'], row['category']),)) != 'accepted':
                affected.add((row['title'], row['id']))
    return {
        'classification_version': CLASSIFICATION_VERSION,
        'categories': [{'key': node.key, 'parent': node.parent, 'title': node.title,
                        'outcome': scope.decide((node.key,))} for node in CATEGORIES],
        'chains': sorted(discovery.registry[chain].name for chain in chains),
        'watches': [title for title, _ in sorted(affected)],
        'empty': scope.empty,
        'restricted': scope.restricted,
    }
