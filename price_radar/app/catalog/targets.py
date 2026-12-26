"""Цілі, яким дозволено показ каталогу в поточному знімку налаштувань."""

from datetime import datetime

from asyncpg import Connection

from .runs import FORMAT_VERSION, Selection


async def publication_targets(conn: Connection, selection: Selection, now: datetime) -> list[dict]:
    """Передати цілі в publication_rows_sql; сам SQL перевіряє час і ревізії публікації."""
    if selection.scope.empty:
        return []
    enabled = selection.value('chains')
    known = selection.policy['chains']
    ttl = selection.value('catalog_publication_hours')
    targets = []
    for row in await conn.fetch('''
        SELECT chain, store_id, catalog_revision FROM store_selection
        JOIN stores USING (chain, store_id) WHERE gone_at IS NULL ORDER BY chain, store_id
    '''):
        chain = row['chain']
        if chain not in known or enabled and chain not in enabled:
            continue
        if not selection.value('catalog_enabled', chain) or not selection.value('catalog_show_enabled', chain):
            continue
        targets.append({
            'chain': chain, 'store_id': row['store_id'], 'selection_revision': row['catalog_revision'],
            'registry_revision': selection.registry_revision, 'scope_hash': selection.scope_hash,
            'format_version': FORMAT_VERSION, 'analysis_enabled': selection.value('catalog_analysis_enabled', chain),
            'publication_hours': ttl,
        })
    return targets
