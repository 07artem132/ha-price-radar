"""Типізовані докази й незмінні знімки D8. Власник транзакції — викликач."""

import json
from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from itertools import batched
from typing import TYPE_CHECKING

from ..catalog_contracts import label, typed_value
from .food_contracts import PARSER_VERSION, offer_evidence
from .food_matching import identity, individual_gtin
from .taxonomy import category_for, provider_category_keys

if TYPE_CHECKING:
    from asyncpg import Connection

    from ..providers.base import Offer


@dataclass(frozen=True, slots=True)
class FoodRegistry:
    version: int
    revision: int
    fields: Mapping[str, Mapping[str, dict]]
    provider_keys: set[str]


class FoodError(ValueError):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = code
        self.status = status


async def pin_food_registry(conn: 'Connection', *, lock: bool = True) -> FoodRegistry:
    if lock and not conn.is_in_transaction():
        raise RuntimeError('Pinning the catalog registry requires an active transaction')
    sql = 'SELECT active_version, revision FROM catalog_registry_state WHERE singleton'
    version, revision = await conn.fetchrow(sql + (' FOR SHARE' if lock else ''))
    return await _registry(conn, version, revision)


async def _registry(conn: 'Connection', version: int, revision: int) -> FoodRegistry:
    fields = defaultdict(dict)
    parents = {}
    for row in await conn.fetch('''
        WITH dictionary AS (
            SELECT field, array_agg(key ORDER BY key) AS keys FROM catalog_registry_values
            WHERE version = $1 GROUP BY field
        )
        SELECT c.key AS projected_category, c.parent, f.key, f.kind, f.unit, f.basis, f.minimum, f.maximum,
               f.handler, f.matching_role, d.keys AS values
        FROM catalog_registry_categories c
        LEFT JOIN catalog_registry_projected_fields p ON (p.version, p.category) = (c.version, c.key)
        LEFT JOIN catalog_registry_fields f ON (f.version, f.key) = (p.version, p.field)
        LEFT JOIN dictionary d ON d.field = f.key
        WHERE c.version = $1
        ''', version):
        category = row['projected_category']
        parents[category] = row['parent']
        if row['key'] is None:
            continue
        info = dict(row)
        del info['projected_category'], info['parent']
        field = info.pop('key')
        info['values'] = frozenset(info['values'] or ())
        fields[category][field] = info
    return FoodRegistry(version, revision, dict(fields), provider_category_keys(parents))


def _json(value) -> str:
    # asyncpg/JSON не перетворює Decimal на binary64: фільтри працюють з точним numeric.
    if isinstance(value, Decimal):
        whole, dot, fraction = format(value, 'f').partition('.')
        fraction = fraction.rstrip('0')
        return whole + (dot + fraction if fraction else '') if value else '0'
    if isinstance(value, dict):
        return '{' + ','.join(f'{json.dumps(key)}:{_json(item)}' for key, item in value.items()) + '}'
    if isinstance(value, (list, tuple)):
        return '[' + ','.join(map(_json, value)) + ']'
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _decode(value):
    return json.loads(value, parse_float=Decimal) if isinstance(value, str) else value


def _typed(field: dict, key: str, value: object, state: str) -> dict:
    if state == 'not_applicable' and value is None:
        return {'state': state}
    if state != 'value' or field['handler'] != 'typed':
        raise FoodError('invalid_food_value')
    try:
        result = typed_value(field, value)
    except ValueError:
        raise FoodError('invalid_food_value') from None
    if key in ('milk_gtin', 'cheese_gtin', 'sausage_gtin') and individual_gtin(result) is None:
        raise FoodError('invalid_individual_gtin')
    kind = field['kind']
    if kind == 'boolean':
        slot = 'value_bool'
    elif kind in ('integer', 'decimal'):
        slot = 'value_number'
        if not result:
            result = Decimal(0)
    elif kind == 'enum_set':
        slot, result = 'value_set', sorted(result)
    else:
        slot = 'value_text'
    return {'state': state, slot: result}


def _event_value(row, field: dict):
    if row['state'] == 'not_applicable':
        return None
    if (number := row['value_number']) is not None:
        return int(number) if field['kind'] == 'integer' else number
    if (flag := row['value_bool']) is not None:
        return flag
    return row['value_text'] if row['value_set'] is None else tuple(row['value_set'])


