import asyncio

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestClient, TestServer
from homeassistant.components.hassio.const import DATA_COMPONENT
from homeassistant.components.hassio.handler import HassIO

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, MATCHING

from test_price_radar import DOMAIN, addon, golden, install, installation, open_options, select_step


async def test_supervisor_confirms_live_admin_only_and_never_the_callers_claim(
    hass, addon, hass_client_no_auth, hass_access_token, hass_supervisor_access_token,
    hass_read_only_user, hass_read_only_access_token, hass_admin_user,
):
    _, watch = await install(hass)
    assert hass.states.get(watch).state not in ('unknown', 'unavailable')
    client = await hass_client_no_auth()

    async def check(user, expected, *, access=hass_supervisor_access_token, scope='admin', **claims):
        headers = {'Authorization': f'Bearer {access}'} if access else {}
        async with client.post('/api/price_radar/catalog/access', headers=headers,
                               json={'user_id': user.id, 'scope': scope, **claims}) as response:
            assert response.status == expected
            assert user.id not in await response.text()

    await check(hass_admin_user, 401, access=None)
    await check(hass_admin_user, 403, access=hass_read_only_access_token)
    await check(hass_admin_user, 403, access=hass_access_token)
    await check(hass_read_only_user, 400, is_admin=True)
    await check(hass_read_only_user, 403)
    await check(hass_read_only_user, 204, scope='profile')
    await check(hass_admin_user, 204)
    await check(hass_admin_user, 204, scope='profile')
    await hass.auth.async_update_user(hass_admin_user, group_ids=[])
    await check(hass_admin_user, 403)
    await check(hass_admin_user, 204, scope='profile')
    await hass.auth.async_deactivate_user(hass_admin_user)
    await check(hass_admin_user, 403, scope='profile')
    # Оновлення координатора не потребує інтерактивного користувача або права зміни каталогу.
    entry, = hass.config_entries.async_entries(DOMAIN)
    polls = addon.polls
    await entry.runtime_data.async_request_refresh()
    await hass.async_block_till_done()
    assert addon.polls > polls and hass.states.get(watch).state not in ('unknown', 'unavailable')
    assert not addon.catalog_filters


async def test_ha_catalog_projects_only_public_data_and_uses_native_ingress(
    hass, addon, hass_client_no_auth, hass_access_token, hass_read_only_access_token, hass_admin_user,
):
    await install(hass)
    client = await hass_client_no_auth()
    path = '/api/price_radar/catalog'
    async with client.get(path) as response:
        assert response.status == 401
    for token in (hass_read_only_access_token, hass_access_token):
        headers = {'Authorization': f'Bearer {token}', 'X-Remote-User-Id': hass_admin_user.id}
        async with client.get(path, headers=headers, params={
            'chain': 'silpo', 'user_id': hass_admin_user.id, 'is_admin': 'true',
        }) as response:
            assert response.status == 200
            assert await response.json() == {
                'panel_url': '/app/local_price_radar',
                'catalog': {'schema_version': 1, 'enabled': True, 'coverage': 'known',
                            'offers': [{'title': 'Молоко', 'chain': 'silpo'}]},
            }
        async with client.get(path, headers=headers, params={'projection': 'panel'}) as response:
            assert await response.json() == {'panel_url': '/app/local_price_radar'}
        async with client.post(path, headers=headers, json={'user_id': hass_admin_user.id}) as response:
            assert response.status == 400
    assert not addon.catalog_queries
    assert addon.catalog_filters == [{'chain': 'silpo'}, {'chain': 'silpo'}]


async def test_ha_catalog_queries_forward_registry_filters_and_conflicts(
    hass, addon, hass_client_no_auth, hass_read_only_access_token,
):
    await install(hass)
    client = await hass_client_no_auth()
    headers = {'Authorization': f'Bearer {hass_read_only_access_token}', 'X-Remote-User-Id': 'not-the-owner'}
    path = '/api/price_radar/catalog'
    query = {'version': 1, 'category': 'cheese', 'page_size': 1}
    async with client.post(path, headers=headers, json=query) as response:
        assert response.status == 200
        assert (await response.json())['catalog']['filter_descriptions'] == []
        assert response.headers['Cache-Control'] == 'no-store'
    descriptor = {'key': 'ripening_days', 'title': 'Визрівання, дні', 'type': 'integer', 'operators': ['gte', 'lte']}
    query['filters'] = [{'key': 'ripening_days', 'op': 'gte', 'value': 10}]
    addon.catalog_query_result = {**addon.catalog_query_result, 'filter_descriptions': [descriptor],
                                  'next_cursor': 'catalog_cursor', 'total': 2}
    async with client.post(path, headers=headers, json=query) as response:
        assert response.status == 200
        assert (await response.json())['catalog'] == addon.catalog_query_result
    assert addon.catalog_queries[-1] == query
    for status, reason, changes in (
        (409, 'selection_changed', {'cursor': 'catalog_cursor'}),
        (400, 'unknown_catalog_filter', {'filters': [{'key': 'retired', 'op': 'eq', 'value': 10}]}),
        (400, 'unknown_catalog_filter', {}),
    ):
        addon.catalog_query_result = addon.response_error(status, reason=reason)
        async with client.post(path, headers=headers, json={**query, **changes}) as response:
            assert response.status == status
            assert (await response.json())['error'] == reason
    public_calls = len(addon.catalog_queries)
    async with client.post(path, headers=headers, params={'projection': 'personal'}, json=query) as response:
        assert response.status == 503
        assert (await response.json())['panel_url'] == '/app/local_price_radar'
    assert len(addon.catalog_queries) == public_calls


