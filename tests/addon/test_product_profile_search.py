from price_radar.app.http import HttpResponse, ReplayTransport

from test_catalog_access import ADMIN, MEMBER, ROLE, _panel
from test_catalog_worker import choose, enable, page, product, route, setup, until
from test_product_panel import PREFIX
from test_product_priorities import PATH
from test_silpo import LOCAL, search_route
from test_store_discovery import drive


async def test_legacy_search_applies_current_owner_exclusions_without_changing_shared_state(
    open_client, postgres_dsn, clock, tmp_path,
):
    cheese = 'vytrymani-parmezan-gauda-chedder-inshi-5011'
    unknown = 'Сир без підтвердженої категорії'
    catalog = page(product(601, cheese, title='Сир Альфа', stock=5),
                   product(603, 'maslo-4980', title='Масло Гамма', stock=5))
    search = search_route(LOCAL, 'сир', 20)
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): catalog, search: page(product(601, None, title='Сир Альфа', stock=5),
                                      product(604, None, title=unknown, stock=5)),
        search_route(LOCAL, 'альфа', 20): page(product(601, cheese, title='Сир Альфа', stock=5)),
    })
    await choose(api, clock, tmp_path, ['dairy'])
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    async with api.post('/api/watchlist', json={'product_key': 'silpo:601'}) as response:
        assert response.status in (200, 201), await response.text()
        watch = await response.json()
    roles = {ROLE: HttpResponse(204, b'', {})}
    search_path = '/products/search'
    refresh_path = f'{search_path}/refresh'
    all_positions = {'silpo:601', 'silpo:604'}

    async with _panel(api, clock, tmp_path, ReplayTransport(roles)) as panel:
        async def post(path, payload, *, headers=MEMBER, status=200):
            async with panel.post(path, json=payload, headers=headers) as response:
                assert response.status == status, await response.text()
                assert response.headers['Cache-Control'] == 'no-store'
                if status == 200:
                    return await response.json()

        async with panel.get(PATH, headers=MEMBER) as response:
            assert response.status == 200, await response.text()
            scope = (await response.json())['scope']

        async def hide(hidden):
            await post(PATH, {'scope': scope, 'category': 'cheese', 'hidden': hidden}, status=204)

        await hide(True)
        await post(search_path, {'query': 'сир'}, headers={**PREFIX, 'X-Price-Radar-Personal': '1'}, status=403)
        await post(search_path, {'query': 'сир', 'owner': ADMIN['X-Remote-User-Id']}, status=400)
        await post(search_path, {'query': 'сир', 'show_hidden': 'true'}, status=400)
        assert search not in transport.requests
        result = await drive(clock, post(search_path, {'query': 'сир'}))
        assert [offer['product_key'] for offer in result['offers']] == ['silpo:604']
        assert result['stores'][0]['status'] == 'results'
        empty = await drive(clock, post(search_path, {'query': 'альфа'}))
        assert empty['offers'] == empty['categories'] == []
        assert empty['stores'][0]['status'] == 'empty'
        refresh = {'token': result['refresh_token']}
        search_attempts = transport.requests.count(search)
        for headers, override in ((ADMIN, False), (PREFIX, False), (MEMBER, True), (MEMBER, False)):
            response = await post(refresh_path, {**refresh, 'show_hidden': override}, headers=headers)
            expected = {'silpo:604'} if headers == MEMBER and not override else all_positions
            assert {offer['product_key'] for offer in response['offers']} == expected
        await hide(False)
        assert {offer['product_key'] for offer in (await post(refresh_path, refresh))['offers']} == all_positions
        await hide(True)
        roles[ROLE] = HttpResponse(403, b'', {})
        await post(refresh_path, refresh, status=403)
        assert transport.requests.count(search) == search_attempts > 0

    async with api.get('/api/watchlist') as response:
        assert response.status == 200
        watched, = await response.json()
        assert (watched['id'], watched['product_key']) == (watch['id'], 'silpo:601')
    async with api.get(PATH, headers=MEMBER) as response:
        assert response.status == 404