def _resolution(rows: list, descriptor: dict) -> dict:
    revoked = {row['retracted_id'] for row in rows if row['action'] == 'revoke'}
    editorial = [row for row in rows if row['action'] == 'confirm' and row['id'] not in revoked]
    reliable = [row for row in rows if row['action'] == 'evidence' and row['source'] != 'title']
    inferred = [row for row in rows if row['action'] == 'evidence' and row['source'] == 'title']
    picked = editorial or reliable or inferred
    state: dict = {'state': 'unknown', 'unit': descriptor['unit'], 'basis': descriptor['basis']}
    if not picked:
        return state
    values = {(row['state'], _event_value(row, descriptor)) for row in picked}
    if len(values) > 1:
        return {**state, 'state': 'inferred_conflict' if picked is inferred else 'conflict'}
    (kind, value), = values
    latest = max(picked, key=lambda row: (row['observed_at'], row['id']))
    status = 'inferred' if picked is inferred else 'not_applicable' if kind == 'not_applicable' else 'known'
    state.update(state=status, source=latest['source'], observed_at=latest['observed_at'].isoformat())
    if kind == 'value':
        state['value'] = value
    return state


_EVENT_COLUMNS = '''product_key, card_hash, registry_version, revision, field, action, state,
    value_bool, value_number, value_text, value_set, raw, source, locator, observed_at,
    parser_version, editor, reason, retracted_id, evidence_key'''
_EVENT_INSERT = f'''
    INSERT INTO catalog_food_events ({_EVENT_COLUMNS})
    SELECT {_EVENT_COLUMNS} FROM jsonb_to_recordset($1::text::jsonb) AS event(
        product_key text, card_hash text, registry_version bigint, revision bigint, field text,
        action text, state text, value_bool boolean, value_number numeric, value_text text,
        value_set text[], raw text, source text, locator text, observed_at timestamptz,
        parser_version integer, editor text, reason text, retracted_id bigint, evidence_key text)
    ON CONFLICT DO NOTHING RETURNING product_key, card_hash, id
'''


def _card_params(cards: Iterable[tuple[str, str]]) -> tuple[list[str], list[str]]:
    keys, hashes = [], []
    for key, card in cards:
        keys.append(key)
        hashes.append(card)
    return keys, hashes


async def _heads(conn: 'Connection', cards: Mapping[tuple[str, str], str], registry: FoodRegistry) -> dict:
    keys, hashes = _card_params(cards)
    await conn.execute('''
        INSERT INTO catalog_food_heads (product_key, card_hash, registry_version, category)
        SELECT product_key, card_hash, $1, category FROM unnest($2::text[], $3::text[], $4::text[])
            AS input(product_key,card_hash,category) ORDER BY product_key, card_hash
        ON CONFLICT DO NOTHING
        ''', registry.version, keys, hashes, list(cards.values()))
    rows = await conn.fetch('''
        SELECT h.*, c.brand, c.ean, c.size_value, c.size_unit, c.sale_kind, c.pack_count, c.weighted,
            c.explicit_package, c.explicit_pack_count
        FROM unnest($2::text[], $3::text[]) AS input(product_key, card_hash)
        JOIN catalog_food_heads h USING (product_key, card_hash)
        JOIN catalog_cards c ON (c.product_key,c.content_hash) = (h.product_key,h.card_hash)
        WHERE h.registry_version = $1 ORDER BY h.product_key, h.card_hash FOR UPDATE OF h
        ''', registry.version, keys, hashes)
    return {(row['product_key'], row['card_hash']): row for row in rows}


def _binding(head) -> dict:
    return {key: head[key] for key in ('product_key', 'card_hash', 'registry_version')} | {'revision': head['revision'] + 1}


async def _events(conn: 'Connection', cards: Iterable[tuple[str, str]], version: int, revision: int | None = None):
    keys, hashes = _card_params(cards)
    return await conn.fetch('''
        SELECT e.* FROM unnest($2::text[], $3::text[]) AS input(product_key, card_hash)
        JOIN catalog_food_events e USING (product_key, card_hash)
        WHERE e.registry_version = $1 AND ($4::bigint IS NULL OR e.revision <= $4)
        ORDER BY e.revision, e.id
        ''', version, keys, hashes, revision)


