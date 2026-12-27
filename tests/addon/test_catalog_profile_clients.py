from price_radar.app.catalog.food_panel import FOOD_PATH
from price_radar.app.catalog.query import CatalogQuery, CatalogRevisions
from price_radar.app.catalog_registry import (
    activate_registry, check_registry_draft, registry_active, registry_draft, rollback_registry, save_registry_draft,
)
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.product_priorities import read_priority_context
from price_radar.app.server import DATABASE
from test_catalog_access import ADMIN, MEMBER, ROLE, _panel
from test_catalog_query import read as query_snapshot, sku, titles
from test_catalog_worker import choose, enable, page, product, route, rows, setup, until
from test_product_panel import PREFIX
from test_silpo import LOCAL, search_route
from test_store_discovery import drive

_PANEL = '/products/catalog/query'
_ADDON = '/api/catalog/query'
_PROFILE = '/products/priorities'
_FIELD = 'ripening_days'
_CHEESE = 'vytrymani-parmezan-gauda-chedder-inshi-5011'


async def test_published_catalog_both_clients_use_the_live_registry_and_revision(
    open_client, postgres_dsn, clock, tmp_path,
):
    products = page(*(product(sku, _CHEESE, title=title, stock=5) for sku, title in (
        (501, 'Сир Альфа'), (502, 'Сир Бета'), (503, 'Сир Гамма'),
    )))
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): products})
    await choose(api, clock, tmp_path, ['cheese'])
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    database = api.app[DATABASE]
    reason = 'Ввести перевірене визрівання сиру'
    async with _panel(api, clock, tmp_path, roles) as panel:
        async def both(query, status=200):
            async with api.post(_ADDON, json=query, headers=ADMIN) as direct:
                assert direct.status == status, await direct.text()
                payload = await direct.json()
            async with panel.post(_PANEL, headers=PREFIX, json=query) as portal:
                assert portal.status == status, await portal.text()
                assert await portal.json() == payload
            return payload

        initial = {'mode': 'catalog', 'category': 'cheese', 'page_size': 1}
        criterion = {'key': _FIELD, 'op': 'gte', 'value': 15}
        filtered = {**initial, 'filters': [criterion]}
        first = await both(initial)
        assert first['total'] == 3 and first['next_cursor']
        assert (await both(filtered, 400))['error'] == 'unknown_catalog_filter'
        original = await registry_active(database)
        draft = await registry_draft(database)
        now, author = clock.now(), ADMIN['X-Remote-User-Id']
        descriptor = {'category': 'cheese', 'key': _FIELD, 'kind': 'integer', 'title': 'Визрівання, дні',
                      'unit': 'days', 'minimum': 0, 'maximum': 900, 'filters': ['range']}
        saved = await save_registry_draft(database, {
            'revision': draft['revision'], 'reason': reason, 'categories': original['categories'],
            'fields': [*original['fields'], descriptor],
        }, author, now)
        checked = await check_registry_draft(database, {'revision': saved['revision'], 'examples': [{
            'category': 'hard_cheese', 'values': {_FIELD: 32},
            'filters': [{'field': _FIELD, 'operator': 'range', 'value': {'min': 15}}], 'matches': True,
        }]}, author, now)
        assert checked['passed']
        active = await activate_registry(database, {'revision': original['revision'],
                                                   'draft_revision': saved['revision'], 'reason': reason}, author, now)
        assert (await both({**initial, 'cursor': first['next_cursor']}, 409))['error'] == 'selection_changed'
        unchanged = await both(initial)
        assert unchanged['total'] == 3 and any(field['key'] == _FIELD for field in unchanged['filter_descriptions'])

        cards = await rows(api, 'SELECT product_key, card_hash FROM catalog_snapshot ORDER BY product_key')
        assert [key for key, _ in cards] == ['silpo:501', 'silpo:502', 'silpo:503']
        for (key, card_hash), days in zip(cards, (0, 15, 60), strict=True):
            item = {'product_key': key, 'card_hash': card_hash}
            async with panel.get(FOOD_PATH, headers=PREFIX, params=item) as found:
                assert found.status == 200, await found.text()
                evidence = await found.json()
            async with panel.post(FOOD_PATH, headers=ADMIN, json={
                **item, 'registry_version': evidence['registry_version'], 'revision': evidence['revision'],
                'field': _FIELD, 'state': 'value', 'value': days, 'raw': str(days),
                'locator': 'label/front', 'reason': reason,
            }) as written:
                assert written.status == 201, await written.text()
        before_rollback = await both(filtered)
        assert before_rollback['total'] == 2 and before_rollback['next_cursor']
        descriptor = next(field for field in before_rollback['filter_descriptions'] if field['key'] == _FIELD)
        assert descriptor['title'] == 'Визрівання, дні'
        last = await both({**filtered, 'cursor': before_rollback['next_cursor']})
        keys = {offer['product_key'] for result in (before_rollback, last)
                for item in result['items'] for offer in item['offers']}
        assert keys == {'silpo:502', 'silpo:503'} and last['next_cursor'] is None

        attempts = list(transport.requests)
        await rollback_registry(database, {'revision': active['revision'], 'reason': 'Повернути попередній реєстр'},
                                author, now)
        assert (await both({**filtered, 'cursor': before_rollback['next_cursor']}, 409))['error'] == 'selection_changed'
        assert (await both(filtered, 400))['error'] == 'unknown_catalog_filter'
        assert (await both(initial))['total'] == 3
        assert transport.requests == attempts


