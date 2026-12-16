import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.browser import AbHost
from price_radar.app.http import HttpResponse, ReplayResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.recipe_measures import convert_quantity
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, LOGIN_MANAGER, RECIPE_POLICIES, RECIPE_SEARCH

from test_recipe_library import wait_ready
from test_recipe_search import HTML, INPUT, NOT_FOUND, PATH, ROBOTS, SEARCH, finish, seen

PREFERENCES = "/recipes/settings"
PUBLIC = "/api/settings"
CUSTOM = {"host": "synthetic.example", "name": "Приватний профіль", "aliases": ["www.synthetic.example"],
          "recipe_paths": ["/uk/recipes/"], "recipe_id": "id", "photo_hosts": ["images.synthetic.example"],
          "search": {"kind": "json", "path": "/api/search", "query_field": "q", "results_field": "recipes"}}


def ingress(api, *, proxied=True):
    app = api.app
    kwargs = {"allowed_peer": "127.0.0.1"} if proxied else {}
    return TestClient(TestServer(create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE],
                                              discovery=app[DISCOVERY], recipe_search=app[RECIPE_SEARCH],
                                              recipe_policies=app[RECIPE_POLICIES], **kwargs)))


async def request(client, method, path, *, status=200, **kwargs):
    async with client.request(method, path, **kwargs) as response:
        assert response.status == status, await response.text()
        return await response.json()


def patch(revision, values, **kwargs):
    return {"schema_version": 1, "revision": revision, "values": values, **kwargs}


@pytest.mark.browser
async def test_recipe_preferences_save_disable_and_preserve_stale_edits(open_client, postgres_dsn, abkit_host, tmp_path):
    api = await open_client(postgres_dsn, transport=ReplayTransport({}), panel_port=0, data_dir=tmp_path)
    await wait_ready(api)
    async with ingress(api) as panel, asyncio.timeout(10):
        host = await AbHost.start(abkit_host, tmp_path / "recipe-preferences-browser")
        try:
            url = str(panel.make_url("/").with_fragment("recipe-settings"))
            block = (await host.call("open", url=url))["block"]

            async def evaluate(js):
                return (await host.call("eval", block=block, function=js, world="page"))["value"]

            async def until(condition):
                while not await evaluate(f"() => {condition}"):
                    await asyncio.sleep(0.01)

            after = 0
            while True:
                batch = await host.call("events", block=block, after=after, wait=True)
                if any(event["type"] == "loaded" for event in batch["events"]):
                    break
                after = batch["next"]

            await until("!document.querySelector('#recipe-settings-form').hidden")
            await evaluate("""() => {
                document.querySelector('[data-builtin-host="shuba.life"]').click();
                document.querySelector('#recipe-setting-enabled').click();
                document.querySelector('#recipe-settings-save').click();
                return true;
            }""")
            await until("document.querySelector('#recipe-settings-status').textContent === 'Налаштування збережено.'")
            current = await request(panel, "GET", PREFERENCES)
            assert current["values"] == {"recipes_enabled": False,
                                         "recipe_sites": [{"host": "shuba.life", "enabled": True}]}
            await evaluate("""() => {
                document.querySelector('#recipe-settings-back').click();
                return true;
            }""")
            await until("!document.querySelector('#recipe-settings-action').hidden")
            assert await evaluate("() => document.querySelector('#recipe-search').hidden")
            await evaluate("() => { document.querySelector('#recipe-settings-action').click(); return true; }")
            await until("!document.querySelector('#recipe-settings-form').hidden")

            current = await request(panel, "POST", PREFERENCES,
                                    json=patch(current["revision"], {"recipe_servings": 8}))
            await evaluate("""() => {
                const servings = document.querySelector('#recipe-setting-servings');
                servings.value = '12';
                servings.dispatchEvent(new Event('input', {bubbles: true}));
                document.querySelector('#recipe-settings-save').click();
                return true;
            }""")
            await until("!document.querySelector('#recipe-settings-reload').hidden")
            assert await evaluate("""() => document.querySelector('#recipe-setting-servings').value === '12'
                && document.querySelector('#recipe-settings-error').textContent.includes('в іншому місці')
                && document.querySelector('#recipe-settings-save').disabled""")
            assert await request(panel, "GET", PREFERENCES) == current
        finally:
            await host.close()


