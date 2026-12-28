import asyncio
import json
from dataclasses import asdict
from shutil import copyfile

from price_radar.app.catalog.food_store import confirm_food_feature, read_food_state
from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES, INITIAL_CATEGORIES, Category
from price_radar.app.db import MIGRATIONS
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.server import DATABASE

from test_catalog_access import ADMIN, MEMBER, PREFIX, REGISTRY, ROLE, SETTINGS, _panel
from test_catalog_food_contracts import milk
from test_product_panel import ready


AGE = {'key': 'age_days', 'category': 'cheese', 'title': 'Визрівання, дні', 'kind': 'integer',
       'unit': 'days', 'basis': 'maturation', 'minimum': 0, 'filters': ['range']}
TYPE = {'key': 'cheese_type', 'category': 'cheese', 'title': 'Вид', 'kind': 'enum', 'filters': ['equals'],
        'values': [{'key': 'hard', 'title': 'Твердий', 'labels': {'en': 'Hard'}}]}
NEW_CATEGORY = {'key': 'aged_cheese', 'title': 'Витриманий сир', 'parent': 'cheese'}
EMPTY_EXAMPLE = {'category': 'hard_cheese', 'values': {}, 'filters': [], 'matches': True}
AGE_EXAMPLE = {**EMPTY_EXAMPLE, 'values': {'age_days': 90}}


async def _get(panel, path, *, status=200, **kwargs):
    response = await panel.get(path, headers=ADMIN, **kwargs)
    assert response.status == status, await response.text()
    assert response.headers['Cache-Control'] == 'no-store'
    return await response.json()


async def _post(panel, path, data, *, status=200):
    response = await panel.post(path, headers=ADMIN, json=data)
    assert response.status == status, await response.text()
    return await response.json()


def _draft(snapshot, *, tree=None, fields=()):
    return {'revision': snapshot['revision'], 'reason': 'Підготувати опис категорії',
            'categories': snapshot['categories'] if tree is None else tree, 'fields': list(fields)}


def _publish(draft):
    return {'revision': draft['base_revision'], 'draft_revision': draft['revision'], 'reason': 'Прийняти проєкцію'}


