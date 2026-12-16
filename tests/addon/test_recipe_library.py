import asyncio
from uuid import uuid4

import asyncpg
import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.http import ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, LOGIN_MANAGER

RECIPES = "/recipes"


def open_panel(api, *, through_ingress=True):
    app = api.app
    kwargs = {"allowed_peer": "127.0.0.1"} if through_ingress else {}
    return TestClient(TestServer(create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE], **kwargs)))


async def wait_ready(api):
    async with asyncio.timeout(10):
        await api.app[DATABASE].wait_ready()


async def test_empty_library_after_start_and_restart(open_client, postgres_dsn, tmp_path):
    transport = ReplayTransport({})
    for _ in range(2):
        api = await open_client(postgres_dsn, transport=transport, data_dir=tmp_path, panel_port=0)
        await wait_ready(api)
        async with open_panel(api) as panel:
            response = await panel.get(RECIPES)
            assert response.status == 200
            assert await response.json() == []
        await api.close()
    assert transport.requests == []


async def test_recipe_identity_and_local_listing(open_client, postgres_dsn, schema, tmp_path):
    transport = ReplayTransport({})
    api = await open_client(postgres_dsn, transport=transport, data_dir=tmp_path, panel_port=0)
    await wait_ready(api)
    recipe_id = uuid4()
    source = "synthetic.example"
    url = "https://synthetic.example/1"
    # До появи дії імпорту заповнюємо справжню локальну БД мінімальними синтетичними даними.
    conn = await asyncpg.connect(postgres_dsn, server_settings={"search_path": schema})
    query = """
        INSERT INTO recipes (id, source_key, source_url, dish_key, site_name, title, ingredients)
        VALUES ($1, $2, $3, $4, 'Джерело 1', 'Назва 1', '[{"id":"1","raw":"X"}]')
        RETURNING revision
    """
    try:
        assert await conn.fetchval(query, recipe_id, source, url, "one") == 1
        with pytest.raises(asyncpg.UniqueViolationError):
            await conn.fetchval(query, uuid4(), source, url, "one")
        assert await conn.fetchval(query, uuid4(), source, url, "two") == 1
        assert await conn.fetchval(query, uuid4(), source, f"{url}?id=2", "one") == 1
        assert await conn.fetchval(query, uuid4(), "other.example", url, "one") == 1
        await conn.execute("UPDATE recipes SET revision = 2 WHERE id = $1", recipe_id)
        with pytest.raises(asyncpg.CheckViolationError):
            await conn.execute("UPDATE recipes SET revision = 0 WHERE id = $1", recipe_id)
    finally:
        await conn.close()
    async with open_panel(api) as panel:
        response = await panel.get(RECIPES)
        assert response.status == 200
        rows = await response.json()
        assert len(rows) == 4
        row = next(row for row in rows if row["id"] == str(recipe_id))
        assert (row["revision"], row["title"], row["site_name"], row["source_url"]) == (
            2, "Назва 1", "Джерело 1", url,
        )
        assert "ingredients" not in row
    assert transport.requests == []


async def test_recipe_ingress_boundary(open_client, postgres_dsn, tmp_path):
    api = await open_client(postgres_dsn, transport=ReplayTransport({}), data_dir=tmp_path, panel_port=0)
    await wait_ready(api)
    prefix = "/api/hassio_ingress/test"
    async with open_panel(api) as panel:
        response = await panel.get("/", headers={"X-Ingress-Path": prefix})
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        html = await response.text()
        assert f'<base href="{prefix}/">' in html
        assert '<script src="panel.js" defer>' in html
        response = await panel.get(RECIPES, headers={"X-Ingress-Path": prefix})
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        response = await panel.get(RECIPES, headers={"Sec-Fetch-Site": "cross-site"})
        assert response.status == 403
        assert response.headers["Cache-Control"] == "no-store"
    async with open_panel(api, through_ingress=False) as panel:
        response = await panel.get(RECIPES, headers={"X-Ingress-Path": prefix})
        assert response.status == 403
        assert response.headers["Cache-Control"] == "no-store"
    for path in (RECIPES, "/api/recipes"):
        assert (await api.get(path)).status == 404


async def test_recipes_are_unavailable_without_database(open_client, tmp_path):
    api = await open_client("invalid", transport=ReplayTransport({}), data_dir=tmp_path, panel_port=0)
    async with open_panel(api) as panel:
        assert (await panel.get("/")).status == 200
        for path, expected_status in ((RECIPES, 503), (f"{RECIPES}/unknown", 503), ("/recipes-other", 404)):
            response = await panel.get(path)
            assert response.status == expected_status
            if expected_status == 503:
                assert response.headers["Cache-Control"] == "no-store"
