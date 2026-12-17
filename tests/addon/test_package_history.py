import asyncio
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.browser import AbHost, BrowserCallError
from price_radar.app.package_history import observation_package, package_view
from price_radar.app.panel import create_panel
from price_radar.app.providers.base import Offer
from price_radar.app.server import ACCOUNTS, DATABASE, LOGIN_MANAGER

from test_price_collection import Catalogue, METRO, OTHER, request
from test_storage import expect_database

PATH = "/api/packages"
LARGE = "4820000000017"
SMALL = "4820000000024"


def offer(now, *, size=500, gtin=LARGE, sku="tea", taste="Лимон", price=50):
    return Offer(chain="metro", store_id=METRO, price_scope="store", product_id=sku, ean=gtin,
                 title=f"Чай Тест, {taste}, {size} г", brand="Тест", category="Чай", size_value=Decimal(size),
                 size_unit="g", sale_kind="packaged", explicit_package=True, regular_price=True,
                 url=f"https://example.org/{sku}", stock="in_stock", price=Decimal(price), seen_at=now)


async def enable(api, flag):
    revision = (await request(api, "GET", "/api/settings"))["policy"]["revision"]
    await request(api, "POST", "/api/settings", json={"policy": {
        "schema_version": 1, "revision": revision, "values": {"package_history_enabled": flag},
    }})


@pytest_asyncio.fixture
async def history_panel(open_client, postgres_dsn, clock):
    transport = Catalogue().transport
    api = await open_client(postgres_dsn, transport=transport, scan_times=("00:01",), panel_port=0)
    await expect_database(api, "ok")
    await enable(api, True)
    db = api.app[DATABASE]
    old = offer(clock.now() - timedelta(days=2))
    new = offer(clock.now(), size=450, gtin=SMALL, sku="tea-new")
    for item in (old, new, replace(old, store_id=OTHER), replace(new, store_id=OTHER, price=Decimal(45))):
        await db.record_observation(item, item.seen_at)
    await request(api, "POST", "/api/watchlist", json={"kind": "product", "product_key": old.product_key})
    async with TestClient(TestServer(create_panel(api.app[LOGIN_MANAGER], api.app[ACCOUNTS], db,
                                                  allowed_peer="127.0.0.1"))) as panel:
        yield api, panel, old, new, transport


async def test_package_decision_uses_local_scoped_positive_observations(history_panel):
    api, panel, old, new, transport = history_panel
    scope = {"product_key": old.product_key, "scope_id": METRO}
    watches = await request(api, "GET", "/api/watchlist")
    prior_requests = len(transport.requests)
    listing = await request(panel, "GET", PATH)
    watched, = listing["watches"]
    assert watched["product_key"] == old.product_key
    assert {store["id"] for store in watched["scopes"]} == {METRO, OTHER}
    assert (await request(panel, "GET", f"{PATH}/history", params={**scope, "scope_id": "elsewhere"}, status=404)) == {
        "error": "package_scope_not_found",
    }

    async def history(**other):
        return await request(panel, "GET", f"{PATH}/history", params={**scope, **other})

    async def decide(pair, decision, status=204, **other):
        data = {**scope, **{field: pair[field] for field in ("evidence", "before_gtin", "after_gtin")},
                "decision": decision, **other}
        return await request(panel, "POST", f"{PATH}/decision", json=data, status=status)

    data = await history()
    pair, = data["candidates"]
    assert {row["product_key"] for row in data["versions"]} == {old.product_key, new.product_key}
    assert (pair["before_gtin"], pair["after_gtin"], pair["size_change"], pair["gap_days"]) == (LARGE, SMALL, -10, 1)
    assert pair["regular"] == {"before_day": old.seen_at.date().isoformat(), "after_day": new.seen_at.date().isoformat(),
                               "before_price": 50, "after_price": 50, "before_unit_price": 100, "after_unit_price": 111.11,
                               "unit": "kg", "pack_change": 0, "unit_change": 11.1}
    assert (await decide(pair, "confirmed", 400, unexpected=True))["error"] == "invalid_package_decision"
    await decide(pair, "confirmed")
    assert (await history())["candidates"][0]["decision"] == "confirmed"

    await enable(api, False)
    assert await request(panel, "GET", PATH) == {"enabled": False, "watches": []}
    async with panel.get(f"{PATH}/history", params=scope) as response:
        assert response.status == 403 and response.headers["Cache-Control"] == "no-store"
    await decide(pair, "rejected", 403)
    await enable(api, True)
    assert (await history())["candidates"][0]["decision"] == "confirmed"

    other, = (await history(scope_id=OTHER))["candidates"]
    assert other["decision"] is None and other["regular"]["unit_change"] == 0
    db = api.app[DATABASE]
    conflict = replace(offer(new.seen_at, size=400, gtin=SMALL, sku="alias", taste="Інша назва"),
                       store_id=OTHER, brand=None)
    await db.record_observation(conflict, conflict.seen_at)
    inconsistent = await history(scope_id=OTHER)
    assert inconsistent["candidates"] == []
    assert {row["product_key"] for row in inconsistent["versions"] if row["inconsistent"]} == {
        new.product_key, conflict.product_key,
    }
    await decide(pair, "rejected")
    await db.record_observation(new, new.seen_at + timedelta(minutes=1))
    assert (await history())["candidates"] == []
    overlapping = replace(old, seen_at=new.seen_at)
    await db.record_observation(overlapping, overlapping.seen_at)
    alternatives = await history()
    alternate, = alternatives["alternatives"]
    assert alternate["larger"]["day"] == alternate["smaller"]["day"] == new.seen_at.date().isoformat()
    assert alternatives["candidates"] == []
    assert (await decide(pair, "confirmed", 409))["error"] == "package_evidence_changed"
    assert len(transport.requests) == prior_requests
    assert await request(api, "GET", "/api/watchlist") == watches


