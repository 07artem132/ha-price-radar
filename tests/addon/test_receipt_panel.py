"""Приватний огляд чеків через справжню панель та керовані HTTP-відповіді."""

import asyncio
from datetime import timedelta

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.catalog_access import CatalogAccess
from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNT_SYNC, ACCOUNTS, DATABASE, HTTP

from test_account_purchases import checkbox_text, item, order
from test_catalog_access import ADMIN, MEMBER, ROLE
from test_product_panel import PREFIX, ready
from test_receipt_import import PUBLIC, REMOTE, receipt
from test_silpo_account import OFFLINE, ONLINE, login, run, shop

HISTORY = "/api/receipts"
PROGRESS = HISTORY + "/sync-status"
SYNC = "/api/accounts/silpo/sync"


def portal(api, clock, tmp_path, roles):
    app = api.app
    manager = LoginManager(BrowserEngine(tmp_path, api.session), app[ACCOUNTS], clock, tmp_path)
    panel = create_panel(manager, app[ACCOUNTS], app[DATABASE], allowed_peer="127.0.0.1", clock=clock,
                         catalog_access=CatalogAccess(roles, "test-supervisor-token"),
                         account_sync=app[ACCOUNT_SYNC], receipt_http=app[HTTP])
    return TestClient(TestServer(panel))


async def test_receipt_panel_requires_current_admin_for_every_read_import_and_sync(
    open_client, postgres_dsn, clock, tmp_path,
):
    external = ReplayTransport({})
    api = await open_client(postgres_dsn, data_dir=tmp_path, transport=external)
    await ready(api)
    replies = {ROLE: HttpResponse(403, b"", {})}
    async with portal(api, clock, tmp_path, ReplayTransport(replies)) as panel:
        for headers in (MEMBER, PREFIX, {**ADMIN, "Sec-Fetch-Site": "cross-site"}):
            for method, path in (("GET", HISTORY), ("GET", PROGRESS), ("POST", SYNC), ("POST", HISTORY)):
                response = await panel.request(method, path, headers=headers,
                                               json={"url": PUBLIC} if method == "POST" else None)
                assert response.status == 403
                assert "no-store" in response.headers["Cache-Control"]
        assert not external.requests
        replies[ROLE] = HttpResponse(204, b"", {})
        for query in ("?offset=1&offset=0", "?offset=-1", "?offset=1.5", "?offset=9223372036854775808", "?q=x"):
            assert (await panel.get(HISTORY + query, headers=ADMIN)).status == 400
        assert (await panel.post(HISTORY, headers=ADMIN, data={"url": PUBLIC})).status == 415
        assert (await panel.post(SYNC, headers=ADMIN, json={"chain": "atb"})).status == 400
        assert (await panel.post(SYNC, headers=ADMIN, json={})).status == 409
        assert (await panel.post("/api/accounts/atb/sync", headers=ADMIN, json={})).status == 501
        assert not external.requests
        assert (await panel.get(HISTORY, headers=ADMIN)).status == 200
        replies[ROLE] = HttpResponse(403, b"", {})
        assert (await panel.get(HISTORY, headers=ADMIN)).status == 403


async def test_private_import_counts_without_echoing_fiscal_key_url_or_raw_lines(
    open_client, postgres_dsn, clock, tmp_path, caplog,
):
    text = receipt(clock.today(), "11abcd", "Сир 200 г 39.90 А", "Попередження TEST-SKIPPED")
    external = ReplayTransport({REMOTE: checkbox_text(text)})
    api = await open_client(postgres_dsn, data_dir=tmp_path, transport=external)
    await ready(api)
    async with portal(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b"", {})})) as panel:
        for invalid in ({"url": "https://example.org/receipt"}, {"url": PUBLIC + "?other"},
                        {"url": PUBLIC, "text": text}, {"text": "TEST-SKIPPED"}):
            response = await panel.post(HISTORY, headers=ADMIN, json=invalid)
            assert response.status == 400 and "TEST-SKIPPED" not in await response.text()
        assert not external.requests
        for duplicate, payload in enumerate(({"url": PUBLIC}, {"text": text})):
            result = await panel.post(HISTORY, headers=ADMIN, json=payload)
            assert result.status == 200 and "no-store" in result.headers["Cache-Control"]
            assert await result.json() == {"duplicate": bool(duplicate), "item_count": 1, "unparsed": 2}
        assert external.requests == [REMOTE]
        response = await panel.get(HISTORY, headers=ADMIN)
        assert "no-store" in response.headers["Cache-Control"]
        history = await response.json()
        assert history["count"] == 1 and history["products"] == []
        assert history["receipts"] == [{"day": clock.today().isoformat(), "source": "checkbox", "total": 39.9,
                                        "items": [{"title": "Сир 200 г", "qty": 1, "price": 39.9, "total": 39.9}]}]
        for private in ("1234567890", "11ABCD", PUBLIC, "TEST-SKIPPED", "Тестовий магазин"):
            assert private not in await response.text() and private not in caplog.text


async def test_pull_includes_online_and_store_and_shares_manual_limit_with_ha(shop, tmp_path, clock):
    api, fake, _ = shop
    await login(api, clock)
    today = clock.today()
    milk = item(321, "Молоко 2,5% 900 г", 42.90)
    fake.orders = [order(today - timedelta(days=4), "offline-id", milk, milk)]
    fake.online_orders = [order(today, "online-id", milk)]
    async with portal(api, clock, tmp_path, ReplayTransport({ROLE: HttpResponse(204, b"", {})})) as panel:
        async def read(path=HISTORY):
            result = await panel.get(path, headers=ADMIN)
            assert result.status == 200 and "no-store" in result.headers["Cache-Control"]
            return await result.json()

        cold = await read()
        assert not cold["receipts"] and not any(name in {OFFLINE, ONLINE} for name, _ in fake.calls)
        account, = cold["accounts"]
        assert account == {"chain": "silpo", "connected": True, "state": "connected", "last_sync": None,
                           "running": False}
        started = await panel.post(SYNC, headers=ADMIN, json={})
        assert started.status == 202 and await started.json() == {"status": "started"}

        async def finish():
            while (await read(PROGRESS))["accounts"][0]["running"]:
                await asyncio.sleep(0.01)

        await run(clock, finish())
        result = await read()
        assert result["accounts"][0]["last_sync"]
        assert result["count"] == 2 and result["products"] == [{"title": milk["name"], "count": 2}]
        assert [row["total"] for row in result["receipts"]] == [42.90, 85.80]
        assert all(row["source"] == "account:silpo" for row in result["receipts"])
        assert "online-id" not in str(result) and "offline-id" not in str(result)
        assert (await api.post(SYNC)).status == 429
        assert (await panel.post(SYNC, headers=ADMIN, json={})).status == 429
        assert (await run(clock, api.delete("/api/accounts/silpo"))).status == 200
        disconnected = await read()
        assert not disconnected["accounts"][0]["connected"]
        assert disconnected["receipts"] == result["receipts"]
