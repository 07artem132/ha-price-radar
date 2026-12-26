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
            assert response.status == 405
    assert addon.catalog_filters == [{'chain': 'silpo'}, {'chain': 'silpo'}]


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
