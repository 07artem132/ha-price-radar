import json

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, MATCHING

from test_product_panel import PREFIX, products, ready
from test_product_priorities import PROFILE


ROLE = ('POST', 'http://supervisor/core/api/price_radar/catalog/access')
SETTINGS = '/products/catalog/settings'
REGISTRY = '/products/catalog/registry'
EXCLUDED = 'catalog_excluded_categories'
MODE = 'catalog_collection_mode'
INCLUDED = 'catalog_included_categories'
ADMIN = {**PREFIX, 'X-Remote-User-Id': 'a' * 32}
MEMBER = {**PREFIX, 'X-Remote-User-Id': 'b' * 32, 'X-Remote-User-Admin': 'true'}


def catalog_settings(revision, *, excluded=(), mode='all', included=()):
    return {'revision': revision, 'excluded_categories': list(excluded), 'collection_mode': mode,
            'included_categories': list(included)}


def _panel(api, clock, tmp_path, roles, peer='127.0.0.1'):
    app = api.app
    accounts = app[ACCOUNTS]
    manager = LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path)
    panel = create_panel(manager, accounts, app[DATABASE], allowed_peer=peer, discovery=app[DISCOVERY],
                         matching=app[MATCHING], clock=clock, catalog_access=CatalogAccess(roles, "test-supervisor-token"))
    return TestClient(TestServer(panel))


async def test_admin_changes_and_reset_require_live_confirmation(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    replies = {ROLE: HttpResponse(204, b'', {})}
    roles = ReplayTransport(replies)
    draft = {'revision': 0, 'reason': 'Опрацювати нову категорію', 'categories': [
        {'key': 'pets', 'title': 'Зоотовари', 'parent': None},
        {'key': 'pet_food', 'title': 'Корм для тварин', 'parent': 'pets'},
    ]}
    exclude = {'revision': 0, 'excluded_categories': ['pets']}
    async with _panel(api, clock, tmp_path, roles, peer='172.30.32.2') as direct:
        assert (await direct.post(SETTINGS, headers=ADMIN, json=exclude)).status == 403
    async with _panel(api, clock, tmp_path, roles) as panel:
        assert (await products(panel))['coverage'] == 'no_stores'
        for headers in (PREFIX, [*ADMIN.items(), ('X-Remote-User-Id', 'b' * 32)]):
            assert (await panel.post(SETTINGS, headers=headers, json=exclude)).status == 403
            assert (await panel.post(REGISTRY, headers=headers, json=draft)).status == 403
        assert not roles.requests
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.post(SETTINGS, headers=MEMBER, json=exclude)).status == 403
        assert (await panel.post(REGISTRY, headers=MEMBER, json=draft)).status == 403
        assert json.loads(roles.request_data[-1]) == {'user_id': MEMBER['X-Remote-User-Id'], 'scope': 'admin'}
        replies[ROLE] = HttpResponse(204, b'', {})
        current = await (await panel.get(REGISTRY, headers=ADMIN)).json()
        draft['revision'] = current['revision']
        draft['categories'] = [*current['categories'],
                               {'key': 'pet_accessories', 'title': 'Аксесуари', 'parent': 'pets'}]
        assert (await panel.post(REGISTRY, headers=ADMIN, json=draft)).status == 200
        assert (await panel.post(REGISTRY, headers=ADMIN, json=draft)).status == 409
        registry = await (await panel.get(REGISTRY, headers=ADMIN)).json()
        assert registry['categories'] == draft['categories'] and registry['revision'] == draft['revision'] + 1
        assert (await panel.post(SETTINGS, headers=ADMIN, json={**exclude, 'is_admin': True})).status == 400
        changed = await panel.post(SETTINGS, headers=ADMIN, json=exclude)
        assert changed.status == 200
        assert await changed.json() == catalog_settings(1, excluded=['pets'])
        assert json.loads(roles.request_data[-1]) == {'user_id': ADMIN['X-Remote-User-Id'], 'scope': 'admin'}
        reset = {'revision': 1, 'excluded_categories': None}
        for error in (HttpResponse(403, b'', {}), HttpResponse(200, b'{"is_admin":true}', {}), TimeoutError()):
            replies[ROLE] = error
            assert (await panel.post(SETTINGS, headers=ADMIN, json=reset)).status == 403
            assert (await panel.post(REGISTRY, headers=ADMIN, json={**draft, 'revision': registry['revision']})).status == 403
        replies[ROLE] = HttpResponse(204, b'', {})
        assert await (await panel.get(SETTINGS, headers=ADMIN)).json() == catalog_settings(1, excluded=['pets'])
        assert (await panel.post(SETTINGS, headers=ADMIN, json=reset)).status == 200
        assert await (await panel.get(SETTINGS, headers=ADMIN)).json() == catalog_settings(2)
        selected = {'revision': 2, 'collection_mode': 'selected', 'included_categories': []}
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.post(SETTINGS, headers=MEMBER, json=selected)).status == 403
        assert (await panel.post(SETTINGS, headers=PREFIX, json=selected)).status == 403
        replies[ROLE] = HttpResponse(204, b'', {})
        assert await (await panel.post(SETTINGS, headers=ADMIN, json=selected)).json() == catalog_settings(3, mode='selected')
        selected = {**selected, 'revision': 3, 'included_categories': ['pets', 'pet_food']}
        for patch in ({'collection_mode': 'only'}, {'included_categories': ['вільний пошук']},
                      {'included_categories': ['pets', 'pets']}):
            assert (await panel.post(SETTINGS, headers=ADMIN, json={**selected, **patch})).status == 400
        assert await (await panel.post(SETTINGS, headers=ADMIN, json=selected)).json() == catalog_settings(
            4, mode='selected', included=['pet_food', 'pets'],
        )
        assert (await panel.post(SETTINGS, headers=ADMIN, json=selected)).status == 409


