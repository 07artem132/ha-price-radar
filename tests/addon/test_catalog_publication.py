from datetime import timedelta
from decimal import Decimal

import pytest

from price_radar.app.catalog.publication import (
    accept_quarantined,
    prune_snapshots,
    publication_rows_sql,
    publish,
    quarantine_reason,
    read_publication,
)
from price_radar.app.history.contract import DailyFacts, DailyPoint
from price_radar.app.history.storage import write_page
from price_radar.app.server import DATABASE
from test_catalog_worker import choose, enable, page, product, route, rows, settings, setup, until
from test_silpo import LOCAL, OTHER
from test_store_discovery import body


async def current(api):
    async with api.app[DATABASE].acquire() as conn:
        return await read_publication(conn, 'silpo', LOCAL)


def target(publication, **changes):
    keys = ('chain', 'store_id', 'selection_revision', 'registry_revision', 'scope_hash', 'format_version')
    return {**{key: publication[key] for key in keys}, 'analysis_enabled': True, **changes}


async def visible(api, now, *targets):
    async with api.app[DATABASE].acquire() as conn:
        return {r['product_key']: r for r in await conn.fetch(publication_rows_sql(), now, list(targets))}


async def next_night(api, clock, replies, response, state='complete'):
    replies[route()] = response
    day = clock.today() + timedelta(days=1)
    clock.advance(timedelta(days=1))
    return await until(api, clock, lambda entry: entry['state'] == state and (
        state != 'complete' or entry['last_complete'] == day.isoformat()
    ))


def point(sku, scope, seen_at, price, *, private=False):
    return DailyPoint(f'silpo:{sku}', scope, DailyFacts(
        price=Decimal(price), old_price=None, seen_at=seen_at, from_mcp=private, winner_source='catalog',
    ), watch_seen=False, catalog_seen=True)


async def test_publication_evaluates_previous_public_days_and_keeps_exact_card(
    open_client, postgres_dsn, clock, tmp_path,
):
    regular = page(product(501, price=120, stock=10), product(502, price=120, stock=5), product(503, price=None))
    api, _, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): regular})
    await enable(api, catalog_analysis_enabled=True)
    await until(api, clock, lambda entry: entry['state'] == 'complete')
    first = await current(api)
    first_rows = await visible(api, clock.now(), target(first))
    assert set(first_rows) == {'silpo:501', 'silpo:502'}
    assert first_rows['silpo:501']['card']['size_value'] == 300

    # Справжній порт історії: до першого публічного дня ще 13 днів саме цієї
    # області, окремо пізніші MCP/публічні ціни в чужій області.
    now = clock.now()
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await write_page(conn, [
            *(point(501, LOCAL, now - timedelta(days=i), 120) for i in range(1, 14)),
            point(501, LOCAL, now - timedelta(days=14), 999, private=True),
            *(point(502, OTHER, now - timedelta(days=i), 120) for i in range(1, 15)),
        ], retention_day=clock.today())

    sale = page(product(501, title='Тестовий соус 250 г', displayRatio='250г', price=109, oldPrice=199, stock=10),
                product(502, price=109, oldPrice=199, stock=5), product(503, price=None, oldPrice=199))
    # Переведення годинника через північ також пробуджує фонове очищення.
    # Утримуємо обидва покоління до перевірки розміру пакетів: інший збирач
    # мусить пропустити їх через SKIP LOCKED, а поточний бачить власні блокування.
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await conn.execute('SELECT id FROM catalog_runs WHERE id = $1 FOR NO KEY UPDATE', first['run_id'])
        await next_night(api, clock, replies, sale)
        second = await current(api)
        candidates = await visible(api, clock.now(), target(second))
        fake = candidates['silpo:501']
        assert fake['verdict'] == 'fake'
        assert fake['evaluation']['history_days'] == 14
        assert fake['evaluation']['ref_price'] == 120
        assert {'inflated_old_price', 'overstated_discount'} <= set(fake['evaluation']['flags'])
        assert fake['card']['size_value'] == 250
        assert candidates['silpo:502']['evaluation']['history_days'] == 1
        assert candidates['silpo:502']['verdict'] == 'normal'
        assert 'silpo:503' not in candidates
        assert await body(api, 'GET', '/api/watchlist') == []

        # Новий вибір, новий D13-обсяг і вимкнена мережа не підкладають старе покоління.
        assert not await visible(api, clock.now(), target(second, selection_revision=second['selection_revision'] + 1))
        assert not await visible(api, clock.now(), target(second, scope_hash='changed'))
        assert not await visible(api, clock.now())
        assert (await visible(api, clock.now(), target(second, analysis_enabled=False)))['silpo:501']['verdict'] is None
        ttl = second['published_at'] + timedelta(hours=2)
        assert await visible(api, ttl - timedelta(microseconds=1), target(second, publication_hours=2))
        assert not await visible(api, ttl, target(second, publication_hours=2))
        assert (await current(api))['last_complete'] == second['last_complete']

        # Повторна публікація бере FOR UPDATE для другого покоління в цій самій транзакції.
        assert await publish(conn, second['run_id'], now=clock.now() + timedelta(minutes=1)) == 'complete'
        assert (await current(api))['published_at'] == second['published_at']

        await settings(api, catalog_analysis_enabled=False)
        assert (await current(api))['run_id'] == second['run_id']
        await next_night(api, clock, replies, sale)
        third = await current(api)
        assert not third['analyzed']
        assert (await visible(api, clock.now(), target(third)))['silpo:501']['evaluation'] is None
        async with api.app[DATABASE].acquire() as concurrent:
            assert await prune_snapshots(concurrent) == 0
        assert await prune_snapshots(conn, limit=1) == 1
        reclaimed = [await prune_snapshots(conn, limit=2) for _ in range(6)]
        assert reclaimed == [2, 2, 2, 2, 1, 0]
    assert await rows(api, 'SELECT state FROM catalog_runs ORDER BY id') == [('complete',)] * 3
    assert await rows(api, 'SELECT size_value FROM catalog_cards WHERE product_key = \'silpo:501\' ORDER BY size_value') == [
        (250,), (300,),
    ]
    assert set(await visible(api, clock.now(), target(third))) == {'silpo:501', 'silpo:502'}


