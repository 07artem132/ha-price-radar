import asyncio
import json
from datetime import datetime, timedelta

import pytest

from price_radar.app.http import ChallengeNotPassed, HttpResponse, ReplayTransport
from price_radar.app.providers.zakaz import ZAKAZ_CHAINS

from test_providers import FIXTURES, ROOT, replay_json
from test_storage import expect_database, health

CENTER = {"latitude": 50.4501, "longitude": 30.5234}
CATALOG = ("GET", ROOT)
CHAIN = "megamarket"
LOCAL = "482676003"


async def body(client, method, path, *, status=200, **kwargs):
    async with client.request(method, path, **kwargs) as response:
        assert response.status == status, await response.text()
        return await response.json()


@pytest.fixture
def catalog():
    return json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))


async def open_ready(open_client, dsn, transport, **kwargs):
    client = await open_client(dsn, transport=transport, **kwargs)
    await expect_database(client, "ok")
    return client


class FakeBrowser(ReplayTransport):
    """Браузерний транспорт без рушія: S1 перевіряє лише рішення HttpClient і стан у БД."""

    class engine:
        @staticmethod
        def as_dict():
            return {"state": "ready"}


async def drive(clock, awaitable):
    task = asyncio.ensure_future(awaitable)
    while not task.done():
        await asyncio.sleep(0.01)
        clock.advance(timedelta(milliseconds=250))
    return await task


CF_CHALLENGE = HttpResponse(403, b"<title>Just a moment...</title>", {"cf-mitigated": "challenge"})


async def test_discovery_cache_manual_selection_and_restart(open_client, postgres_dsn, clock, catalog):
    client = await open_ready(open_client, postgres_dsn, ReplayTransport({CATALOG: replay_json(200, catalog)}))
    assert CHAIN in {chain["id"] for chain in await body(client, "GET", "/api/chains")}
    result = await body(client, "POST", "/api/settings", json={**CENTER, "chains": [CHAIN, "novus"]})
    assert result["city"] == "Київ"
    assert result["missing"] == ["novus"]
    store, = result["stores"]
    assert store["store_id"] == LOCAL
    assert store["distance_km"] == pytest.approx(2.13, abs=0.03)
    assert not store["manual"]
    chosen = await body(client, "GET", "/api/stores")
    golden = json.loads((FIXTURES.parents[1] / "api/stores.json").read_text(encoding="utf-8"))
    assert chosen == result == golden

    await client.close()
    replay = ReplayTransport({})
    client = await open_ready(open_client, postgres_dsn, replay)
    clock.advance(timedelta(hours=23, minutes=59))
    assert await body(client, "GET", "/api/stores") == chosen
    all_stores = await body(client, "GET", f"/api/stores?chain={CHAIN}&all=true")
    other = next(store for store in all_stores["stores"] if store["distance_km"] > 5)
    result = await body(client, "POST", "/api/settings", json={
        "city_override": "Дніпро", "store_overrides": {CHAIN: other["store_id"]},
    })
    assert result["city"] == "Дніпро"
    manual, = result["stores"]
    assert manual["store_id"] == other["store_id"] and manual["manual"]
    await client.close()
    client = await open_ready(open_client, postgres_dsn, replay)
    assert (await body(client, "GET", "/api/stores"))["stores"] == [manual]
    adjusted = await body(client, "POST", "/api/settings", json={"radius_km": 6})
    assert adjusted["stores"][0] == manual
    invalid = await body(client, "POST", "/api/settings", status=400, json={"min_real_discount": 101})
    assert invalid == {"error": "invalid_min_real_discount"}
    persisted = await body(client, "POST", "/api/settings", json={"min_real_discount": 21})
    assert persisted == adjusted
    await body(client, "POST", "/api/settings", status=400, json={"store_overrides": {CHAIN: "missing"}})
    assert (await body(client, "GET", "/api/stores"))["stores"] == adjusted["stores"]
    restored = await body(client, "POST", "/api/settings", json={"store_overrides": {}, "city_override": None})
    assert restored["city"] == "Київ"
    assert restored["stores"][0] == store

    wider = await body(client, "POST", "/api/settings", json={"radius_km": 10, "chains": ["metro"]})
    metro, = wider["stores"]
    assert metro["store_id"] == "48215633"
    assert metro["distance_km"] == pytest.approx(9.809, abs=0.001)
    assert wider["missing"] == []
    assert replay.requests == []


