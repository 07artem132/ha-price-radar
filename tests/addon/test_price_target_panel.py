from datetime import timedelta
from urllib.parse import quote_plus
from uuid import uuid4

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, LOGIN_MANAGER
from test_price_collection import METRO, ROOT, replay_json, request
from test_price_targets import PATH, configured, store, unit_target
from test_store_discovery import drive


async def test_ingress_price_target_edit_and_private_plan_draft(open_client, postgres_dsn, clock, tmp_path):
    catalog, api, watch_id = await configured(
        open_client, postgres_dsn, clock, chains=("metro",), panel_port=0, data_dir=tmp_path,
    )
    app = api.app
    watch, = await request(api, "GET", "/api/watchlist")
    query = "разова позиція"
    catalog.responses["GET", f"{ROOT}{METRO}/products/search/?q={quote_plus(query)}"] = replay_json(200, {"results": []})
    plan = await drive(clock, request(api, "POST", "/api/plan", json={"items": [
        {"product_key": watch["product_key"], "unit": "kg", "amount": 0.375},
        {"query": query, "amount": 2},
    ]}))
    assert await request(api, "GET", f"/api/plan/{plan['plan_id']}") == plan
    assert all(not key.startswith("_") for key in plan)
    draft_path = f"{PATH}/draft/{plan['plan_id']}"
    async with api.get(draft_path) as response:
        assert response.status == 404
    async with TestClient(TestServer(create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE],
                                                  allowed_peer="127.0.0.1", discovery=app[DISCOVERY],
                                                  clock=clock))) as panel:
        async with panel.get("/?tab=targets", headers={"X-Ingress-Path": "/api/hassio_ingress/example"}) as response:
            html = await response.text()
            assert '<base href="/api/hassio_ingress/example/">' in html and 'Цілі ціни' in html
        async with panel.get(draft_path, headers={"Sec-Fetch-Site": "cross-site"}) as response:
            assert response.status == 403
        settings = await request(panel, "GET", f"{PATH}/settings")
        assert settings["enabled"] is False
        patch = {"enabled": True, "revision": settings["revision"]}
        saved = await request(panel, "POST", f"{PATH}/settings", json=patch)
        assert saved["enabled"] is True and saved["revision"] > patch["revision"]
        await request(panel, "POST", f"{PATH}/settings", status=409, json={**patch, "enabled": False})
        context = await request(panel, "GET", f"{PATH}/context")
        assert [row["id"] for row in context["watches"]] == [watch_id]
        assert [{k: row[k] for k in ("chain", "store_id")} for row in context["stores"]] == [store()]
        target = await request(panel, "POST", PATH, status=201, json=unit_target(watch_id))
        await request(panel, "PUT", f"{PATH}/{target['id']}", json={
            **unit_target(watch_id, name="Нова назва"), "revision": target["revision"],
        })
        await request(panel, "PUT", f"{PATH}/{target['id']}", status=409, json={
            **unit_target(watch_id, name="Чернетка"), "revision": target["revision"],
        })
        network = list(catalog.transport.requests)
        async with panel.get(draft_path) as response:
            assert response.status == 200, await response.text()
            assert response.headers["Cache-Control"] == "no-store"
            rows = (await response.json())["items"]
        assert [(row["watch_id"], row["unit"], row["amount"]) for row in rows] == [
            (watch_id, "kg", "0.375"), (None, "pack", "2"),
        ]
        assert rows[1]["label"] == query
        assert catalog.transport.requests == network
        assert [row["id"] for row in await request(api, "GET", "/api/watchlist")] == [watch_id]
        current, = (await request(panel, "GET", PATH))["targets"]
        assert current["id"] == target["id"]
        await request(panel, "DELETE", f"{PATH}/{target['id']}?revision={target['revision']}", status=409)
        await request(panel, "DELETE", f"{PATH}/{target['id']}?revision={current['revision']}", status=204)
        assert not (await request(panel, "GET", PATH))["targets"]
        legacy = uuid4()
        await app[DATABASE].save_plan(legacy, {"plan_id": str(legacy)}, clock.now())
        response = await request(panel, "GET", f"{PATH}/draft/{legacy}", status=404)
        assert response["error"] == "plan_has_no_draft"
        clock.advance(timedelta(days=8))
        response = await request(panel, "GET", draft_path, status=404)
        assert response["error"] == "plan_unavailable"