async def test_registry_checks_examples_and_activates_at_most_one_concurrent_request(
    open_client, postgres_dsn, clock, tmp_path,
):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    async with _panel(api, clock, tmp_path, roles) as panel:
        initial = await _get(panel, REGISTRY + '/active')
        before = (await _get(panel, REGISTRY + '/history'))['events']
        assert before[0]['version'] == initial['version'] and before[-1]['action'] == 'seed'
        assert initial['categories'] == [asdict(node) for node in CATEGORIES]
        assert before[0]['action'] == 'taxonomy'
        base = await _get(panel, REGISTRY)
        assert base['categories'] == initial['categories'] and base['version'] is None
        # Другий пакет проєкції також успадковує контракт категорії «Сири».
        tree = [*base['categories'], NEW_CATEGORY, *(
            {'key': f'cheese_group_{i}', 'title': f'Сири {i}', 'parent': 'cheese'} for i in range(260)
        )]
        draft = await _post(panel, REGISTRY, _draft(base, tree=tree, fields=(*base['fields'], AGE, TYPE)))
        assert await _get(panel, REGISTRY + '/active') == initial
        assert (await _post(panel, REGISTRY + '/activate', _publish(draft), status=409))['error'] == 'unchecked_registry_draft'
        uncovered = await _post(panel, REGISTRY + '/check', {
            'revision': draft['revision'], 'examples': [EMPTY_EXAMPLE],
        }, status=422)
        assert uncovered['uncovered_fields'] == ['age_days', 'cheese_type']
        options = {'field': 'age_days', 'operator': 'range', 'value': {'min': 60}}
        example = {'category': 'aged_cheese', 'values': {'age_days': 90, 'cheese_type': 'hard'},
                   'filters': [options], 'matches': True}
        missing = {**example, 'values': {}, 'matches': False}
        zero = {**example, 'values': {'age_days': 0}, 'filters': [{**options, 'value': {'max': 0}}]}
        failed = await _post(panel, REGISTRY + '/check', {
            'revision': draft['revision'], 'examples': [{**missing, 'matches': True}, {**example, 'values': {'age_days': False}},
                                                       {**example, 'values': {'age_days': -1}}],
        }, status=422)
        assert failed['examples'] == [{'index': 0, 'matches': False, 'passed': False},
                                      {'index': 1, 'error': 'invalid_catalog_example_value'},
                                      {'index': 2, 'error': 'invalid_catalog_example_value'}]
        assert (await _post(panel, REGISTRY + '/activate', _publish(draft), status=409))['error'] == 'unchecked_registry_draft'
        checked = await _post(panel, REGISTRY + '/check', {
            'revision': draft['revision'], 'examples': [example, missing, zero],
        })
        assert checked['passed'] is True and checked['examples'][1] == {'index': 1, 'matches': False, 'passed': True}
        assert {'cheese', 'hard_cheese', 'aged_cheese', 'cheese_group_259'} <= set(checked['changed_groups'])
        assert 'milk' not in checked['changed_groups']
        assert (await _get(panel, REGISTRY))['report'] == checked
        assert await _get(panel, REGISTRY + '/active') == initial
        results = await asyncio.gather(*(panel.post(REGISTRY + '/activate', headers=ADMIN, json=_publish(draft))
                                         for _ in range(2)))
        assert sorted(result.status for result in results) == [200, 409]
        applied, conflict = sorted(results, key=lambda result: result.status)
        assert await conflict.json() == {'error': 'stale_catalog_revision'}
        active = await _get(panel, REGISTRY + '/active')
        assert await applied.json() == {'revision': initial['revision'] + 1, 'version': draft['version']}
        original = set(initial['category_fields']['cheese'])
        assert set(active['category_fields']['cheese_group_259']) == original | {'age_days', 'cheese_type'}
        assert active['category_fields']['milk'] == initial['category_fields']['milk']
        fields = {field['key']: field for field in active['fields']}
        assert fields['age_days']['minimum'] == 0 and fields['age_days']['filters'] == ['range']
        assert fields['cheese_type']['values'] == TYPE['values']
        old = await _get(panel, REGISTRY + '/version', params={'version': initial['version']})
        assert old == {key: value for key, value in initial.items() if key != 'revision'}
        history = (await _get(panel, REGISTRY + '/history'))['events']
        assert [row['action'] for row in history[:5]] == ['activate', 'check', 'check', 'check', 'draft']
        assert history[5:] == before
        assert history[0]['author'] == ADMIN['X-Remote-User-Id']
        assert history[0]['reason'] == 'Прийняти проєкцію' and history[0]['at'] == clock.now().isoformat()


async def test_registry_rejects_invalid_references_and_preserves_historical_key_meaning(
    open_client, postgres_dsn, clock, tmp_path,
):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    async with _panel(api, clock, tmp_path, roles) as panel:
        base = await _get(panel, REGISTRY)
        tree = base['categories']
        for invalid, error in [
            (_draft(base, tree=[*tree, tree[0]]), 'duplicate_catalog_category'),
            (_draft(base, tree=[*tree, {**NEW_CATEGORY, 'parent': 'unknown'}]), 'invalid_category_parent'),
            (_draft(base, tree=[*tree, {**NEW_CATEGORY, 'parent': NEW_CATEGORY['key']}]), 'invalid_category_parent'),
            (_draft(base, tree=[node for node in tree if node['key'] != 'eggs']), 'incompatible_catalog_category'),
            (_draft(base, tree=[{**node, 'parent': 'meat'} if node['key'] == 'hard_cheese' else node for node in tree]),
             'incompatible_catalog_category'),
            (_draft(base, fields=({**AGE, 'category': 'unknown'},)), 'invalid_catalog_field'),
            (_draft(base, fields=({**AGE, 'handler': 'sql'},)), 'unknown_catalog_handler'),
            (_draft(base, fields=({**AGE, 'filters': ['regexp']},)), 'invalid_catalog_filters'),
            (_draft(base, fields=(AGE, AGE)), 'duplicate_catalog_field'),
            (_draft(base, fields=({**TYPE, 'values': TYPE['values'] * 2},)), 'duplicate_catalog_value'),
        ]:
            assert (await _post(panel, REGISTRY, invalid, status=400))['error'] == error
        assert await _get(panel, REGISTRY) == base
        draft = await _post(panel, REGISTRY, _draft(base, tree=[*tree, NEW_CATEGORY], fields=(AGE, TYPE)))
        example = {**AGE_EXAMPLE, 'values': {'age_days': 90, 'cheese_type': 'hard'}}
        await _post(panel, REGISTRY + '/check', {'revision': draft['revision'], 'examples': [example]})
        published = await _post(panel, REGISTRY + '/activate', _publish(draft))
        current = await _get(panel, REGISTRY)
        for field in ({**AGE, 'unit': 'months'}, {**AGE, 'kind': 'decimal'}, {**AGE, 'basis': 'shelf_life'}):
            data = _draft(current, fields=(field, TYPE))
            assert (await _post(panel, REGISTRY, data, status=400))['error'] == 'incompatible_catalog_field'
        new_type = {**TYPE, 'values': [{'key': 'soft', 'title': 'М’який'}]}
        assert (await _post(panel, REGISTRY, _draft(current, fields=(AGE, new_type)), status=400))['error'] == 'incompatible_catalog_value'
        rolled = await _post(panel, REGISTRY + '/rollback', {'revision': published['revision'], 'reason': 'Попередній опис'})
        assert rolled == {'revision': published['revision'] + 1, 'version': base['active_version']}
        current = await _get(panel, REGISTRY)
        data = _draft(current, fields=({**AGE, 'unit': 'months'},))
        assert (await _post(panel, REGISTRY, data, status=400))['error'] == 'incompatible_catalog_field'
        data = _draft(current, tree=[*tree, {**NEW_CATEGORY, 'parent': 'dairy'}])
        assert (await _post(panel, REGISTRY, data, status=400))['error'] == 'incompatible_catalog_category'
        archived = await _get(panel, REGISTRY + '/version', params={'version': published['version']})
        assert archived['fields'][0]['unit'] == 'days' and NEW_CATEGORY in archived['categories']
        await api.close()
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    async with _panel(api, clock, tmp_path, roles) as panel:
        active = await _get(panel, REGISTRY + '/active')
        assert active['revision'] == rolled['revision'] and active['categories'] == tree
        history = (await _get(panel, REGISTRY + '/history'))['events']
        assert history[0]['action'] == 'rollback' and history[0]['version'] == rolled['version']


