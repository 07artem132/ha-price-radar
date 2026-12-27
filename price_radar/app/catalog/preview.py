"""Адміністративний попередній перегляд без запису та без звернень до магазинів."""

from ..catalog_registry import active_catalog_tree
from ..db import Database
from ..discovery import Discovery
from ..online.selection import parse_targets, selection_impact
from ..providers.atb_selection import select_atb_catalog
from ..settings import CATALOG_POLICY_FIELDS, SCHEMA_VERSION, InvalidSettings
from .eligibility import unsupported_reason
from .scope import CollectionScope
from .taxonomy import CLASSIFICATION_VERSION

SETTINGS = {field.key.removeprefix('catalog_'): field.key for field in CATALOG_POLICY_FIELDS}


def scope_patch(data: dict) -> dict:
    keys = data.keys() - {'revision'}
    if 'revision' not in data or not keys or not keys <= SETTINGS.keys():
        raise InvalidSettings('invalid_collection_scope')
    return {'schema_version': SCHEMA_VERSION, 'revision': data['revision'],
            'values': {SETTINGS[key]: data[key] for key in keys}}


def _chain_impact(discovery, chains, view, scope, tree):
    result = []
    for chain in sorted(chains, key=lambda key: discovery.registry[key].name):
        provider = discovery.registry[chain]
        reason = 'empty_scope' if scope.empty else unsupported_reason(provider, scope)
        groups = []
        if not reason and scope.restricted:
            # Лише точні відповідності активного дерева, а не всі нащадки вибраного вузла.
            keys = scope.mapped_groups(chain)
            groups = [node.key for node in tree if node.key in keys]
        result.append({
            'chain': chain, 'name': provider.name,
            'enabled': view['chains'][chain]['catalog_enabled']['value'],
            'reason': reason, 'groups': groups, 'showcase': provider.catalog == 'atb',
            'direct_groups': not reason and scope.selected_only and (
                provider.catalog in ('zakaz', 'varus')
                or provider.catalog == 'atb' and select_atb_catalog(scope).direct
                or provider.catalog == 'silpo' and provider.provider.catalog_selects(scope.selected_codes(chain))
            ),
        })
    return result


async def preview(database: Database, discovery: Discovery, data: dict) -> dict:
    chains = {store.chain for store in await discovery.selected_stores()}
    affected = set()
    async with database.acquire() as connection, connection.transaction(isolation='repeatable_read', readonly=True):
        config, current = await database._settings_state(connection)
        projected = discovery.policy.patch(current, scope_patch(data), is_admin=True)
        view = discovery.policy.response(projected, config, include_admin=True)
        tree, _ = await active_catalog_tree(connection)
        scope = CollectionScope.from_policy(view, tree)
        online = parse_targets(await connection.fetchval('SELECT targets FROM online_selection'))
        if scope.restricted and chains:
            rows = await connection.fetch('''
                SELECT DISTINCT w.id, w.title, p.chain, p.category
                FROM watch_products wp JOIN products p USING (product_key) JOIN watches w ON w.id = wp.watch_id
                WHERE wp.role <> 'excluded' AND NOT w.dismissed AND p.chain = ANY($1::text[])
                  AND EXISTS (SELECT FROM watch_sources ws WHERE ws.watch_id = w.id)
            ''', list(chains))
            for row in rows:
                if scope.decide((scope.provider_category(row['chain'], row['category']),)) != 'accepted':
                    affected.add((row['title'], row['id']))
    return {
        'classification_version': CLASSIFICATION_VERSION,
        'categories': [{'key': node.key, 'parent': node.parent, 'title': node.title,
                        'outcome': scope.decide((node.key,))} for node in tree],
        'chains': _chain_impact(discovery, chains, view, scope, tree),
        'online': {'enabled': view['global']['catalog_enabled']['value'], 'sources': selection_impact(online, scope)},
        'watches': [title for title, _ in sorted(affected)],
        'empty': scope.empty,
        'restricted': scope.restricted,
    }