async def test_internal_port_cannot_change_protected_policy(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    replies = {ROLE: HttpResponse(204, b'', {})}
    roles = ReplayTransport(replies)
    async with _panel(api, clock, tmp_path, roles) as panel:
        response = await panel.post(SETTINGS, headers=ADMIN, json={'revision': 0, 'excluded_categories': ['pets']})
        assert response.status == 200
    checks = len(roles.requests)
    headers = {**ADMIN, 'X-Remote-User-Admin': 'true'}
    public = await (await api.get('/api/catalog')).json()
    assert public['coverage'] == 'no_stores' and public['schema_version'] == 1
    spoof = await api.get('/api/catalog', headers=headers, params={'user_id': 'a' * 32, 'is_admin': 'true'},
                          json={'user_id': 'a' * 32, 'is_admin': True})
    assert await spoof.json() == public
    assert (await api.post('/api/catalog', headers=headers, json={'is_admin': True})).status == 405
    for path in ('/products/priorities', REGISTRY, SETTINGS):
        assert (await api.get(path, headers=headers)).status == 404
        assert (await api.post(path, headers=headers, json={'is_admin': True})).status == 404
    section = {'schema_version': 1, 'revision': 1, 'values': {}}
    for patch in ({'values': {EXCLUDED: None}}, {'values': {EXCLUDED: ['cheese'], 'scan_times': ['14:00']}},
                  {'values': {MODE: 'selected'}}, {'values': {INCLUDED: ['cheese']}}, {'reset': True}):
        for query in ('', '?initialize=true'):
            payload = {'policy': {**section, **patch}}
            if 'reset' not in patch:
                payload.update(user_id='a' * 32, is_admin=True)
            response = await api.post('/api/settings' + query, headers=headers, json=payload)
            assert response.status == (400 if query and 'reset' in patch else 403)
        assert (await (await api.get('/api/settings')).json())['policy']['revision'] == 1
    response = await api.post('/api/settings', json={'policy': {**section, 'values': {'scan_times': ['14:00']}}})
    assert response.status == 200
    assert len(roles.requests) == checks
    await api.close()
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    async with _panel(api, clock, tmp_path, roles) as panel:
        result = await panel.get(SETTINGS, headers=ADMIN)
        assert result.headers['Cache-Control'] == 'no-store'
        assert await result.json() == catalog_settings(2, excluded=['pets'])
        selected = {'revision': 2, 'collection_mode': 'selected', 'included_categories': ['pet_food']}
        assert (await panel.post(SETTINGS, headers=ADMIN, json=selected)).status == 200
        reset_path = '/products/catalog/reset'
        forecast = await (await panel.get(reset_path, headers=ADMIN)).json()
        assert forecast['revision'] == 3 and forecast['admin_required'] is True
        assert forecast['global'][EXCLUDED]['value'] == forecast['global'][INCLUDED]['value'] == []
        assert forecast['global'][MODE]['value'] == 'all'
        reset = {'revision': forecast['revision'], 'confirm_retention': forecast['shortenings']}
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.post(reset_path, headers=ADMIN, json=reset)).status == 403
        replies[ROLE] = HttpResponse(204, b'', {})
        assert (await panel.post(reset_path, headers=ADMIN, json=reset)).status == 200
        assert await (await panel.get(SETTINGS, headers=ADMIN)).json() == catalog_settings(4)
        policy = (await (await api.get('/api/settings')).json())['policy']
        assert 'scan_times' not in policy['values'] and 'admin_required' not in policy['reset']


async def test_ingress_profiles_are_isolated_and_fail_closed_without_live_context(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    replies = {ROLE: HttpResponse(204, b'', {})}
    roles = ReplayTransport(replies)
    path = '/products/priorities'
    async with _panel(api, clock, tmp_path, roles) as panel:
        assert (await products(panel))['coverage'] == 'no_stores'
        assert (await panel.get(path, headers=PREFIX)).status == 403
        assert not roles.requests
        alice = await (await panel.get(path, headers=ADMIN)).json()
        bob = await (await panel.get(path, headers=MEMBER)).json()
        assert alice['scope'] != bob['scope']
        assert json.loads(roles.request_data[-1]) == {'user_id': MEMBER['X-Remote-User-Id'], 'scope': 'profile'}
        data = {'scope': alice['scope'], 'profile': PROFILE}
        assert (await panel.post(path, headers=MEMBER, json=data)).status == 403
        assert (await panel.post(path, headers=ADMIN, json={**data, 'user_id': MEMBER['X-Remote-User-Id']})).status == 400
        assert (await panel.post(path, headers=ADMIN, json=data)).status == 204
        assert (await (await panel.get(path, headers=ADMIN)).json())['profile'] == PROFILE
        assert (await (await panel.get(path, headers=MEMBER)).json())['profile'] is None
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.get(path, headers=ADMIN)).status == 403
        assert (await panel.post(path, headers=ADMIN, json=data)).status == 403
        assert (await panel.get('/products/cart', headers=MEMBER)).status == 403
        assert (await products(panel, headers=ADMIN))['coverage'] == 'no_stores'
