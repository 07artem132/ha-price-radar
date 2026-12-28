import asyncio
from datetime import timedelta

import pytest

from price_radar.app.browser import AbHost
from price_radar.app.catalog.approval import REVIEW_PATH
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, LOGIN_MANAGER, MATCHING
from test_catalog_access import ADMIN, MEMBER, ROLE, _panel
from test_catalog_worker import choose, enable, page, product, route, rows, settings, setup, until
from test_product_panel_browser import Ingress, Page
from test_silpo import LOCAL, OTHER
from test_store_discovery import body, drive, health

_PUBLICATION = 'SELECT run_id FROM catalog_publications'
_CAPACITY = '''
    SELECT status, reason, fresh FROM catalog_capacity_targets
    WHERE target_id LIKE 'silpo:%' ORDER BY window_start DESC, schedule_revision DESC LIMIT 1
'''
_ACCEPTED = HttpResponse(204, b'', {})
_DENIED = HttpResponse(403, b'', {})


def _roles():
    replies = {ROLE: _ACCEPTED}
    return ReplayTransport(replies), replies


async def _reviews(panel):
    response = await panel.get(REVIEW_PATH, headers=ADMIN)
    assert response.status == 200
    assert response.headers['Cache-Control'] == 'no-store'
    return (await response.json())['reviews']


def _decision(review, decision='approve'):
    return {'run_id': review['candidate']['run_id'], 'review': review['review'],
            'decision': decision, 'confirm': True}


async def _quarantine(open_client, postgres_dsn, clock, directory, *, price_drop=False, three_windows=False,
                      panel_port=None):
    four = [product(i) for i in range(41, 45)]
    api, transport, replies = await setup(open_client, postgres_dsn, clock, directory, {route(): page(*four)},
                                          panel_port=panel_port)
    if three_windows:
        # 20:00 — до резерву останніх 20% вікна. О 07:00 третього дня базі ще тільки 35 годин.
        clock.advance(timedelta(hours=12))
        await settings(api, catalog_window=['07:00', '23:59'], catalog_enabled=True, catalog_analysis_enabled=False)
    else:
        await enable(api)
    baseline = await until(api, clock, lambda item: item['state'] == 'complete')
    replies[route()] = (page(*four[:2], product(43, price=None), product(44, price=None))
                        if price_drop else page(*four[:2]))
    clock.advance(timedelta(hours=11 if three_windows else 24))
    reason = 'quarantine_valid_price_share_drop' if price_drop else 'quarantine_sku_drop'
    suspect = await until(api, clock, lambda item: item.get('reason') == reason)
    assert baseline['last_complete'] == suspect['last_complete']
    return api, transport, replies