async def test_registry_rechecks_rights_on_every_operation_and_invalidates_old_check(
    open_client, postgres_dsn, clock, tmp_path,
):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    replies = {ROLE: HttpResponse(204, b'', {})}
    roles = ReplayTransport(replies)
    async with _panel(api, clock, tmp_path, roles) as panel:
        base = await _get(panel, REGISTRY)
        first = await _post(panel, REGISTRY, _draft(base, fields=(AGE,)))
        await _post(panel, REGISTRY + '/check', {'revision': first['revision'], 'examples': [AGE_EXAMPLE]})
        second = await _post(panel, REGISTRY, _draft(first, fields=({**AGE, 'title': 'Дні визрівання'},)))
        assert (await _post(panel, REGISTRY + '/activate', _publish(first), status=409))['error'] == 'stale_registry_draft'
        assert (await _post(panel, REGISTRY + '/activate', _publish(second), status=409))['error'] == 'unchecked_registry_draft'
        reads = ['', '/active', '/history', f'/version?version={base["active_version"]}']
        writes = {'': _draft(second), '/check': {'revision': second['revision'], 'examples': [AGE_EXAMPLE]},
                  '/activate': _publish(second), '/rollback': {'revision': base['base_revision'], 'reason': 'Відкат'}}
        for headers in (PREFIX, MEMBER, ADMIN):
            replies[ROLE] = HttpResponse(403, b'', {})
            for suffix in reads:
                assert (await panel.get(REGISTRY + suffix, headers=headers)).status == 403
            for suffix, data in writes.items():
                assert (await panel.post(REGISTRY + suffix, headers=headers, json=data)).status == 403
        for suffix in reads:
            assert (await api.get(REGISTRY + suffix, headers=ADMIN)).status == 404
        for suffix, data in writes.items():
            assert (await api.post(REGISTRY + suffix, headers=ADMIN, json=data)).status == 404
        replies[ROLE] = HttpResponse(204, b'', {})
        assert await _get(panel, REGISTRY) == second