async def test_chain_radius_override_persists_and_clears_without_changing_other_chains(
    open_client, postgres_dsn, catalog,
):
    replay = ReplayTransport({CATALOG: replay_json(200, catalog)})
    client = await open_ready(open_client, postgres_dsn, replay)
    baseline = await body(client, "POST", "/api/settings", json={**CENTER, "chains": ["metro", "novus", CHAIN]})
    assert set(baseline["missing"]) == {"metro", "novus"}
    nearby, = baseline["stores"]

    wider = await body(client, "POST", "/api/settings", json={"radius_overrides": {"metro": 10}})
    assert wider["missing"] == ["novus"]
    metro, = [store for store in wider["stores"] if store["chain"] == "metro"]
    assert metro["store_id"] == "48215633" and 5 < metro["distance_km"] <= 10
    assert not metro["manual"]
    assert nearby in wider["stores"]
    for invalid in ({"unknown": 10}, {"metro": 51}, {"metro": True}, {"metro": None}, []):
        response = await body(client, "POST", "/api/settings", status=400, json={"radius_overrides": invalid})
        assert response == {"error": "invalid_radius_overrides"}

    await client.close()
    client = await open_ready(open_client, postgres_dsn, ReplayTransport({}))
    assert (await body(client, "GET", "/api/stores?chain=metro"))["stores"] == [metro]
    cleared = await body(client, "POST", "/api/settings", json={"radius_overrides": {}})
    assert cleared == baseline
    all_stores = await body(client, "GET", "/api/stores?chain=metro&all=true")
    assert metro in all_stores["stores"]
    pinned = await body(client, "POST", "/api/settings", json={"store_overrides": {"metro": metro["store_id"]}})
    assert {**metro, "manual": True} in pinned["stores"]

    # Зміна радіуса вимкненої мережі не залишає застарілий автоматичний вибір.
    await body(client, "POST", "/api/settings", json={"store_overrides": {}, "radius_overrides": {"metro": 10}})
    await body(client, "POST", "/api/settings", json={"chains": ["novus", CHAIN]})
    await body(client, "POST", "/api/settings", json={"radius_overrides": {}})
    assert await body(client, "POST", "/api/settings", json={"chains": ["metro", "novus", CHAIN]}) == baseline


async def test_failed_refresh_does_not_drop_selection_and_success_can_replace_it(
    open_client, postgres_dsn, clock, catalog,
):
    responses = {CATALOG: replay_json(200, catalog)}
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(responses))
    original = await body(client, "POST", "/api/settings", json={**CENTER, "chains": list(ZAKAZ_CHAINS)})
    assert {"novus", "metro"} <= set(original["missing"])
    assert {"auchan", CHAIN} <= {store["chain"] for store in original["stores"]}

    # Новий ближчий магазин не скидає чинний вибір після оновлення каталогу.
    nearby = {
        "id": "synthetic-new", "name": "Тестовий магазин", "retail_chain": CHAIN,
        "address": {"city": "Київ", "street": "Тестова", "coords": {"lat": 50.4502, "lng": 30.5235}},
    }
    clock.advance(timedelta(hours=24))
    responses[CATALOG] = replay_json(200, [nearby, *catalog])
    assert await body(client, "GET", "/api/stores") == original

    # Пошкоджений запис не означає, що магазин зник із переліку.
    clock.advance(timedelta(hours=24))
    responses[CATALOG] = replay_json(200, [{**nearby, "address": {}}, *catalog])
    assert await body(client, "GET", "/api/stores") == original
    assert (await health(client))["providers"][CHAIN] == {"kind": "format_changed"}

    clock.advance(timedelta(seconds=1))
    responses[CATALOG] = replay_json(429, {})
    assert (await body(client, "GET", "/api/stores"))["stores"] == original["stores"]
    assert (await health(client))["providers"][CHAIN]["kind"] == "paused"
    clock.advance(timedelta(hours=1))
    responses[CATALOG] = replay_json(200, [row for row in catalog if row["id"] != LOCAL])
    result = await body(client, "GET", "/api/stores")
    assert next(store for store in result["stores"] if store["chain"] == CHAIN)["store_id"] == "48267601"
    assert CHAIN not in result["missing"]
    assert (await health(client))["host_pauses"] == {}