def test_package_versions_disagree_or_lack_reliable_facts(clock):
    new = offer(clock.now(), size=450, gtin=SMALL)
    old = offer(clock.now() - timedelta(days=2))

    def view(first, second, *, mcp=False):
        rows = [{"product_key": item.product_key, "day": item.seen_at.date(), "price": item.price,
                 "package": observation_package(item, from_mcp=mcp and item is second)} for item in (first, second)]
        return package_view(first.product_key, rows, {})

    for bad in (replace(new, ean=None), replace(new, ean="4820000000020"), replace(new, explicit_package=False),
                replace(new, title="Чай Тест, Малина, 450 г"), replace(new, title="Чай Тест, Лимон, 450 г, у бляшанці"),
                replace(new, stock="out_of_stock"), replace(new, brand=None)):
        assert view(old, bad)["candidates"] == []
    assert view(old, new, mcp=True)["candidates"] == []
    assert view(replace(old, title="Йогурт Тест, 3% жиру, 500 г"),
                replace(new, title="Йогурт Тест, 1% жиру, 450 г"))["candidates"] == []
    inconsistent = view(old, replace(new, ean=LARGE))
    assert inconsistent["candidates"] == []
    assert all(version["inconsistent"] for version in inconsistent["versions"])

    reused = view(old, replace(new, old_price=Decimal(54)))
    assert {version["gtin"] for version in reused["versions"]} == {LARGE, SMALL}
    assert "regular" not in reused["candidates"][0]
    unknown = view(old, replace(new, ean=None))
    assert {version["gtin"] for version in unknown["versions"]} == {LARGE, None}


@pytest.mark.browser
async def test_package_panel_keyboard_review_and_live_disable(history_panel, abkit_host, tmp_path):
    api, panel, old, new, _ = history_panel
    async with asyncio.timeout(16):
        host = await AbHost.start(abkit_host, tmp_path / "package-browser")
        try:
            block = (await host.call("open", url=str(panel.make_url("/").with_fragment("packages"))))["block"]

            async def evaluate(js):
                return (await host.call("eval", block=block, function=f"() => {js}", world="page")).get("value")

            async def until(condition, *, opening=False):
                while True:
                    try:
                        if await evaluate(condition):
                            return
                    except BrowserCallError as exc:
                        if not opening or "the page navigated away" not in str(exc):
                            raise
                    await asyncio.sleep(0.03)

            await until(f"!!document.querySelector('#package-scope option[value=\"{METRO}\"]')", opening=True)
            await evaluate(f"""(() => {{
                const select = document.querySelector('#package-scope');
                select.value = '{METRO}';
                select.dispatchEvent(new Event('change', {{bubbles: true}}));
            }})()""")
            await until("document.querySelector('#package-content')?.innerText.includes('Можливий перехід')")
            assert await evaluate("document.querySelector('#package-watch').value") == old.product_key
            assert await evaluate("!document.querySelector('#package-section').hidden")

            async def activate_first_decision():
                await evaluate("document.querySelector('#package-content button').focus()")
                await host.call("input", block=block, live=True, events=[
                    {"type": "key", "action": action, "key": "Enter", "code": "Enter", "mods": []}
                    for action in ("down", "up")
                ])

            await activate_first_decision()
            await until("document.querySelector('#package-content').innerText.includes('Перехід підтверджено користувачем')")
            rendered = await evaluate("document.querySelector('#package-content').innerText")
            assert all(value in rendered for value in (
                LARGE, SMALL, new.seen_at.date().isoformat(), "111,11", "Публічне спостереження",
            ))
            await activate_first_decision()
            await until("document.querySelector('#package-status').textContent === 'Пару відхилено.'")
            assert not await evaluate("document.querySelector('#package-content').innerText.includes('Можливий перехід')")
            await enable(api, False)
            await until("document.querySelector('#package-status').textContent.includes('вимкнено')")
            assert LARGE not in await evaluate("document.querySelector('#package-content').innerText")
        finally:
            await host.close()