@pytest.mark.parametrize('price_drop', [False, True], ids=['sku-drop', 'valid-price-share-drop'])
async def test_confirmed_admin_publishes_exact_review_once(open_client, postgres_dsn, clock, tmp_path, price_drop):
    api, transport, _ = await _quarantine(open_client, postgres_dsn, clock, tmp_path, price_drop=price_drop)
    roles, decisions = _roles()
    baseline, = await rows(api, _PUBLICATION)
    attempts = transport.requests.count(route())
    prices = 'SELECT product_key, day, price, catalog_seen FROM prices ORDER BY product_key, day'
    history = await rows(api, prices)
    async with _panel(api, clock, tmp_path, roles, peer='172.30.32.2') as direct:
        assert (await direct.get(REVIEW_PATH, headers=ADMIN)).status == 403
        assert (await direct.post(REVIEW_PATH, headers=ADMIN, json={})).status == 403
    async with _panel(api, clock, tmp_path, roles) as panel:
        for headers in ({}, [*ADMIN.items(), ('X-Remote-User-Id', 'b' * 32)],
                        {**ADMIN, 'Sec-Fetch-Site': 'cross-site'}):
            assert (await panel.get(REVIEW_PATH, headers=headers)).status == 403
            assert (await panel.post(REVIEW_PATH, headers=headers, json={})).status == 403
        assert not roles.requests
        decisions[ROLE] = _DENIED
        assert (await panel.get(REVIEW_PATH, headers=MEMBER)).status == 403
        decisions[ROLE] = TimeoutError()
        assert (await panel.get(REVIEW_PATH, headers=ADMIN)).status == 403
        decisions[ROLE] = _ACCEPTED
        review, = await _reviews(panel)
        candidate = review['candidate']
        assert (review['chain'], review['store_id'], review['restricted']) == ('silpo', LOCAL, False)
        assert review['previous']['run_id'] == str(baseline[0])
        assert (review['previous']['skus'], review['previous']['valid_prices']) == (4, 4)
        assert (candidate['skus'], candidate['valid_prices']) == (4 if price_drop else 2, 2)
        assert review['reason'] == ('quarantine_valid_price_share_drop' if price_drop else 'quarantine_sku_drop')
        data = _decision(review)
        decisions[ROLE] = _DENIED
        for action in ('approve', 'reject'):
            assert (await panel.post(REVIEW_PATH, headers=MEMBER, json={**data, 'decision': action})).status == 403
        decisions[ROLE] = _ACCEPTED
        assert (await panel.post(REVIEW_PATH, headers=MEMBER, json=data)).status == 409
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json={**data, 'run_id': str(baseline[0])})).status == 409
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json={**data, 'confirm': False})).status == 400
        assert await rows(api, _PUBLICATION) == [baseline]
        responses = await asyncio.gather(*(panel.post(REVIEW_PATH, headers=ADMIN, json=data) for _ in range(2)))
        assert sorted(response.status for response in responses) == [200, 409]
        assert await next(response for response in responses if response.status == 200).json() == {
            'state': 'complete', 'run_id': candidate['run_id'],
        }
        assert await _reviews(panel) == []
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(review, 'reject'))).status == 409
    assert await rows(api, _PUBLICATION) == [(int(candidate['run_id']),)]
    status = (await health(api))['catalog']['chains']['silpo']
    assert (status['state'], status['last_complete']) == ('complete', candidate['window_day'])
    assert await rows(api, prices) == history
    assert transport.requests.count(route()) == attempts
    assert await rows(api, _CAPACITY) == [('complete', None, 2)]


@pytest.mark.parametrize(('changed', 'decision'), [
    ('expired', 'approve'), ('policy', 'approve'), ('scope', 'approve'), ('scope', 'reject'),
    ('store', 'reject'), ('disabled', 'reject'),
])
async def test_queued_decision_rejects_changed_context(open_client, postgres_dsn, clock, tmp_path, changed, decision):
    api, _, _ = await _quarantine(open_client, postgres_dsn, clock, tmp_path)
    roles, decisions = _roles()
    before = await rows(api, _PUBLICATION)
    async with _panel(api, clock, tmp_path, roles) as panel:
        review, = await _reviews(panel)
        approval = asyncio.get_running_loop().create_future()
        decisions[ROLE] = approval
        pending = asyncio.create_task(panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(review, decision)))
        try:
            async with asyncio.timeout(3):
                while len(roles.requests) < 2:
                    await asyncio.sleep(0)
            if changed == 'expired':
                clock.advance(timedelta(hours=13))
            elif changed == 'policy':
                await settings(api, catalog_sensor_limit=12)
            elif changed == 'scope':
                await choose(api, clock, tmp_path, ['pantry'])
            elif changed == 'store':
                result = await drive(clock, body(api, 'POST', '/api/settings', json={'store_overrides': {'silpo': OTHER}}))
                assert result['stores'][0]['store_id'] == OTHER
            else:
                await settings(api, catalog_enabled=False)
        finally:
            approval.set_result(_ACCEPTED)
            response = await pending
        assert (response.status, await response.json()) == (409, {'error': 'review_changed'})
        assert await _reviews(panel) == []
    assert await rows(api, _PUBLICATION) == before
    assert await rows(api, "SELECT reason FROM catalog_runs WHERE quarantined_at IS NOT NULL ORDER BY id LIMIT 1") == [
        ('quarantine_sku_drop',),
    ]