async def _publish(conn: 'Connection', heads: Mapping, registry: FoodRegistry, now: datetime) -> None:
    if not heads:
        return
    records = defaultdict(list)
    for row in await _events(conn, heads, registry.version):
        records[row['product_key'], row['card_hash'], row['field']].append(row)
    changes = []
    for (key, card), head in heads.items():
        category = head['category']
        descriptors = registry.fields[category]
        states = {field: _resolution(records.get((key, card, field), []), descriptor)
                  for field, descriptor in descriptors.items()}
        match = identity(head, category, states, essential=[field for field, descriptor in descriptors.items()
                                                          if descriptor['matching_role'] == 'essential'])
        changes.append({**_binding(head), 'published_at': now.isoformat(), 'variant_key': match.variant_key,
                        'family_key': match.family_key, 'field_states': states,
                        'resolved_attributes': {field: item['value'] for field, item in states.items()
                                                if item['state'] == 'known'}})
    await conn.execute('''
        WITH changed AS (
            INSERT INTO catalog_food_revisions (product_key, card_hash, registry_version, revision, published_at,
                                              variant_key, family_key, resolved_attributes, field_states)
            SELECT product_key, card_hash, registry_version, revision, published_at,
                   variant_key, family_key, resolved_attributes, field_states
            FROM jsonb_to_recordset($1::text::jsonb) AS i(product_key text, card_hash text, registry_version bigint,
                revision bigint, published_at timestamptz, variant_key text, family_key text,
                resolved_attributes jsonb, field_states jsonb)
            RETURNING product_key, card_hash, registry_version, revision
        )
        UPDATE catalog_food_heads AS h SET revision = changed.revision FROM changed
        WHERE (h.product_key,h.card_hash,h.registry_version) = (changed.product_key,changed.card_hash,changed.registry_version)
        ''', _json(changes))


async def _advance_clock(conn: 'Connection') -> None:
    await conn.execute('UPDATE catalog_food_clock SET revision = revision + 1 WHERE singleton')


async def remember_offer_features(conn: 'Connection', rows: Iterable[tuple[str, str, 'Offer']], *,
                                  observed_at: datetime, registry: FoodRegistry) -> None:
    """Зберігає лише прийняті D13 рядки після створення базових карток; не комітить."""
    if not conn.is_in_transaction():
        raise RuntimeError('Writing catalog evidence requires an active transaction')
    changed = False
    for batch in batched(rows, 500):
        if await _remember_batch(conn, batch, observed_at, registry):
            changed = True
    if changed:
        await _advance_clock(conn)


async def _remember_batch(conn: 'Connection', rows, observed_at: datetime, registry: FoodRegistry) -> bool:
    cards, events = {}, []
    for key, card, offer in rows:
        category = category_for(offer.chain, offer.category)
        if category not in registry.provider_keys or (descriptors := registry.fields.get(category)) is None:
            continue
        cards[key, card] = category
        for item in offer_evidence(offer, category):
            descriptor = descriptors.get(item.field)
            if (descriptor is None or item.source not in ('title', 'structured', 'label')
                    or not label(item.raw, 2000) or not label(item.locator, 2000)):
                continue
            try:
                value = _typed(descriptor, item.field, item.value, 'not_applicable' if item.not_applicable else 'value')
            except FoodError:
                # Невалідна ознака не псує ціну чи базову картку.
                continue
            proof = {'field': item.field, 'source': item.source, 'locator': item.locator, 'raw': item.raw,
                     'parser_version': PARSER_VERSION, **value}
            digest = sha256(_json(proof).encode()).hexdigest()
            events.append(((key, card), {**proof, 'action': 'evidence', 'evidence_key': digest,
                                         'observed_at': observed_at.isoformat()}))
    if not cards:
        return False
    heads = await _heads(conn, cards, registry)
    dirty = {key for key, head in heads.items() if head['revision'] == 0}
    if events:
        added = await conn.fetch(_EVENT_INSERT, _json([{**_binding(heads[key]), **event} for key, event in events]))
        dirty.update((row['product_key'], row['card_hash']) for row in added)
    await _publish(conn, {key: heads[key] for key in dirty}, registry, observed_at)
    return bool(dirty)


async def read_food_state(conn: 'Connection', product_key: str, card_hash: str, *, registry_version: int | None = None,
                          revision: int | None = None, include_evidence: bool = False) -> dict:
    if registry_version is None:
        registry_version = await conn.fetchval('SELECT active_version FROM catalog_registry_state WHERE singleton')
    row = await conn.fetchrow('''
        SELECT h.category, r.revision, r.published_at, r.variant_key, r.family_key, r.field_states::text
        FROM catalog_food_heads h JOIN catalog_food_revisions r USING (product_key, card_hash, registry_version)
        WHERE h.product_key = $1 AND h.card_hash = $2 AND h.registry_version = $3
            AND r.revision = coalesce($4::bigint, h.revision)
        ''', product_key, card_hash, registry_version, revision)
    if row is None:
        if revision not in (None, 0):
            raise FoodError('food_state_not_found', 404)
        category = await _card_category(conn, product_key, card_hash)
        registry = await _registry(conn, registry_version, 0)
        if category not in registry.provider_keys or not (descriptors := registry.fields.get(category)):
            raise FoodError('food_state_not_found', 404)
        fields = {field: _resolution([], desc) for field, desc in descriptors.items()}
        result = {'category': category, 'revision': 0, 'fields': fields}
    else:
        result = dict(row)
        result['fields'] = _decode(result.pop('field_states'))
        result['published_at'] = row['published_at'].isoformat()
    result.update(product_key=product_key, card_hash=card_hash, registry_version=registry_version)
    if include_evidence:
        result['evidence'] = [dict(event, observed_at=event['observed_at'].isoformat()) for event in
                              await _events(conn, [(product_key, card_hash)], registry_version, result['revision'])]
    else:
        result['fields'] = {key: ({'state': 'unknown', 'unit': field['unit'], 'basis': field['basis']}
                                  if field['state'] in ('inferred', 'inferred_conflict') else field)
                            for key, field in result['fields'].items()}
    return result