async def test_ha_and_panel_share_only_the_authenticated_users_postgres_profile(
    hass, addon, hass_client_no_auth, hass_supervisor_access_token, hass_admin_user,
    hass_read_only_user, hass_read_only_access_token, open_client, postgres_dsn, clock, tmp_path, monkeypatch,
):
    await install(hass)
    core = await hass_client_no_auth()
    api = await open_client(postgres_dsn, transport=ReplayTransport({}), data_dir=tmp_path)
    database = api.app[DATABASE]
    async with asyncio.timeout(15):
        await database.wait_ready()
    accounts = api.app[ACCOUNTS]
    manager = LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path)
    profile_path = '/api/price_radar/catalog/profile'
    panel_path = '/products/priorities'
    base_path = '/api/hassio_ingress/panel_token'
    supervisor_auth = f'Bearer {hass_supervisor_access_token}'

    class CoreTransport:
        async def request(self, method, url, *, data, headers):
            assert url == 'http://supervisor/core/api/price_radar/catalog/access'
            assert headers['Authorization'] == supervisor_auth
            async with core.request(method, '/api/price_radar/catalog/access', data=data, headers=headers) as response:
                return HttpResponse(response.status, await response.read(), response.headers)

    panel_app = create_panel(
        manager, accounts, database, allowed_peer='127.0.0.1', discovery=api.app[DISCOVERY],
        matching=api.app[MATCHING], clock=clock, catalog_access=CatalogAccess(CoreTransport(), hass_supervisor_access_token),
    )
    sessions = {}
    ingress_enabled = True

    async def info(request):
        assert request.headers['Authorization'] == supervisor_auth
        return web.json_response({'result': 'ok', 'data': {'ingress_url': f'{base_path}/'}})

    async def session(request):
        assert request.headers['Authorization'] == supervisor_auth and not request.cookies
        data = await request.json()
        assert data.keys() == {'user_id'}
        key = f'session-{len(sessions)}'
        sessions[key] = data['user_id']
        return web.json_response({'result': 'ok', 'data': {'session': key}})

    def panel_headers(owner):
        return {'X-Ingress-Path': base_path, 'X-Remote-User-Id': owner}

    async def ingress(request):
        assert 'Authorization' not in request.headers and 'X-Remote-User-Id' not in request.headers
        assert request.headers['X-Ingress-Path'] == base_path
        assert request.headers['X-Price-Radar-Personal'] == '1'
        owner = sessions[request.cookies['ingress_session']]
        if not ingress_enabled:
            raise web.HTTPFound(location='/other')
        payload = await request.json() if request.method == 'POST' else None
        ingress_path = request.path.removeprefix('/ingress/panel_token')
        async with panel.request(request.method, ingress_path, headers=panel_headers(owner), json=payload) as response:
            return web.Response(status=response.status, body=await response.read(), content_type=response.content_type)

    supervisor = web.Application()
    supervisor.router.add_get('/addons/local_price_radar/info', info)
    supervisor.router.add_post('/ingress/session', session)
    supervisor.router.add_route('*', f'/ingress/panel_token{panel_path}', ingress)
    supervisor.router.add_post('/ingress/panel_token/products/catalog/query', ingress)

    def headers(token, forged):
        return {'Authorization': f'Bearer {token}', 'X-Remote-User-Id': forged,
                'Cookie': 'ingress_session=unauthorized'}

    async def admin_device(url):
        refresh = await hass.auth.async_create_refresh_token(hass_admin_user, url)
        return headers(hass.auth.async_create_access_token(refresh), hass_read_only_user.id)

    first = await admin_device('https://first-device.invalid')
    second = headers(hass_read_only_access_token, hass_admin_user.id)

    async def read(auth):
        async with core.get(profile_path, headers=auth) as response:
            assert response.status == 200, await response.text()
            assert response.headers['Cache-Control'] == 'no-store' and 'Set-Cookie' not in response.headers
            data = await response.json()
            assert data['panel_url'] == '/app/local_price_radar'
            return data['priorities']

    async def catalog(auth, status=200):
        async with core.post('/api/price_radar/catalog', headers=auth, params={'projection': 'personal'},
                             json={'version': 1}) as response:
            assert response.status == status, await response.text()
            assert response.headers['Cache-Control'] == 'no-store' and 'Set-Cookie' not in response.headers
            data = await response.json()
            return data['catalog'] if status == 200 else data

    async def write(auth, data, status=204):
        async with core.post(profile_path, headers=auth, json=data) as response:
            assert response.status == status, await response.text()
            assert response.headers['Cache-Control'] == 'no-store'

    async with core.get(profile_path) as response:
        assert response.status == 401
    async with core.get(profile_path, headers=first) as response:
        assert response.status == 503
        assert (await response.json())['error'] == 'personal_ingress_required'
    monkeypatch.setenv('SUPERVISOR_TOKEN', hass_supervisor_access_token)
    hass.config.top_level_components.add('hassio')
    async with TestClient(TestServer(panel_app)) as panel, TestServer(supervisor) as server, ClientSession() as client:
        hass.data[DATA_COMPONENT] = HassIO(hass.loop, client, f'{server.host}:{server.port}')
        try:
            before_profile = (await catalog(first))['filter_context']
            bob_context = (await catalog(second))['filter_context']
            assert before_profile != bob_context
            alice = await read(first)
            bob = await read(second)
            assert alice == {**bob, 'scope': alice['scope']} and alice['scope'] != bob['scope']
            scope = {'scope': alice['scope']}
            before = len(sessions)
            await write(first, {**scope, 'category': 'pet_food', 'hidden': True, 'user_id': hass_read_only_user.id}, 400)
            assert len(sessions) == before
            await write(second, {**scope, 'category': 'pet_food', 'hidden': True}, 403)

            profile = {'order': 'priorities', 'weights': {'price': 40, 'composition': 60, 'public': 10, 'experience': 80}}
            key = 'food-exact-v1:' + 'b' * 64
            mark = {'ingredients': 'риба', 'composition': 4, 'experience': 5}
            async with panel.post(panel_path, headers=panel_headers(hass_admin_user.id),
                                  json={**scope, 'profile': profile}) as response:
                assert response.status == 204, await response.text()
            await write(first, {**scope, 'key': key, 'entry': mark})
            await write(first, {**scope, 'category': 'pet_food', 'hidden': True})
            async with panel.get(panel_path, headers=panel_headers(hass_admin_user.id)) as response:
                assert response.status == 200
                current = await response.json()
            assert current == {**scope, 'profile': profile, 'entries': {key: mark}, 'hidden_categories': ['pet_food']}
            second_device = await admin_device('https://second-device.invalid')
            assert await read(second_device) == current
            context = (await catalog(first))['filter_context']
            assert context != before_profile and context == (await catalog(second_device))['filter_context']
            assert (await catalog(second))['filter_context'] == bob_context
            assert await read(second) == bob
            assert set(sessions.values()) == {hass_admin_user.id, hass_read_only_user.id}
            assert not addon.catalog_filters and not addon.catalog_queries
            ingress_enabled = False
            assert (await catalog(first, 503))['error'] == 'personal_ingress_required'
            async with core.get(profile_path, headers=first) as response:
                assert response.status == 503
                assert (await response.json())['error'] == 'personal_ingress_required'
        finally:
            hass.data.pop(DATA_COMPONENT)
            hass.config.top_level_components.remove('hassio')


async def test_ha_settings_reset_with_protected_catalog_policy_opens_ingress(hass, addon):
    addon.policy = golden("settings-policy")["policy"]
    addon.policy["reset"] = {
        "changed": True, "private": True, "admin_required": True, "global": {}, "chains": {}, "shortenings": {},
    }
    await install(hass, notify_repeat_days=20)
    entry, = hass.config_entries.async_entries(DOMAIN)
    options = dict(entry.options)
    original_policy = addon.policy
    groups = await open_options(hass, "settings")
    preview = await select_step(hass, groups, next_step_id="reset_settings")
    assert preview["errors"] == {"base": "reset_requires_ingress"}
    assert "/app/local_price_radar" in preview["description_placeholders"]["addon_state"]
    assert "confirm" not in preview["data_schema"].schema
    assert entry.options == options and addon.policy is original_policy
