import json
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

from price_radar.app.history.contract import DailyFacts, DailyPoint
from price_radar.app.history.storage import write_page
from price_radar.app.server import DATABASE
from test_catalog_worker import enable, page, product, route, settings, setup, until
from test_price_collection import scan
from test_providers import replay_json
from test_silpo import LOCAL, detail_route
from test_store_discovery import body, drive, health

DEALS = '/api/deals'
EXAMPLE = Path(__file__).resolve().parents[1] / 'fixtures/api/catalog-fakes.json'


async def test_catalog_deals_public_summary_watch_and_visibility(open_client, postgres_dsn, clock, tmp_path):
    skus = range(501, 505)
    regular = page(*(product(sku, price=120, oldPrice=None, stock=10) for sku in skus))
    api, _, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): regular})
    assert await body(api, 'GET', DEALS) == {'deals': [], 'fakes': []}
    assert (await body(api, 'GET', DEALS, params={'limit': '1'}))['catalog_fakes']['total'] is None
    assert await body(api, 'GET', DEALS, status=400, params={'cursor': '!not-a-cursor'}) == {'error': 'invalid_cursor'}
    assert await body(api, 'GET', DEALS, status=400, params={'limit': '0'}) == {'error': 'invalid_limit'}
    assert await body(api, 'GET', DEALS, status=400, params={'limit': '101'}) == {'error': 'invalid_limit'}

    await enable(api, catalog_analysis_enabled=True, catalog_sensor_limit=1, catalog_publication_hours=2)
    await until(api, clock, lambda entry: entry['state'] == 'complete')
    regular_result = (await body(api, 'GET', DEALS))['catalog_fakes']
    assert regular_result['total'] == 0 and regular_result['valid_until']
    seen_at = clock.now()
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await write_page(conn, [
            DailyPoint(f'silpo:{sku}', LOCAL, DailyFacts(price=Decimal(120), old_price=None,
                       seen_at=seen_at - timedelta(days=i), from_mcp=False, winner_source='catalog'),
                       watch_seen=False, catalog_seen=True)
            for sku in skus for i in range(1, 14)
        ], retention_day=clock.today())

    replies[route()] = page(*(product(sku, title='Тестовий соус 250 г', displayRatio='250г', price=109,
                                      oldPrice=199 if sku <= 502 else 189, stock=10) for sku in skus))
    clock.advance(timedelta(days=1))
    day = clock.today().isoformat()
    await until(api, clock, lambda entry: entry['state'] == 'complete' and entry['last_complete'] == day)
    # Сільпо віддає дату акції без точної години; незалежну коротку
    # межу для позиції за першою сторінкою задаємо в публічному знімку.
    promo_expiry = clock.now() + timedelta(hours=1)
    async with api.app[DATABASE].acquire() as conn:
        published_at = await conn.fetchval("""
            UPDATE catalog_snapshot s SET promotion_ends_at = $1
            FROM catalog_publications p JOIN catalog_runs r ON r.id = p.run_id
            WHERE s.run_id = p.run_id AND p.chain = 'silpo' AND p.store_id = $2 AND s.product_key = 'silpo:502'
            RETURNING r.finished_at
            """, promo_expiry, LOCAL)
    publication_expiry = published_at + timedelta(hours=2)
    scan_stamp = (await health(api))['last_scan']
    before = (await body(api, 'GET', DEALS))['catalog_fakes']
    assert before['total'] == len(skus) and before['truncated'] and before['next_cursor']

    # Обидві позиції до скану існують лише в каталозі. Публічний 404 для
    # другої не повинен лишити в сенсорі стару ціну або створити offers-рядок.
    replies[detail_route(LOCAL, 503)] = replay_json(200, product(503, price=110, oldPrice=189, stock=10))
    replies[detail_route(LOCAL, 504)] = replay_json(404, {'code': 404, 'message': 'entity.not_found'})
    for sku in (503, 504):
        await body(api, 'POST', '/api/watchlist', json={'kind': 'product', 'product_key': f'silpo:{sku}'})
    await drive(clock, scan(api, clock, scan_stamp))
    assert await body(api, 'GET', DEALS, status=409, params={'cursor': before['next_cursor']}) == {
        'error': 'selection_changed',
    }

    payload = await body(api, 'GET', DEALS)
    assert payload['deals'] == []
    watched, = payload['fakes']
    assert (watched['offer']['product_key'], watched['offer']['price']) == ('silpo:503', 110)
    assert 'source' not in watched
    result = payload['catalog_fakes']
    example = json.loads(EXAMPLE.read_text(encoding='utf-8'))['catalog_fakes']
    assert result.keys() == example.keys()
    assert (result['total'], result['truncated']) == (example['total'], example['truncated'])
    item, = result['items']
    expected, = example['items']
    assert item.keys() == expected.keys()
    assert (item['id'], item['source']) == (expected['id'], expected['source'])
    for field in ('offer', 'evaluation'):
        assert {key: item[field][key] for key in expected[field]} == expected[field]
    assert {'personal', 'card_price', 'account_id'}.isdisjoint(item['offer'])
    assert datetime.fromisoformat(result['observed_at']) == clock.now()
    expiry = datetime.fromisoformat(result['valid_until'])
    assert expiry == datetime.fromisoformat(before['valid_until'])
    assert expiry == promo_expiry < publication_expiry

    second = (await body(api, 'GET', DEALS, params={'cursor': result['next_cursor']}))['catalog_fakes']
    assert second['revision'] == result['revision'] and second['total'] == 2
    assert not second['truncated'] and second['next_cursor'] is None
    assert [row['offer']['product_key'] for row in second['items']] == ['silpo:502']

    await settings(api, catalog_sensor_limit=0)
    count_only = (await body(api, 'GET', DEALS))['catalog_fakes']
    assert count_only['total'] == 2 and count_only['items'] == [] and count_only['truncated']
    explicit = (await body(api, 'GET', DEALS, params={'limit': '1'}))['catalog_fakes']
    assert len(explicit['items']) == 1 and explicit['next_cursor']
    await settings(api, catalog_show_enabled=False)
    hidden = await body(api, 'GET', DEALS)
    assert hidden['fakes'] == payload['fakes']
    assert hidden['catalog_fakes']['total'] is None and hidden['catalog_fakes']['items'] == []
    await body(api, 'GET', DEALS, status=409, params={'cursor': explicit['next_cursor']})

    await settings(api, catalog_show_enabled=True, catalog_sensor_limit=1)
    restored = (await body(api, 'GET', DEALS))['catalog_fakes']
    assert restored['total'] == 2 and restored['valid_until'] == result['valid_until']
    assert (await health(api))['last_scan'] != scan_stamp  # Лише явний скан змінив last_scan.
    clock.advance(expiry - clock.now())
    await body(api, 'GET', DEALS, status=409, params={'cursor': restored['next_cursor']})
    remaining = (await body(api, 'GET', DEALS))['catalog_fakes']
    assert remaining['total'] == 1 and remaining['items'][0]['id'] == item['id']
    assert datetime.fromisoformat(remaining['valid_until']) == publication_expiry
    clock.advance(publication_expiry - clock.now())
    expired = await body(api, 'GET', DEALS)
    assert expired['fakes'] == payload['fakes']
    assert expired['catalog_fakes']['total'] is None and expired['catalog_fakes']['items'] == []

    # Показ — не політика збору: нове покоління публікується, доки показ вимкнений.
    await settings(api, catalog_show_enabled=False)
    clock.advance(timedelta(days=1))
    new_day = clock.today().isoformat()
    await until(api, clock, lambda entry: entry['state'] == 'complete' and entry['last_complete'] == new_day)
    assert (await body(api, 'GET', DEALS))['catalog_fakes']['total'] is None
    await settings(api, catalog_show_enabled=True)
    newest = (await body(api, 'GET', DEALS))['catalog_fakes']
    assert newest['total'] is not None
    assert datetime.fromisoformat(newest['valid_until']) > expiry

    # Наступне позитивне публічне стеження очищує негатив; старий 404, який
    # завершився пізніше, не повинен відновити його.
    product_key = 'silpo:504'
    db = api.app[DATABASE]
    absence_sql = 'SELECT observed_at FROM catalog_offer_absences WHERE product_key=$1 AND store_id=$2'
    async with db.acquire() as conn:
        absent_at = await conn.fetchval(absence_sql, product_key, LOCAL)
    assert absent_at is not None
    replies[detail_route(LOCAL, 504)] = replay_json(200, product(504, price=110, oldPrice=189, stock=10))
    await drive(clock, scan(api, clock, (await health(api))['last_scan']))
    tracked = (await body(api, 'GET', DEALS))['fakes']
    assert product_key in {item['offer']['product_key'] for item in tracked}
    await db.mark_not_found(product_key, LOCAL, absent_at)
    async with db.acquire() as conn:
        assert await conn.fetchval(absence_sql, product_key, LOCAL) is None

