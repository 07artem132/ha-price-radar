import pytest

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.server import DISCOVERY

from test_atb import replay as atb_replay
from test_catalog_worker import settings
from test_catalog_access import ADMIN, MEMBER, ROLE, SETTINGS, _panel
from test_online_service import CATEGORY, MAU, PROM, PROM_STOREFRONT, _online, _target
from test_price_collection import Catalogue, METRO, wait_for_scan
from test_product_panel import ready
from test_product_panel_browser import open_panel, open_products
from test_providers import replay_json
from test_silpo import LOCAL, catalog as silpo_catalog, catalog_ready, control
from test_store_discovery import body, drive, health
from test_varus import STORE as VARUS, catalog_route, document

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
        chain, = preview['chains']
        assert preview['watches'] and chain['name'] == api.app[DISCOVERY].registry['metro'].name
        assert 'milk' in chain['groups'] and 'cream_cheese' not in chain['groups']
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


async def test_online_scope_preview_hides_links_and_matches_the_saved_worker_policy(
    open_client, postgres_dsn, clock, tmp_path,
):
    api = await open_client(postgres_dsn, data_dir=tmp_path)
    await ready(api)
    service, replay = _online(api, clock, {})
    saved = await service.save_selection({"revision": 0, "targets": [
        _target("prom", "1357829570", category=PROM_STOREFRONT, zone="ua"),
        _target("prom", PROM, kind="listing"),
        _target("maudau", MAU),
        _target("epicentr_online", CATEGORY, kind="category"),
    ]})
    replies = {ROLE: HttpResponse(204, b"", {})}
    async with _panel(api, clock, tmp_path, ReplayTransport(replies)) as panel:
        initial = await (await panel.get(SETTINGS, headers=ADMIN)).json()
        draft = {**initial, 'collection_mode': 'selected', 'included_categories': ['tea']}
        view = await (await panel.post(PREVIEW, headers=ADMIN, json=draft)).json()
        online = view['online']
        assert not online['enabled']
        summary = {row['source']: (row['eligible'], row['outside_scope'], row['missing_category'])
                   for row in online['sources']}
        assert summary == {'prom': (1, 0, 1), 'epicentr_online': (0, 1, 0), 'maudau': (0, 0, 1)}
        assert all(private not in str(view) for private in [PROM_STOREFRONT, PROM, MAU, '1357829570', CATEGORY])
        assert await (await panel.get(SETTINGS, headers=ADMIN)).json() == initial
        assert (await service.selection())['targets'] == saved['targets']
        assert len(await service.jobs(clock.today())) == 4
        applied = await panel.post(SETTINGS, headers=ADMIN, json=draft)
        assert applied.status == 200
        job, = await service.jobs(clock.today())
        assert job.selection.target.key == '1357829570'
        assert [target['scope_reason'] for target in (await service.selection())['targets']] == [
            None, 'missing_category', 'missing_category', 'outside_scope']
        paused = await service.save_selection({'revision': 1, 'targets': [_target('maudau', MAU)]})
        assert paused['targets'][0]['scope_reason'] == 'missing_category'
        assert paused['targets'] == (await service.selection())['targets']
        replies[ROLE] = HttpResponse(403, b'', {})
        assert (await panel.post(PREVIEW, headers=MEMBER, json=await applied.json())).status == 403
    assert not replay.requests