async def test_challenge_host_uses_browser_for_24_hours_across_restart(open_client, postgres_dsn, clock, catalog):
    host = "stores-api.zakaz.ua"
    plain = ReplayTransport({CATALOG: CF_CHALLENGE})
    # Перша відповідь через рушій — збій сервера, тож каталог не кешується й наступний запит знову піде в мережу.
    responses = {CATALOG: replay_json(500, {})}
    browser = FakeBrowser(responses)
    client = await open_ready(open_client, postgres_dsn, plain, browser=browser)
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": [CHAIN]}))
    current = await health(client)
    until = datetime.fromisoformat(current["hosts"][host].pop("until"))
    assert current["hosts"][host] == {"transport": "browser"}
    assert timedelta(hours=23, minutes=59) < until - clock.now() <= timedelta(hours=24)
    assert current["browser"] == {"state": "ready"}
    assert len(plain.requests) == 1

    await client.close()
    responses[CATALOG] = replay_json(200, catalog)
    client = await open_ready(open_client, postgres_dsn, plain, browser=browser)
    clock.advance(timedelta(hours=1))
    result = await drive(clock, body(client, "GET", "/api/stores"))
    assert result["stores"][0]["store_id"] == LOCAL
    assert len(plain.requests) == 1

    clock.advance(timedelta(hours=24))
    browser.requests.clear()
    await drive(clock, body(client, "GET", "/api/stores"))
    assert (len(plain.requests), browser.requests) == (2, [CATALOG])


async def test_captcha_in_browser_blocks_provider_and_pauses_host(open_client, postgres_dsn, clock):
    plain = ReplayTransport({CATALOG: CF_CHALLENGE})
    browser = FakeBrowser({CATALOG: ChallengeNotPassed(ROOT)})
    client = await open_ready(open_client, postgres_dsn, plain, browser=browser)
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["metro"]}))
    current = await health(client)
    pause = current["host_pauses"]["stores-api.zakaz.ua"]
    assert current["providers"]["metro"] == {"kind": "blocked", "until": pause["until"]}
    assert pause["step"] == 0


async def test_host_pause_survives_restart_and_resets_after_success(open_client, postgres_dsn, clock):
    responses = {CATALOG: HttpResponse(503, b"", {"cf-mitigated": "challenge"})}
    transport = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, transport)
    host = "stores-api.zakaz.ua"
    for hours in (1, 2, 4, 6, 6):
        start = clock.now()
        await body(client, "POST", "/api/settings", json={**CENTER, "chains": ["metro"]})
        until = (start + timedelta(hours=hours)).isoformat()
        current = await health(client)
        assert current["host_pauses"][host]["until"] == until
        assert current["providers"]["metro"] == {"kind": "paused", "until": until}
        await client.close()
        transport.requests.clear()
        client = await open_ready(open_client, postgres_dsn, transport)
        await body(client, "GET", "/api/stores")
        assert transport.requests == []
        responses[CATALOG] = replay_json(403, {})
        clock.advance(timedelta(hours=hours))

    responses[CATALOG] = replay_json(200, [])
    await body(client, "GET", "/api/stores")
    assert (await health(client))["host_pauses"] == {}
    clock.advance(timedelta(hours=24))
    responses[CATALOG] = replay_json(429, {})
    await body(client, "GET", "/api/stores")
    assert (await health(client))["host_pauses"][host]["until"] == (clock.now() + timedelta(hours=1)).isoformat()