@pytest.mark.parametrize('metric', ['sku_drop', 'valid_price_share_drop'])
async def test_quarantine_requires_another_complete_window(
    open_client, postgres_dsn, clock, tmp_path, metric,
):
    full = page(*(product(sku) for sku in range(601, 611)))
    api, transport, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): full})
    await enable(api)
    await until(api, clock, lambda entry: entry['state'] == 'complete')

    def result(valid):
        return page(*(product(601 + i, price=199 if i < valid else None)
                      for i in range(valid if metric == 'sku_drop' else 10)))

    await next_night(api, clock, replies, result(7))  # Рівно 30% — не карантин.
    previous = await current(api)
    status = await next_night(api, clock, replies, result(4), state='incomplete')
    assert status['reason'] == f'quarantine_{metric}'
    assert status['last_complete'] == previous['last_complete'].isoformat()
    assert len(await visible(api, clock.now(), target(previous))) == 7
    (suspect_id,), = await rows(api, "SELECT id FROM catalog_runs WHERE reason LIKE 'quarantine_%'")

    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        assert await publish(conn, suspect_id, now=clock.now()) == 'incomplete'
    assert (await current(api))['run_id'] == previous['run_id']
    assert transport.requests.count(route()) == 3

    # Підтверджений людиною результат теж атомарний: відкіт не робить його видимим.
    async with api.app[DATABASE].acquire() as conn:
        tx = conn.transaction()
        await tx.start()
        try:
            assert await accept_quarantined(conn, suspect_id, now=clock.now()) == 'complete'
            assert (await read_publication(conn, 'silpo', LOCAL))['run_id'] == suspect_id
        finally:
            await tx.rollback()
    assert (await current(api))['run_id'] == previous['run_id']

    await next_night(api, clock, replies, result(4))
    accepted = await current(api)
    assert accepted['run_id'] not in (suspect_id, previous['run_id'])
    assert accepted['publication_valid_prices'] == 4
    assert transport.requests.count(route()) == 4
    assert len(await visible(api, clock.now(), target(accepted))) == 4


async def test_changed_collection_scope_is_not_a_loss(open_client, postgres_dsn, clock, tmp_path):
    response = page(product(701), *(product(sku, 'grechka-4872') for sku in range(702, 706)))
    api, _, replies = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): response})
    await choose(api, clock, tmp_path, ['pantry'])
    await enable(api)
    await until(api, clock, lambda entry: entry['state'] == 'complete')
    before = await current(api)
    assert before['publication_skus'] == 5
    await choose(api, clock, tmp_path, ['pantry'], ['buckwheat'])
    await next_night(api, clock, replies, response)
    after = await current(api)
    assert before['scope_hash'] != after['scope_hash']
    assert set(await visible(api, clock.now(), target(after))) == {'silpo:701'}


@pytest.mark.parametrize(('skus', 'valid', 'previous_skus', 'previous_valid', 'reason'), [
    (700, 630, 1000, 900, None),
    (699, 630, 1000, 900, 'sku_drop'),
    (1000, 630, 1000, 900, None),
    (1000, 629, 1000, 900, 'valid_price_share_drop'),
    (750, 500, 1000, 800, None),  # Сирих цін менше >30%, але істотна саме частка.
    (0, 0, 0, 0, None),
])
def test_quarantine_relative_drop(skus, valid, previous_skus, previous_valid, reason):
    assert quarantine_reason(skus, valid, previous_skus, previous_valid) == reason