async def test_preview_uses_effective_switch_and_atb_evidence_without_store_requests(
    open_client, postgres_dsn, clock, tmp_path,
):
    catalog = Catalogue()
    catalog.responses.update(atb_replay(clock)[2])
    catalog.responses.update(silpo_catalog())
    catalog.responses.update({
        control(LOCAL): catalog_ready(LOCAL),
        catalog_route('tms_city', size=100, _source_include='id,name,lat,long'): replay_json(200, document('cities')),
        catalog_route('tms_shop', q='city_id:8', size=100,
                      _source_include='id,city_id,lat,long,delivery_methods.key,is_darkhub,short_name,address'):
            replay_json(200, document('shops')),
    })
    api = await open_client(postgres_dsn, data_dir=tmp_path, transport=catalog.transport)
    await ready(api)
    stores = {'atb': '1262', 'metro': METRO, 'masterzoo': '482917587', 'varus': VARUS.store_id, 'silpo': LOCAL}
    await drive(clock, catalog.settings(api, chains=list(stores), store_overrides=stores))
    await wait_for_scan(api, clock=clock, timeout=15)
    await settings(api, catalog_enabled_overrides={'atb': True})
    calls = catalog.transport.requests.copy()
    roles = ReplayTransport({ROLE: HttpResponse(204, b'', {})})
    async with _panel(api, clock, tmp_path, roles) as panel:
        initial = await body(panel, 'GET', SETTINGS, headers=ADMIN)
        current = await body(panel, 'POST', SETTINGS, headers=ADMIN, json={**initial, 'excluded_categories': ['pets']})

        async def impacts(**draft):
            data = await body(panel, 'POST', PREVIEW, headers=ADMIN, json={**current, **draft})
            return {source['chain']: source for source in data['chains']}

        every = await impacts()
        assert every['atb']['enabled'] and not every['metro']['enabled']
        assert every['atb']['reason'] == 'full_store_inventory_unverified'
        assert (await health(api))['catalog']['chains']['atb']['reason'] == every['atb']['reason']
        assert 'pet_food' not in every['metro']['groups'] and 'milk' in every['metro']['groups']
        assert every['masterzoo']['reason'] == 'selected_roots_unverified'
        assert not every['masterzoo']['groups']
        limited = await impacts(collection_mode='selected', included_categories=['milk', 'hard_cheese', 'dog_food'])
        assert limited['atb']['showcase'] and limited['atb']['groups'] == ['milk', 'hard_cheese']
        assert limited['atb']['reason'] is None and limited['atb']['direct_groups']
        mixed = await impacts(collection_mode='selected', included_categories=['milk', 'yogurt', 'eggs'])
        assert not mixed['atb']['direct_groups'] and set(mixed['atb']['groups']) == {'milk', 'yogurt', 'eggs'}
        pantry = await impacts(collection_mode='selected', included_categories=['toilet_paper', 'pasta'])
        assert pantry['atb']['direct_groups'] and set(pantry['atb']['groups']) == {'toilet_paper', 'pasta'}
        assert not limited['metro']['showcase'] and limited['metro']['groups'] == ['milk']
        assert limited['metro']['direct_groups'] and not every['metro']['direct_groups']
        assert limited['varus']['direct_groups'] and not every['varus']['direct_groups']
        assert limited['varus']['groups'] == ['milk']
        assert limited['silpo']['direct_groups'] and not every['silpo']['direct_groups']
        assert set(limited['silpo']['groups']) == {'milk', 'hard_cheese'}
        cans = await impacts(collection_mode='selected', included_categories=['canned_fish'])
        assert cans['silpo']['direct_groups'] and cans['silpo']['groups'] == ['canned_fish']
        assert not cans['atb']['groups'] and cans['atb']['reason'] == 'selected_roots_unverified'
        none = await impacts(collection_mode='selected', included_categories=['canned_fish', 'lightly_salted_fish'],
                             excluded_categories=['fish'])
        assert all(row['reason'] == 'empty_scope' and not row['groups'] for row in none.values())
        families = await impacts(collection_mode='selected', included_categories=['sausage', 'eggs', 'cat_food'])
        assert families['silpo']['direct_groups'] and set(families['silpo']['groups']) == {'sausage', 'eggs'}
        wide = await impacts(collection_mode='selected', included_categories=['honey', 'coffee'])
        assert not wide['silpo']['direct_groups'] and set(wide['silpo']['groups']) == {'honey', 'coffee'}
        narrow = await impacts(collection_mode='selected', included_categories=['milk', 'honey', 'dog_food'])
        assert narrow['silpo']['direct_groups'] and set(narrow['silpo']['groups']) == {'milk', 'honey'}
        # АТБ не розрізняє вид тварини; розширення до всього корму без згоди неприпустиме.
        only_cats = await impacts(collection_mode='selected', included_categories=['cat_food'], excluded_categories=[])
        assert only_cats['atb']['reason'] == 'selected_roots_unverified' and not only_cats['atb']['groups']
        assert only_cats['metro']['groups'] == ['cat_food']
        assert only_cats['silpo']['direct_groups'] and only_cats['silpo']['groups'] == ['cat_food']
        assert only_cats['masterzoo']['groups'] == ['cat_food']
        empty = await impacts(collection_mode='selected', included_categories=['dog_food'])
        assert all(row['reason'] == 'empty_scope' and not row['groups'] for row in empty.values())
        assert await body(panel, 'GET', SETTINGS, headers=ADMIN) == current
    assert catalog.transport.requests == calls


@pytest.mark.browser
@pytest.mark.parametrize('width', [320, 1280])
async def test_choose_only_milk_and_hard_cheese_then_restore_in_portal(open_panel, postgres_dsn, clock, width):
    catalog = Catalogue()
    catalog.responses.update(atb_replay(clock)[2])
    async with open_panel(postgres_dsn, catalog, width=width) as (api, ingress, page):
        await drive(clock, catalog.settings(api, chains=['atb', 'metro'], store_overrides={'atb': '1262', 'metro': METRO}))
        await wait_for_scan(api, clock=clock, timeout=15)
        calls = catalog.transport.requests.copy()
        await open_products(page, ingress, 0)
        await page.shown('#catalog-admin > summary')
        await page.click('#catalog-admin > summary')
        await page.until("document.getElementById('scope-summary').textContent === 'Усі категорії'")
        assert await page.js("() => document.querySelector('#scope-chains').innerText.includes('Весь магазин не підтверджено')")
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
        assert await page.js("() => document.querySelector('#scope-chains dd').innerText === 'Вітрина · окремі групи: Молоко.'")
        await choose_cheese_group('inherit')
        await page.until("document.getElementById('scope-state-hard_cheese').textContent === 'Дозволено'")
        assert await page.js("() => document.querySelector('#scope-chains dd').innerText === 'Вітрина · окремі групи: Молоко, Тверді сири.'")
        assert await page.js("() => document.querySelector('#scope-chains dt').innerText.includes('збір вимкнено')")
        assert await page.js("() => document.querySelector('#scope-chains').innerText.includes('Сторінки груп: Молоко.')")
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
        assert catalog.transport.requests == calls
        assert sum(path == SETTINGS and method == 'POST' for method, path in ingress.requests) == 1