async def test_registry_checks_exact_decimal_boolean_and_enum_set_values(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    fraction = '0.123456789123456789123456789'
    descriptors = [
        {'key': 'milk_fraction', 'kind': 'decimal', 'maximum': fraction, 'filters': ['range'],
         'unit': 'ratio', 'basis': 'product', 'title': 'Частка молока'},
        {'key': 'smoked', 'kind': 'boolean', 'filters': ['equals'], 'title': 'Копчений'},
        {'key': 'milks', 'kind': 'enum_set', 'filters': ['contains'], 'title': 'Види молока',
         'values': [{'key': 'cow', 'title': 'Коров’яче'}, {'key': 'goat', 'title': 'Козяче'}]},
    ]
    async with _panel(api, clock, tmp_path, roles) as panel:
        base = await _get(panel, REGISTRY)
        draft = await _post(panel, REGISTRY, _draft(base, fields=({**field, 'category': 'cheese'} for field in descriptors)))
        example = {**EMPTY_EXAMPLE, 'values': {'milk_fraction': 'raw_json_decimal', 'smoked': False, 'milks': ['cow']},
                   'filters': [{'field': 'milk_fraction', 'operator': 'range', 'value': {'min': fraction}},
                               {'field': 'smoked', 'operator': 'equals', 'value': False},
                               {'field': 'milks', 'operator': 'contains', 'value': 'cow'}]}
        examples = [example, {**example, 'values': {'milk_fraction': fraction, 'milks': ['cow']}, 'matches': False}]
        payload = json.dumps({'revision': draft['revision'], 'examples': examples})
        response = await panel.post(REGISTRY + '/check', data=payload.replace('"raw_json_decimal"', fraction),
                                    headers={**ADMIN, 'Content-Type': 'application/json'})
        assert response.status == 200, await response.text()
        assert [row['matches'] for row in (await response.json())['examples']] == [True, False]
        duplicates = {**example, 'values': {**example['values'], 'milk_fraction': fraction, 'milks': ['cow', 'cow']}}
        failed = await _post(panel, REGISTRY + '/check', {'revision': draft['revision'], 'examples': [duplicates]}, status=422)
        assert failed['examples'] == [{'index': 0, 'error': 'invalid_catalog_example_value'}]
        assert (await _post(panel, REGISTRY + '/activate', _publish(draft), status=409))['error'] == 'unchecked_registry_draft'


async def test_registry_rollback_never_loses_selected_or_excluded_categories(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    key = NEW_CATEGORY['key']
    async with _panel(api, clock, tmp_path, roles) as panel:
        base = await _get(panel, REGISTRY)
        assert (await _post(panel, SETTINGS, {'revision': 0, 'excluded_categories': [key]}, status=400))['error'] == 'unknown_catalog_policy_category'
        draft = await _post(panel, REGISTRY, _draft(base, tree=[*base['categories'], NEW_CATEGORY]))
        await _post(panel, REGISTRY + '/check', {'revision': draft['revision'], 'examples': [EMPTY_EXAMPLE]})
        published = await _post(panel, REGISTRY + '/activate', _publish(draft))
        rollback = {'revision': published['revision'], 'reason': 'Попереднє дерево'}
        settings = await _post(panel, SETTINGS, {'revision': 0, 'excluded_categories': [key],
                                                'collection_mode': 'selected', 'included_categories': [key]})
        assert (await _post(panel, REGISTRY + '/rollback', rollback, status=409))['error'] == 'catalog_rollback_policy_conflict'
        assert await _get(panel, SETTINGS) == settings
        settings = await _post(panel, SETTINGS, {'revision': settings['revision'], 'excluded_categories': []})
        assert settings['included_categories'] == [key]
        assert (await _post(panel, REGISTRY + '/rollback', rollback, status=409))['error'] == 'catalog_rollback_policy_conflict'
        settings = await _post(panel, SETTINGS, {'revision': settings['revision'], 'included_categories': []})
        results = await asyncio.gather(
            panel.post(REGISTRY + '/rollback', headers=ADMIN, json=rollback),
            panel.post(SETTINGS, headers=ADMIN, json={'revision': settings['revision'], 'included_categories': [key]}),
        )
        active = await _get(panel, REGISTRY + '/active')
        settings = await _get(panel, SETTINGS)
        if results[0].status == 200:
            assert results[1].status == 400 and NEW_CATEGORY not in active['categories']
            assert settings['included_categories'] == []
        else:
            assert results[0].status == 409 and results[1].status == 200 and NEW_CATEGORY in active['categories']
            assert settings['included_categories'] == [key]


async def test_fish_upgrade_preserves_selection_and_custom_key_in_draft(
    open_client, postgres_dsn, clock, tmp_path,
):
    previous = tmp_path / 'before-fish'
    previous.mkdir()
    for migration in MIGRATIONS.glob('*.sql'):
        if int(migration.name[:4]) < 56:
            copyfile(migration, previous / migration.name)
    api = await open_client(postgres_dsn, data_dir=tmp_path, migrations=previous)
    await ready(api)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    async with _panel(api, clock, tmp_path, roles) as panel:
        base = await _get(panel, REGISTRY)
        custom = {'key': 'lightly_salted_fish', 'title': 'Власні закуски', 'parent': 'pantry'}
        await _post(panel, REGISTRY, _draft(base, tree=[*base['categories'], custom], fields=base['fields']))
        configured = await _post(panel, SETTINGS, {'revision': 0, 'collection_mode': 'selected',
                                                  'included_categories': ['milk'], 'excluded_categories': ['pets']})
        before = await _get(panel, REGISTRY + '/active')
    await api.close()

    upgraded = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(upgraded)
    async with _panel(upgraded, clock, tmp_path, roles) as panel:
        active = await _get(panel, REGISTRY + '/active')
        categories = {node['key']: node for node in active['categories']}
        assert categories['canned_fish']['parent'] == 'fish' and 'lightly_salted_fish' not in categories
        draft = (await _get(panel, REGISTRY))['categories']
        assert custom in draft and categories['canned_fish'] in draft
        assert await _get(panel, SETTINGS) == configured
        previous = await _get(panel, REGISTRY + '/version', params={'version': before['version']})
        assert previous['categories'] == before['categories']
        await _post(panel, SETTINGS, {**configured, 'included_categories': ['canned_fish']})
        response = await _post(panel, REGISTRY + '/rollback', {
            'revision': active['revision'], 'reason': 'Не втрачати збережений вибір',
        }, status=409)
        assert response['error'] == 'catalog_rollback_policy_conflict'


async def test_taxonomy_upgrade_preserves_published_tree_checked_draft_policy_and_food_state(
    open_client, postgres_dsn, clock, tmp_path,
):
    previous = tmp_path / 'before-0054'
    previous.mkdir()
    for migration in MIGRATIONS.glob('*.sql'):
        if int(migration.name[:4]) < 54:
            copyfile(migration, previous / migration.name)
    api = await open_client(postgres_dsn, data_dir=tmp_path, migrations=previous)
    await ready(api)
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    custom = {'key': 'soft_cheese', 'title': 'Власна категорія', 'parent': 'meat'}
    draft_only = {'key': 'bakery', 'title': 'Власний розділ чернетки', 'parent': 'meat'}
    preview_url = '/products/catalog/scope'

    async with _panel(api, clock, tmp_path, roles) as panel:
        base = await _get(panel, REGISTRY)
        assert base['categories'] == [asdict(node) for node in INITIAL_CATEGORIES]
        draft = await _post(panel, REGISTRY, _draft(
            base, tree=[*base['categories'], NEW_CATEGORY, custom], fields=(*base['fields'], AGE),
        ))
        await _post(panel, REGISTRY + '/check', {'revision': draft['revision'], 'examples': [AGE_EXAMPLE]})
        await _post(panel, REGISTRY + '/activate', _publish(draft))
        old = await _get(panel, REGISTRY + '/active')
        settings = await _post(panel, SETTINGS, {'revision': 0, 'collection_mode': 'selected',
                                                 'included_categories': ['cheese', 'aged_cheese'],
                                                 'excluded_categories': ['soft_cheese']})
        draft = await _post(panel, REGISTRY, _draft(await _get(panel, REGISTRY),
                            tree=[*old['categories'], draft_only], fields=(*old['fields'], TYPE)))
        report = await _post(panel, REGISTRY + '/check', {
            'revision': draft['revision'], 'examples': [{**EMPTY_EXAMPLE, 'values': {'cheese_type': 'hard'}}],
        })
        assert report['passed']
        old_draft = await _get(panel, REGISTRY + '/version', params={'version': draft['version']})
        old_events = (await _get(panel, REGISTRY + '/history'))['events']

    offer = milk(clock.now())
    await api.app[DATABASE].record_observation_page((offer,), clock.now())
    async with api.app[DATABASE].acquire() as connection, connection.transaction():
        card = await connection.fetchval('SELECT card_hash FROM offers WHERE product_key = $1', offer.product_key)
        evidence = await read_food_state(connection, offer.product_key, card)
        await confirm_food_feature(connection, product_key=offer.product_key, card_hash=card,
                                   registry_version=old['version'], revision=evidence['revision'],
                                   field='milk_fat_pct', state='value', value=0, raw='0%', locator='label/front',
                                   reason='Перевірено з етикетки', owner=ADMIN['X-Remote-User-Id'], now=clock.now())
        confirmed = await read_food_state(connection, offer.product_key, card, include_evidence=True)
        fat = confirmed['fields']['milk_fat_pct']
        assert (fat['state'], fat['source'], fat['value']) == ('known', 'editor', 0)
    await api.close()

    upgraded = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(upgraded)
    async with _panel(upgraded, clock, tmp_path, roles) as panel:
        active = await _get(panel, REGISTRY + '/active')
        nodes = {node['key']: node for node in active['categories']}
        assert active['revision'] == old['revision'] + 2 and active['version'] != old['version']
        assert nodes['canned_fish']['parent'] == nodes['lightly_salted_fish']['parent'] == 'fish'
        assert nodes['soft_cheese'] == custom
        assert not {'bakery', 'bread'} & nodes.keys()
        assert 'frankfurters' in nodes and 'processed_cheese' in nodes
        assert 'age_days' in active['category_fields']['processed_cheese']
        assert active['fields'] == old['fields']
        archived = await _get(panel, REGISTRY + '/version', params={'version': old['version']})
        assert archived == {key: value for key, value in old.items() if key != 'revision'}
        assert await _get(panel, REGISTRY + '/version', params={'version': draft['version']}) == old_draft
        rebased = await _get(panel, REGISTRY)
        assert (rebased['base_revision'], rebased['revision']) == (active['revision'], draft['revision'] + 2)
        assert rebased['version'] != draft['version'] and rebased['report'] is None
        assert draft_only in rebased['categories'] and rebased['fields'] == draft['fields']
        assert nodes['frankfurters'] in rebased['categories']
        assert (await _post(panel, REGISTRY + '/activate', _publish(rebased), status=409))['error'] == 'unchecked_registry_draft'
        assert (await _post(panel, REGISTRY + '/activate', _publish(draft), status=409))['error'] == 'stale_catalog_revision'
        events = (await _get(panel, REGISTRY + '/history'))['events']
        assert [(row['action'], row['version']) for row in events[:2]] == [
            ('draft', rebased['version']), ('taxonomy', active['version']),
        ]
        assert [row['action'] for row in events[2:4]] == ['draft', 'taxonomy']
        assert events[4:] == old_events
        assert await _get(panel, SETTINGS) == settings

        preview = await _post(panel, preview_url, settings)
        outcomes = {node['key']: node['outcome'] for node in preview['categories']}
        assert outcomes['aged_cheese'] == 'accepted' and outcomes['soft_cheese'] == 'excluded'
        assert outcomes['frankfurters'] == 'unselected'
        scope = CollectionScope((Category(**node) for node in active['categories']), mode='selected',
                                included=('cheese', 'meat'), excluded=())
        assert scope.provider_category('atb', "Сири м'які") is None
        assert scope.taxonomy_version.startswith(f"{preview['classification_version']}.")

        async with upgraded.app[DATABASE].acquire() as connection:
            assert await read_food_state(connection, offer.product_key, card, registry_version=old['version'],
                                         include_evidence=True) == confirmed

        first = await _post(panel, REGISTRY + '/rollback',
                            {'revision': active['revision'], 'reason': 'До додавання рибних консервів'})
        assert first == {'revision': active['revision'] + 1, 'version': events[3]['version']}
        intermediate = await _get(panel, REGISTRY + '/active')
        assert nodes['frankfurters'] in intermediate['categories'] and nodes['canned_fish'] not in intermediate['categories']
        rollback = await _post(panel, REGISTRY + '/rollback',
                               {'revision': first['revision'], 'reason': 'Повернути попередню класифікацію'})
        assert rollback == {'revision': first['revision'] + 1, 'version': old['version']}
    await upgraded.close()

    restarted = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(restarted)
    async with _panel(restarted, clock, tmp_path, roles) as panel:
        assert await _get(panel, REGISTRY + '/active') == {**old, 'revision': rollback['revision']}
        assert await _get(panel, SETTINGS) == settings
        events = (await _get(panel, REGISTRY + '/history'))['events']
        assert sum(event['action'] == 'taxonomy' for event in events) == 2