async def test_quota_blocks_publication_not_rejection_or_new_review(open_client, postgres_dsn, clock, tmp_path):
    api, _, _ = await _quarantine(open_client, postgres_dsn, clock, tmp_path, three_windows=True)
    roles, _ = _roles()
    before = await rows(api, _PUBLICATION)
    storage = '/products/catalog/storage'
    async with _panel(api, clock, tmp_path, roles) as panel:
        review, = await _reviews(panel)
        quota = await body(panel, 'GET', storage, headers=ADMIN)
        blocked = await body(panel, 'POST', storage, headers=ADMIN, json={
            'revision': quota['revision'], 'quota_bytes': 2 << 20, 'reserve_bytes': 1 << 20,
        })
        assert blocked['reason'] == 'storage_insufficient'
        visible = await body(panel, 'GET', REVIEW_PATH, headers=ADMIN)
        assert visible == {'reviews': [review], 'approval_blocked': 'storage_insufficient'}
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(review))).status == 503
        assert await rows(api, _PUBLICATION) == before
        rejected = await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(review, 'reject'))
        assert (rejected.status, await rejected.json()) == (200, {
            'state': 'rejected', 'run_id': review['candidate']['run_id'],
        })
        assert await _reviews(panel) == []
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(review))).status == 409
        assert await rows(api, _CAPACITY) == [('missed', 'quarantine_rejected', 0)]
        assert await rows(api, _PUBLICATION) == before
        restored = await body(panel, 'POST', storage, headers=ADMIN, json={
            'revision': blocked['revision'], 'quota_bytes': quota['quota_bytes'], 'reserve_bytes': quota['reserve_bytes'],
        })
        assert restored['reason'] is None
        clock.advance(timedelta(days=1))  # Ті самі зникнення не можуть підтвердити відхилений обхід.
        await until(api, clock, lambda item: item.get('reason') == 'quarantine_sku_drop')
        current, = await _reviews(panel)
        assert current['previous'] == review['previous']
        assert current['candidate']['run_id'] != review['candidate']['run_id']
        assert await rows(api, _PUBLICATION) == before


async def test_newest_quarantine_supersedes_old_even_after_rejection(open_client, postgres_dsn, clock, tmp_path):
    api, _, replies = await _quarantine(open_client, postgres_dsn, clock, tmp_path, three_windows=True)
    roles, _ = _roles()
    before = await rows(api, _PUBLICATION)
    async with _panel(api, clock, tmp_path, roles) as panel:
        old, = await _reviews(panel)
        replies[route()] = page(product(41))
        clock.advance(timedelta(days=1))
        await until(api, clock, lambda item: item.get('reason') == 'quarantine_sku_drop' and item['accepted'] == 1)
        current, = await _reviews(panel)
        assert current['previous'] == old['previous']
        assert current['candidate']['run_id'] != old['candidate']['run_id']
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(old))).status == 409
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(current, 'reject'))).status == 200
        assert await _reviews(panel) == []
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(old))).status == 409
    assert await rows(api, _PUBLICATION) == before


async def test_late_approval_does_not_rewrite_capacity(open_client, postgres_dsn, clock, tmp_path):
    api, _, _ = await _quarantine(open_client, postgres_dsn, clock, tmp_path)
    clock.advance(timedelta(hours=4))
    roles, _ = _roles()
    async with _panel(api, clock, tmp_path, roles) as panel:
        review, = await _reviews(panel)
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=_decision(review))).status == 200
    assert await rows(api, _PUBLICATION) == [(int(review['candidate']['run_id']),)]
    assert await rows(api, _CAPACITY) == [('missed', 'quarantine_sku_drop', 0)]