async def test_personal_projection_uses_only_both_live_ha_owners(open_client, postgres_dsn, clock, tmp_path):
    catalog = page(product(601, _CHEESE, title='Сир Альфа', stock=5),
                   product(602, _CHEESE, title='Сир Бета', stock=5),
                   product(603, 'maslo-4980', title='Масло Гамма', stock=5))
    search_text = 'сир'
    search_batch = page(product(601, None, title='Сир Альфа', stock=5),
                        product(604, None, title='Сир без підтвердженої категорії', stock=5))
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): catalog, search_route(LOCAL, search_text, 20): search_batch,
    })
    await choose(api, clock, tmp_path, ['dairy'])
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    replies = {ROLE: HttpResponse(204, b'', {})}
    async with _panel(api, clock, tmp_path, ReplayTransport(replies)) as panel:
        async with panel.get(_PROFILE, headers=MEMBER) as response:
            assert response.status == 200, await response.text()
            scope = (await response.json())['scope']
        query = {'version': 1, 'mode': 'catalog', 'page_size': 1}

        async def post(client, path, data, *, headers, status=200):
            async with client.post(path, json=data, headers=headers) as response:
                assert response.status == status, await response.text()
                if status != 204:
                    return await response.json()

        other = await post(panel, _PANEL, query, headers=ADMIN)
        assert other['total'] == 3 and other['next_cursor']
        current = await post(panel, _PANEL, query, headers=MEMBER)
        assert current['total'] == 3 and current['next_cursor']
        all_rows = await post(panel, _PANEL, {**query, 'page_size': 10}, headers=MEMBER)
        key = all_rows['items'][0]['variant_key']
        weights = {'price': 100, 'composition': 50, 'public': 30, 'experience': 90}
        entry = {'ingredients': 'молоко', 'composition': 4, 'experience': 5}
        await post(panel, _PROFILE, {'scope': scope, 'profile': {'order': 'priorities', 'weights': weights}},
                   headers=MEMBER, status=204)
        await post(panel, _PROFILE, {'scope': scope, 'key': key, 'entry': entry}, headers=MEMBER, status=204)
        personal = await post(panel, _PANEL, {**query, 'page_size': 10}, headers=MEMBER)
        mine = next(item for item in personal['items'] if item['variant_key'] == key)
        assert mine['personal'] == entry
        assert mine['ranking']['signals']['experience']['value'] == 5
        assert all(item['personal'] is None for item in (await post(api, _ADDON, {**query, 'page_size': 10},
                                                                       headers=MEMBER))['items'])
        watch = await post(api, '/api/watchlist', {'product_key': 'silpo:601'}, headers={})
        expired = await post(panel, _PANEL, {**query, 'cursor': other['next_cursor']}, headers=ADMIN, status=409)
        assert expired['error'] == 'selection_changed'
        other = await post(panel, _PANEL, query, headers=ADMIN)
        current = await post(panel, _PANEL, query, headers=MEMBER)
        await post(panel, _PROFILE, {'scope': scope, 'category': 'cheese', 'hidden': True}, headers=MEMBER, status=204)
        changed = await post(panel, _PANEL, {**query, 'cursor': current['next_cursor']}, headers=MEMBER, status=409)
        assert changed['error'] == 'selection_changed'
        assert (await post(panel, _PANEL, {**query, 'cursor': other['next_cursor']}, headers=ADMIN))['total'] == 3
        assert (await post(panel, _PANEL, query, headers=MEMBER))['total'] == 1
        assert (await post(panel, _PANEL, {**query, 'show_hidden': True}, headers=MEMBER))['total'] == 3
        assert (await post(api, _ADDON, query, headers=MEMBER))['total'] == 3
        assert (await post(panel, _PANEL, query, headers=PREFIX))['total'] == 3
        assert (await post(panel, _PANEL, {**query, 'user_id': ADMIN['X-Remote-User-Id']}, headers=MEMBER,
                           status=400))['error'] == 'unknown_catalog_parameter'
        headers = {**PREFIX, 'X-Price-Radar-Personal': '1'}
        assert (await panel.post(_PANEL, json=query, headers=headers)).status == 403
        plain = await drive(clock, post(panel, '/products/search', {'query': search_text}, headers=MEMBER))
        assert [offer['product_key'] for offer in plain['offers']] == ['silpo:604']
        attempts = list(transport.requests)
        refresh = {'token': plain['refresh_token']}
        for headers, show in ((ADMIN, False), (MEMBER, True)):
            revealed = await post(panel, '/products/search/refresh', {**refresh, 'show_hidden': show}, headers=headers)
            assert {offer['product_key'] for offer in revealed['offers']} == {'silpo:601', 'silpo:604'}
        assert (await post(panel, '/products/search/refresh', refresh, headers=MEMBER))['offers'] == plain['offers']
        assert transport.requests == attempts
        async with api.get('/api/watchlist') as response:
            assert response.status == 200
            watched, = await response.json()
            assert (watched['id'], watched['product_key']) == (watch['id'], 'silpo:601')
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.post(_PANEL, json=query, headers=MEMBER)).status == 403
        assert (await panel.post('/products/search/refresh', json=refresh, headers=MEMBER)).status == 403