async def _card_category(conn: 'Connection', product_key: str, card_hash: str) -> str | None:
    row = await conn.fetchrow('SELECT category FROM catalog_cards WHERE product_key = $1 AND content_hash = $2',
                              product_key, card_hash)
    if row is None:
        raise FoodError('food_state_not_found', 404)
    return category_for(product_key.partition(':')[0], row['category'])


async def _edit_head(conn: 'Connection', product_key: str, card_hash: str, registry_version: int, revision: int):
    registry = await pin_food_registry(conn)
    if registry_version != registry.version:
        raise FoodError('food_registry_changed', 409)
    category = await _card_category(conn, product_key, card_hash)
    if category not in registry.provider_keys or category not in registry.fields:
        raise FoodError('food_state_not_found', 404)
    key = product_key, card_hash
    head = (await _heads(conn, {key: category}, registry))[key]
    if head['revision'] != revision:
        raise FoodError('food_state_changed', 409)
    return key, head, registry


async def confirm_food_feature(conn: 'Connection', *, product_key: str, card_hash: str, registry_version: int,
                               revision: int, field: str, state: str, value: object, raw: str, locator: str,
                               reason: str, owner: str, now: datetime) -> int:
    key, head, registry = await _edit_head(conn, product_key, card_hash, registry_version, revision)
    descriptor = registry.fields[head['category']].get(field)
    if descriptor is None or not all(label(item, 2000) for item in (raw, locator, reason)) or not label(owner, 128):
        raise FoodError('invalid_food_clarification')
    typed = _typed(descriptor, field, value, state)
    if await conn.fetchval('''
        SELECT EXISTS (SELECT FROM catalog_food_events c WHERE (product_key, card_hash, registry_version, field) = ($1,$2,$3,$4)
            AND c.action = 'confirm' AND NOT EXISTS (SELECT FROM catalog_food_events r WHERE r.retracted_id = c.id))
        ''', *key, registry_version, field):
        raise FoodError('food_clarification_already_confirmed', 409)
    row = await conn.fetchrow(_EVENT_INSERT, _json([{**_binding(head), **typed, 'action': 'confirm', 'field': field,
                                                    'source': 'editor', 'raw': raw, 'locator': locator,
                                                    'reason': reason, 'editor': owner, 'observed_at': now.isoformat()}]))
    await _publish(conn, {key: head}, registry, now)
    await _advance_clock(conn)
    return row['id']


async def revoke_food_feature(conn: 'Connection', clarification_id: int, *, registry_version: int, revision: int,
                              reason: str, owner: str, now: datetime) -> None:
    if not label(reason, 2000) or not label(owner, 128):
        raise FoodError('invalid_food_clarification')
    clarification = await conn.fetchrow('''
        SELECT product_key, card_hash, registry_version, field FROM catalog_food_events WHERE id = $1 AND action = 'confirm'
        ''', clarification_id)
    if clarification is None:
        raise FoodError('food_clarification_not_found', 404)
    if clarification['registry_version'] != registry_version:
        raise FoodError('food_registry_changed', 409)
    key, head, registry = await _edit_head(conn, clarification['product_key'], clarification['card_hash'],
                                          registry_version, revision)
    changed = await conn.fetchrow(_EVENT_INSERT, _json([{**_binding(head), 'action': 'revoke', 'source': 'editor',
                                                        'field': clarification['field'], 'reason': reason,
                                                        'editor': owner, 'retracted_id': clarification_id,
                                                        'observed_at': now.isoformat()}]))
    if changed is None:
        raise FoodError('food_clarification_already_revoked', 409)
    await _publish(conn, {key: head}, registry, now)
    await _advance_clock(conn)
