import pytest

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.server import DISCOVERY

from test_catalog_access import ADMIN, MEMBER, ROLE, SETTINGS, _panel
from test_price_collection import Catalogue, METRO, wait_for_scan
from test_product_panel import ready
from test_product_panel_browser import open_panel, open_products
from test_store_discovery import drive

PREVIEW = '/products/catalog/scope'


async def test_scope_preview_never_writes_or_exposes_watch_names_to_members(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, data_dir=tmp_path, transport=catalog.transport)
    await ready(api)
    await drive(clock, catalog.settings(api, chains=['metro'], store_overrides={'metro': METRO}))
    await wait_for_scan(api, clock=clock, timeout=15)
    await drive(clock, catalog.watch(api, clock))
    replies = {ROLE: HttpResponse(204, b'', {})}
    calls = catalog.transport.requests.copy()
    async with _panel(api, clock, tmp_path, ReplayTransport(replies)) as panel:
        current = await (await panel.get(SETTINGS, headers=ADMIN)).json()
        chosen = {**current, 'collection_mode': 'selected', 'included_categories': ['dairy', 'dog_food'],
                  'excluded_categories': ['pets', 'cheese']}
        snapshot = await panel.post(PREVIEW, headers=ADMIN, json=chosen)
        assert snapshot.status == 200 and snapshot.headers['Cache-Control'] == 'no-store'
        preview = await snapshot.json()
        assert preview['watches'] and preview['chains'] == [api.app[DISCOVERY].registry['metro'].name]
        assert preview['restricted'] and not preview['empty']
        nodes = {item['key']: item for item in preview['categories']}
        assert nodes['milk']['outcome'] == 'accepted'
        assert nodes['milk']['parent'] == 'dairy'
        assert nodes['dog_food']['outcome'] == nodes['hard_cheese']['outcome'] == 'excluded'
        assert nodes['sausage']['outcome'] == 'unselected'
        paused = {**chosen, 'included_categories': []}
        assert (await (await panel.post(PREVIEW, headers=ADMIN, json=paused)).json())['empty']
        assert await (await panel.get(SETTINGS, headers=ADMIN)).json() == current
        assert (await panel.post(PREVIEW, headers=ADMIN, json={**chosen, 'admin': True})).status == 400
        changed = await (await panel.post(SETTINGS, headers=ADMIN, json=chosen)).json()
        assert (await panel.post(PREVIEW, headers=ADMIN, json=paused)).status == 409
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.post(PREVIEW, headers=MEMBER, json=changed)).status == 403
        assert (await panel.post(SETTINGS, headers=MEMBER, json=paused)).status == 403
    await api.close()
    restarted = await open_client(postgres_dsn, data_dir=tmp_path, transport=catalog.transport)
    await ready(restarted)
    replies[ROLE] = HttpResponse(204, b'', {})
    async with _panel(restarted, clock, tmp_path, ReplayTransport(replies)) as panel:
        assert await (await panel.get(SETTINGS, headers=ADMIN)).json() == changed
        assert (await (await panel.post(PREVIEW, headers=ADMIN, json=changed)).json())['watches'] == preview['watches']
    assert catalog.transport.requests == calls


@pytest.mark.browser
@pytest.mark.parametrize('width', [320, 1280])
async def test_choose_only_milk_and_hard_cheese_then_restore_in_portal(open_panel, postgres_dsn, width):
    async with open_panel(postgres_dsn, Catalogue(), width=width) as (_, ingress, page):
        await open_products(page, ingress, 0)
        await page.shown('#catalog-admin > summary')
        await page.click('#catalog-admin > summary')
        await page.until("document.getElementById('scope-summary').textContent === 'Усі категорії'")
        await page.click('#catalog-scope input[value=selected]')
        await page.until("document.getElementById('scope-summary').textContent.includes('немає дозволених')")

        async def choose_cheese_group(rule):
            await page.shown('#scope-cheese')
            await page.js('''rule => {
                const input = document.getElementById('scope-cheese');
                input.value = rule;
                input.dispatchEvent(new Event('change', {bubbles: true}));
            }''', rule)
            await page.until("!document.getElementById('scope-save').disabled")

        await page.click('#scope-tree button', 'Молочні продукти')
        await page.choose('#scope-milk', 'include', 'Молоко')
        await page.until("!document.getElementById('scope-save').disabled")
        await page.click('#scope-search')
        await page.call('input', events=[{'type': 'text', 'text': 'тверді'}])
        await page.choose('#scope-hard_cheese', 'include', 'Тверді сири')
        await page.until("document.getElementById('scope-includes').textContent.includes('Тверді сири')")
        await choose_cheese_group('exclude')
        await page.until("document.getElementById('scope-state-hard_cheese').textContent.includes('Виключено')")
        await choose_cheese_group('inherit')
        await page.until("document.getElementById('scope-state-hard_cheese').textContent === 'Збиратиметься'")
        assert await page.js('() => document.documentElement.scrollWidth === innerWidth')
        await page.capture('selected', width, 720, slice_='scope')
        if width == 320:
            await page.js("() => document.getElementById('scope-save').scrollIntoView({block: 'center'})")
            await page.capture('impact', width, 720, slice_='scope')
        await page.click('#scope-save')
        await page.until("document.getElementById('scope-save-status').textContent.includes('збережено')")
        await page.click('#catalog-admin > summary')
        await page.until("!document.getElementById('catalog-admin').open")
        await page.click('#catalog-admin > summary')
        await page.until("document.getElementById('scope-save-status').textContent === '' && "
                         "document.getElementById('scope-summary').textContent === 'Лише вибрані категорії'")
        assert await page.js("() => document.getElementById('scope-milk').value === 'include' && "
                             "document.getElementById('scope-hard_cheese').value === 'include' && "
                             "document.getElementById('scope-dairy').value === 'inherit'")
        await page.click('#catalog-scope input[value=all]')
        await page.until("document.getElementById('scope-summary').textContent === 'Усі категорії'")
        await page.click('#scope-revert')
        await page.until("document.getElementById('scope-summary').textContent === 'Лише вибрані категорії'")
        assert sum(path == SETTINGS and method == 'POST' for method, path in ingress.requests) == 1
