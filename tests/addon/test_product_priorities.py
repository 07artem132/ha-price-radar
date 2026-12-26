from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport

from test_product_panel import PREFIX, ingress, ready

PATH = '/products/priorities'
KEY = 'gtin:' + '1' * 64
PROFILE = {'order': 'priorities', 'weights': {'price': 0, 'composition': 20, 'public': 0, 'experience': 100}}
ENTRY = {'experience': 5, 'ingredients': 'молоко', 'composition': 4}


async def test_personal_profiles(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    alice = {**PREFIX, 'X-Remote-User-Id': 'a' * 32}
    bob = {**PREFIX, 'X-Remote-User-Id': 'b' * 32}
    roles = ReplayTransport({("POST", "http://supervisor/core/api/price_radar/catalog/access"): HttpResponse(204, b"", {})})
    catalog_access = CatalogAccess(roles, "test-supervisor-token")
    async with ingress(api, clock, tmp_path, catalog_access=catalog_access) as panel:
        async def read(headers=alice, status=200):
            async with panel.get(PATH, headers=headers) as response:
                assert response.status == status
                assert response.headers['Cache-Control'] == 'no-store'
                if status == 200:
                    return await response.json()

        await read(PREFIX, 403)
        await read([*alice.items(), ('X-Remote-User-Id', 'b' * 32)], 403)
        initial = await read()
        scope = initial['scope']

        async def save(body, status=204, headers=alice):
            async with panel.post(PATH, headers=headers, json={'scope': scope, **body}) as response:
                assert response.status == status, await response.text()
                assert response.headers['Cache-Control'] == 'no-store'

        await save({'profile': PROFILE}, 403, PREFIX)
        await save({'profile': PROFILE}, 403, bob)
        await save({'profile': PROFILE, 'user_id': 'b' * 32}, 400)
        await save({'profile': {**PROFILE, 'weights': {**PROFILE['weights'], 'price': True}}}, 400)
        await save({'key': KEY, 'entry': {**ENTRY, 'ingredients': ' '}}, 400)
        await save({'key': KEY, 'entry': {**ENTRY, 'experience': 6}}, 400)
        await save({'key': 'family:' + '2' * 64, 'entry': ENTRY}, 400)
        await save({'import': {'profile': PROFILE, 'entries': {KEY: ENTRY, 'bad': ENTRY}}}, 400)
        assert await read() == initial
        await save({'profile': PROFILE})
        await save({'key': KEY, 'entry': ENTRY})
        other = 'sku:' + '2' * 64
        legacy = {'profile': {**PROFILE, 'order': 'default'},
                  'entries': {KEY: {**ENTRY, 'experience': 1}, other: ENTRY}}
        await save({'import': legacy})
        await save({'import': legacy})
        assert await read() == {'scope': scope, 'profile': PROFILE, 'entries': {KEY: ENTRY, other: ENTRY}}
        separate = await read(bob)
        assert separate['profile'] is None and separate['entries'] == {}
        await save({'key': KEY, 'entry': None})
    async with ingress(api, clock, tmp_path, catalog_access=catalog_access) as restarted:
        async with restarted.get(PATH, headers=alice) as response:
            assert await response.json() == {'scope': scope, 'profile': PROFILE, 'entries': {other: ENTRY}}