async def test_profile_drives_four_sql_projections_for_pet_categories_and_unknowns(
    open_client, postgres_dsn, clock, tmp_path,
):
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {})
    database = api.app[DATABASE]
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    pet_offers = [
        sku(clock, 'cat', category_keys=['cat_food'], search_text='корм для котів'),
        sku(clock, 'cat', source='offers', search_text='корм в акціях'),
        sku(clock, 'dog', chain='atb', category_keys=['dog_food'], search_text='корм для собак'),
        sku(clock, 'dog', chain='atb', source='offers', search_text='корм в акціях'),
        sku(clock, 'pet', category_keys=['pet_supplies'], search_text='аксесуари тварин'),
        sku(clock, 'unknown', search_text='корм невідома категорія'),
    ]
    before_attempts = list(transport.requests)
    baseline_prices = await rows(api, 'SELECT count(*) FROM prices')
    baseline_watches = await rows(api, 'SELECT count(*) FROM watches')

    async def result(query, headers, candidates=pet_offers):
        owner = headers.get('X-Remote-User-Id')
        if owner is None:
            return await query_snapshot(database, clock, candidates, query)
        async with database.acquire() as conn:
            context = await read_priority_context(conn, owner)
        return await query_snapshot(
            database, clock, candidates, query, owner=owner, hidden=tuple(context.hidden),
            weights=context.weights, order=context.order,
            revisions=CatalogRevisions(1, 1, 1, 1, 1, 1, 1, 1, personal=context.revision),
        )

    async with _panel(api, clock, tmp_path, roles) as panel:
        async with panel.get(_PROFILE, headers=MEMBER) as response:
            assert response.status == 200, await response.text()
            scope = (await response.json())['scope']

        async def hide(category, hidden, status=204):
            async with panel.post(_PROFILE, headers=MEMBER,
                                  json={'scope': scope, 'category': category, 'hidden': hidden}) as response:
                assert response.status == status, await response.text()

        await hide('unknown_category', True, 400)
        await hide('pet_food', True)
        await hide('cat_food', True)
        for mode in ('catalog', 'search', 'deals', 'recommendations'):
            first = await result(CatalogQuery(mode=mode, page_size=1), MEMBER)
            assert first['total'] == first['offer_total'] == 2 and first['next_cursor']
            last = await result(CatalogQuery(mode=mode, page_size=1, cursor=first['next_cursor']), MEMBER)
            assert sorted(titles(first) + titles(last)) == ['pet', 'unknown'] and last['next_cursor'] is None
            for principal, show in ((MEMBER, True), (ADMIN, False), (PREFIX, False)):
                visible = await result(CatalogQuery(mode=mode, show_hidden=show), principal)
                assert visible['total'] == visible['offer_total'] == 4
                assert sorted(titles(visible)) == ['cat', 'dog', 'pet', 'unknown']
        await hide('pet_food', False)
        # Два варіанти в одній родині: вага ціни пересуває дешевший,
        # вага підтвердженого публічного рейтингу та власних оцінок — дорожчий.
        cheaper = sku(clock, 'cheap', family_key='milk', price=30)
        expensive = sku(clock, 'expensive', ago=1, family_key='milk', price=60)
        for candidate, rating in ((cheaper, 1), (expensive, 5)):
            candidate['review'] = {'source': 'metro', 'mean': rating, 'count': 300,
                                   'observed_at': candidate['observed_at']}
            async with panel.post(_PROFILE, headers=MEMBER, json={
                'scope': scope, 'key': candidate['variant_key'],
                'entry': {'ingredients': 'молоко', 'composition': rating, 'experience': rating},
            }) as response:
                assert response.status == 204, await response.text()
        comparison = [cheaper, expensive]
        for weight, expected in (('price', 'cheap'), ('composition', 'expensive'),
                                 ('public', 'expensive'), ('experience', 'expensive')):
            profile = {'order': 'priorities', 'weights': dict.fromkeys(('price', 'composition', 'public', 'experience'), 0)}
            profile['weights'][weight] = 100
            async with panel.post(_PROFILE, headers=MEMBER, json={'scope': scope, 'profile': profile}) as response:
                assert response.status == 204, await response.text()
            mine = await result(CatalogQuery(page_size=1), MEMBER, comparison)
            assert titles(mine) == [expected] and mine['items'][0]['ranking']['shared_weights'][weight] == 100
            assert titles(await result(CatalogQuery(page_size=1), ADMIN, comparison)) == ['cheap']
    async with _panel(api, clock, tmp_path, roles) as restarted:
        async with restarted.get(_PROFILE, headers=MEMBER) as response:
            assert (await response.json())['hidden_categories'] == ['cat_food']
    assert sorted(titles(await result(CatalogQuery(mode='deals'), MEMBER))) == ['dog', 'pet', 'unknown']
    assert await rows(api, 'SELECT count(*) FROM prices') == baseline_prices
    assert await rows(api, 'SELECT count(*) FROM watches') == baseline_watches
    assert transport.requests == before_attempts