async def test_recipe_policy_persists_and_private_values_stay_in_ingress(open_client, postgres_dsn, tmp_path):
    transport = ReplayTransport({})
    kwargs = {"transport": transport, "panel_port": 0, "data_dir": tmp_path}
    api = await open_client(postgres_dsn, **kwargs)
    await wait_ready(api)
    async with ingress(api) as panel:
        response = await panel.get(PREFERENCES)
        assert response.headers["Cache-Control"] == "no-store"
        empty = await response.json()
        assert empty["revision"] == 0 and empty["values"] == {}
        assert empty["effective"]["recipe_chains"] == {"value": None, "source": "default"}
        assert empty["effective"]["recipe_servings"] == {"value": 4, "source": "default"}
        assert empty["effective"]["recipe_sites"] == {"value": [], "source": "default"}
        assert {row["host"] for row in empty["builtins"]} == {
            "klopotenko.com", "shuba.life", "picantecooking.com", "www.smachno.in.ua",
        }
        assert all(empty["catalogs"].values())
        assert (await panel.get(PREFERENCES, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
        assert (await panel.post(PREFERENCES, data={"recipe_servings": "6"})).status == 415
        assert (await panel.post(PREFERENCES, json=patch(0, {}),
                                 headers={"Sec-Fetch-Site": "cross-site"})).status == 403
        assert (await api.get(PREFERENCES)).status == 404
        assert (await api.post(PREFERENCES, json=patch(0, {}))).status == 404

        baseline = (await request(api, "POST", PUBLIC, json={"policy": patch(0, {"plan_max_stores": 3})}))["policy"]
        values = {"recipe_sites": [CUSTOM], "recipe_servings": 6, "recipe_suggestion_count": 5,
                  "recipe_round_packages": False, "recipe_criterion": "unit_with_pantry", "recipe_chains": ["metro"],
                  "recipe_robots_ttl_hours": 1, "recipe_sitemap_refresh_days": 90, "recipe_pantry_enabled": True,
                  "recipe_have_by_default": ["  СІЛЬ  "], "recipe_measure_overrides": {"densities_g_ml": {"сіль": 2}},
                  "recipe_produce_weight_overrides": {"морква": {"minimum": 180, "estimate": 190, "maximum": 200}}}
        current = await request(panel, "POST", PREFERENCES, json=patch(baseline["revision"], values))
        assert current["values"]["recipe_have_by_default"] == ["сіль"]
        assert current["effective"]["recipe_servings"] == {"value": 6, "source": "ha_global"}
        public = (await request(api, "GET", PUBLIC))["policy"]
        assert public["values"]["plan_max_stores"] == 3
        private = {key for key in values if key in public["recipe_private"]}
        assert private == {"recipe_sites", "recipe_have_by_default", "recipe_measure_overrides",
                           "recipe_produce_weight_overrides"}
        assert all(row == {"count": 1, "source": "ha_global"} for row in public["recipe_private"].values())
        assert not private & (public["values"].keys() | public["global"].keys() | public["reset"]["global"].keys())
        assert all(text not in str(public) for text in ("synthetic.example", "Приватний профіль", "морква", "сіль"))

        for invalid in ({"recipe_servings": 6.5}, {"recipe_chains": ["not-a-chain"]}, {"recipe_robots_ttl_hours": 0},
                        {"recipe_sitemap_refresh_days": 91}, {"recipe_suggestion_count": True},
                        {"recipe_measure_overrides": {"densities_g_ml": {"сіль": 0}}},
                        {"recipe_measure_overrides": {"volumes_ml": {"невідома": 14}}},
                        {"recipe_produce_weight_overrides": {"морква": {"minimum": 9, "estimate": 8, "maximum": 10}}},
                        {"recipe_sites": [{**CUSTOM, "recipe_paths": ["/uk/../all/"]}]}, {"plan_max_stores": 1}):
            error = await request(panel, "POST", PREFERENCES, status=400,
                                  json=patch(current["revision"], {"recipe_round_packages": True, **invalid}))
            assert error["field"] == next(iter(invalid))
        assert (await request(panel, "POST", PREFERENCES, status=409,
                              json=patch(baseline["revision"], {"recipe_servings": 1}))) == {
            "error": "stale_policy", "field": "revision",
        }
        wrong_version = {**patch(current["revision"], {"recipe_servings": 1}), "schema_version": 0}
        assert (await request(api, "POST", PUBLIC, status=400, json={"policy": wrong_version}))["field"] == "schema_version"
        assert await request(panel, "GET", PREFERENCES) == current
    async with ingress(api, proxied=False) as panel:
        assert (await panel.get(PREFERENCES, headers={"X-Forwarded-For": "172.30.32.2"})).status == 403
    await api.close()

    api = await open_client(postgres_dsn, **kwargs)
    await wait_ready(api)
    async with ingress(api) as panel:
        assert await request(panel, "GET", PREFERENCES) == current
        assert (await request(panel, "GET", "/recipes/sources"))["sources"][0]["source"] == CUSTOM["host"]
        runtime = api.app[RECIPE_POLICIES].current
        assert (runtime.servings, runtime.suggestion_count, runtime.round_packages, runtime.criterion) == (
            6, 5, False, "unit_with_pantry",
        )
        assert runtime.chains_for(("silpo", "metro")) == ("metro",)
        assert runtime.have_by_default == {"сіль"}
        assert convert_quantity(2, "ml", "g", product="сіль", measure_overrides=runtime.measure_overrides).quantity == 4
        assert convert_quantity(1, "pcs", "g", product="морква",
                                produce_weight_overrides=runtime.produce_weight_overrides).quantity == 190
        reduced = await request(panel, "POST", PREFERENCES, json=patch(current["revision"], {
            "recipe_pantry_enabled": False, "recipe_chains": [],
        }))
        runtime = api.app[RECIPE_POLICIES].current
        assert runtime.chains_for(("metro",)) == () and runtime.criterion == "checkout"
        assert not runtime.have_by_default and reduced["values"]["recipe_have_by_default"] == ["сіль"]
        reset = await request(panel, "POST", PREFERENCES, json=patch(reduced["revision"], {}, reset=True))
        assert reset["values"] == {} and reset["effective"] == empty["effective"]
        assert api.app[RECIPE_POLICIES].current.chains_for(("metro",)) == ("metro",)
        assert (await request(api, "GET", PUBLIC))["policy"]["values"] == {"plan_max_stores": 3}
    assert transport.requests == []


async def test_configured_sources_are_scoped_and_removal_only_clears_cache(open_client, postgres_dsn, clock, tmp_path):
    doc = b'{"recipes":[{"title":"1","url":"/uk/recipes/test?id=1&utm_campaign=tag"},' \
          b'{"title":"2","url":"/uk/recipes/test"},{"title":"3","url":"/news/?id=4"}]}'
    host = CUSTOM["host"]
    root = f"https://{host}"
    robots = ("GET", root + "/robots.txt")
    search = ("GET", root + "/api/search?q=test")
    transport = ReplayTransport({robots: NOT_FOUND, search: HttpResponse(200, doc, {"Content-Type": "application/json"})})
    api = await open_client(postgres_dsn, transport=transport, panel_port=0, data_dir=tmp_path)
    await wait_ready(api)
    async with ingress(api) as panel:
        count = [{**CUSTOM, "host": f"site{i}.example", "aliases": []} for i in range(16)]
        body = await request(panel, "POST", PREFERENCES, json=patch(0, {"recipe_sites": count}))
        for sites in ([*count, CUSTOM], [CUSTOM, {**CUSTOM, "host": host.upper()}],
                      [CUSTOM, {**CUSTOM, "host": "second.example"}],
                      [{**CUSTOM, "host": "food.obozrevatel.com"}], [{**CUSTOM, "host": "127.0.0.1"}],
                      [{**CUSTOM, "aliases": ["smachno.in.ua"]}, {"host": "www.smachno.in.ua"}]):
            error = await request(panel, "POST", PREFERENCES, status=400,
                                  json=patch(body["revision"], {"recipe_sites": sites}))
            assert error["field"] == "recipe_sites"
        disabled = await request(panel, "POST", PREFERENCES, json=patch(body["revision"], {
            "recipe_sites": [{**CUSTOM, "enabled": False}, {"host": "shuba.life", "enabled": False}],
        }))
        assert all(not source["enabled"] for source in (await request(panel, "GET", "/recipes/sources"))["sources"])
        query = {"query": "test", "sources": [host]}
        assert (await panel.post(PATH, json=query)).status == 400
        assert transport.requests == []
        enabled = await request(panel, "POST", PREFERENCES, json=patch(disabled["revision"], {
            "recipe_sites": [CUSTOM], "recipe_robots_ttl_hours": 1,
        }))
        first = await finish(clock, panel.post(PATH, json=query))
        source, = (await first.json())["sources"]
        assert source["results"] == [{"title": "1", "url": root + "/uk/recipes/test?id=1"}]
        clock.advance(timedelta(hours=1))
        assert (await finish(clock, panel.post(PATH, json=query))).status == 200
        assert transport.requests == [robots, search, robots, search]
        recipe_id = uuid4()
        db = api.app[DATABASE]
        async with db.acquire() as connection:
            await connection.execute("""
                INSERT INTO recipes (id, source_key, source_url, dish_key, site_name, title, ingredients)
                VALUES ($1, $2, $3, '1', '1', '1', '[{"id":"1","raw":"X"}]')
                """, recipe_id, host, source["results"][0]["url"])
            assert await connection.fetchval("SELECT EXISTS(SELECT FROM recipe_robots WHERE host=$1)", host)
        removed = await request(panel, "POST", PREFERENCES, json=patch(enabled["revision"], {
            "recipe_sites": [{**CUSTOM, "host": "new.example"}],
        }))
        assert (await request(panel, "GET", "/recipes/sources"))["sources"][0]["source"] == "new.example"
        async with db.acquire() as connection:
            assert not await connection.fetchval("SELECT EXISTS(SELECT FROM recipe_robots WHERE host=$1)", host)
        assert (await request(panel, "GET", "/recipes"))[0]["id"] == str(recipe_id)
        await request(panel, "POST", PREFERENCES, json=patch(removed["revision"], {
            "recipe_sites": [{**CUSTOM, "name": "Інша назва"}],
        }))
        assert (await request(panel, "GET", "/recipes/sources"))["sources"][0]["source"] == host
        assert transport.requests == [robots, search, robots, search]


async def test_disable_invalidates_an_inflight_search_without_replay(open_client, postgres_dsn, clock, tmp_path):
    blocked = asyncio.get_running_loop().create_future()
    transport = ReplayTransport({ROBOTS: NOT_FOUND, SEARCH: ReplayResponse(200, HTML, (blocked,))})
    api = await open_client(postgres_dsn, transport=transport, panel_port=0, data_dir=tmp_path)
    await wait_ready(api)
    async with ingress(api) as panel:
        initial = await request(panel, "POST", PREFERENCES, json=patch(0, {"recipe_sites": [{"host": "shuba.life"}]}))
        in_flight = asyncio.create_task(panel.post(PATH, json=INPUT))
        await seen(transport, 1)
        clock.advance(timedelta(seconds=2))
        await seen(transport, 2)
        # Публічне поле з опцій HA має діяти на вже відкриту панель.
        disabled = (await request(api, "POST", PUBLIC, json={"policy": patch(initial["revision"], {
            "recipes_enabled": False,
        })}))["policy"]
        async with asyncio.timeout(2):
            assert (await in_flight).status == 403
        assert (await panel.get("/recipes")).status == 403
        assert (await panel.post(PATH, json=INPUT)).status == 403
        assert (await panel.post("/recipes/sitemap/cancel", json={"source": "shuba.life", "job_id": "1"})).status == 403
        assert await request(panel, "GET", "/recipes/sources") == {"enabled": False, "sources": []}
        assert (await request(panel, "GET", PREFERENCES))["values"]["recipes_enabled"] is False
        await request(panel, "POST", PREFERENCES, json=patch(disabled["revision"], {"recipes_enabled": None}))
        assert await request(panel, "GET", "/recipes") == []
        assert (await request(panel, "GET", "/recipes/sources"))["enabled"] is True
        assert transport.requests == [ROBOTS, SEARCH]