async def test_partial_walk_is_not_reviewable(open_client, postgres_dsn, clock, tmp_path):
    api, _, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {
        route(): page(*(product(i) for i in range(1, 101)), total=101),
        route(offset=100): page(product(101, branchId=OTHER), offset=100, total=101),
    })
    await enable(api)
    status = await until(api, clock, lambda item: item['state'] == 'incomplete')
    assert status['pages'] == 1 and status['accepted'] == 100
    ((run_id,),) = await rows(api, 'SELECT id FROM catalog_runs')
    roles, _ = _roles()
    async with _panel(api, clock, tmp_path, roles) as panel:
        assert await _reviews(panel) == []
        data = {'run_id': str(run_id), 'review': '0' * 64, 'decision': 'approve', 'confirm': True}
        assert (await panel.post(REVIEW_PATH, headers=ADMIN, json=data)).status == 409
    assert await rows(api, _PUBLICATION) == []


@pytest.mark.browser
async def test_quarantine_dialog_requires_fresh_review_after_refusal_or_d13_change(
    open_client, postgres_dsn, clock, tmp_path, abkit_host,
):
    api, _, _ = await _quarantine(open_client, postgres_dsn, clock, tmp_path, panel_port=0)
    roles, decisions = _roles()
    before = await rows(api, _PUBLICATION)
    admin = '#catalog-admin'
    review = '#catalog-review'
    accept = 'Підтвердити та опублікувати'
    app = api.app
    panel = create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], allowed_peer='127.0.0.1',
                         matching=app[MATCHING], discovery=app[DISCOVERY], clock=clock,
                         catalog_access=CatalogAccess(roles, 'test-supervisor-token'))
    release = asyncio.Event()

    class DelayedSettings(Ingress):
        async def forward(self, request):
            response = await super().forward(request)
            if request.match_info.get('path') == 'products/catalog/storage':
                await release.wait()
            return response

    async with DelayedSettings().serve(panel) as ingress:
        host = await AbHost.start(abkit_host, tmp_path / 'catalog-approval-browser')
        try:
            opened = await host.call('open', width=390, height=740)
            tab = Page(host, opened['block'])
            await tab.call('goto', url=str(ingress.url))
            await tab.until("location.hash === '#products'")
            await tab.shown(f'{admin} > summary')
            await tab.click(f'{admin} > summary')
            await tab.shown(f'{review} article')
            await tab.until(f"document.querySelector('{review} article').textContent.includes('2 товарів')")
            await tab.until(f"[...document.querySelectorAll('{review} article button')].every(button => button.disabled)")
            # Налаштування й карантин завантажуються незалежно. Палець уже над кнопкою.
            point = await tab.js("""() => {
                const button = document.querySelector('#catalog-review > button');
                button.scrollIntoView({block: 'center'});
                const rect = button.getBoundingClientRect();
                return [rect.left + rect.width / 2, rect.top + rect.height / 2];
            }""")
            release.set()
            await tab.until("!document.querySelector('#catalog-scope fieldset').disabled")
            assert await tab.js("(x, y) => document.elementFromPoint(x, y)?.matches('#catalog-review > button')", *point)
            await tab.capture('review', 390, 740, slice_='scope')
            await tab.click(f'{review} input')
            decisions[ROLE] = _DENIED
            await tab.click(f'{review} article button', accept)
            await tab.until(f"document.querySelector('{review} [role=status]').textContent.includes('права адміністратора')")
            await tab.until(f"!document.querySelector('{review} article') && !document.querySelector('{review} > button').disabled")
            assert (REVIEW_PATH, 403, 'no-store') in ingress.responses
            decisions[ROLE] = _ACCEPTED
            await tab.click(f'{review} button', 'Оновити карантин')
            await tab.shown(f'{review} article')
            await tab.until(f"!document.querySelector('{review} input').checked")
            await tab.click(f'{review} input')
            await choose(api, clock, tmp_path, ['pantry'])
            await tab.click(f'{review} article button', accept)
            await tab.until(f"document.querySelector('{review} [role=status]').textContent.includes('Вибірка або карантин змінилися')")
            await tab.until(f"!document.querySelector('{review} article') && !document.querySelector('{review} > button').disabled")
            assert (REVIEW_PATH, 409, 'no-store') in ingress.responses
        finally:
            release.set()
            await host.close()
    assert await rows(api, _PUBLICATION) == before
