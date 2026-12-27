import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from yarl import URL

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.registry import create_registry
from price_radar.app.providers.base import ProviderError, Store

from test_providers import replay_json, run_with_clock
from test_storage import health
from test_store_discovery import CENTER, FakeBrowser, body, drive, open_ready

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/eva"
API = "https://api.eva.ua/v1/ua/api"
PRODUCT = f"{API}/products/1354171"
CITY_REF = "e718a680-4b33-11e4-ab6d-005056801329"
SHIPPING = f"{PRODUCT}/shipping-info/{CITY_REF}?qty=1"
HOME = CENTER["latitude"], CENTER["longitude"]
STORE = Store("eva", "eva-329", "EVA 329", "Хрещатик, 20-22", 50.449577, 30.522922, "Київ", "online_pickup")


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def locations():
    return {("GET", str(URL(f"{API}/checkout/settlements/Київ"))): replay_json(200, fixture("settlements")),
            ("GET", f"{API}/stockists/{CITY_REF}"): replay_json(200, fixture("stockists"))}


def search(query, limit, project_id="10779"):
    return "GET", str(URL("https://search.eva.ua/").with_query(
        id=project_id, query=query, lang="uk", limit=limit, fields="id", categories="0"))


def provider(clock, responses, *, browser=None):
    transport = ReplayTransport(responses)
    http = HttpClient(transport, clock, MemoryPauseStore(), browser=browser)
    return create_registry(http, clock)["eva"].provider, transport


async def test_eva_city_override_refreshes_catalog_before_ttl(open_client, postgres_dsn, clock):
    other_city = ("GET", str(URL(f"{API}/checkout/settlements/Дніпро")))
    transport = ReplayTransport({**locations(), other_city: replay_json(200, {"statusCode": 200, "data": []})})
    client = await open_ready(open_client, postgres_dsn, transport)
    initial = await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["eva"]}))
    assert initial["stores"][0]["store_id"] == STORE.store_id
    changed = await drive(clock, body(client, "POST", "/api/settings", json={"city_override": "Дніпро"}))
    assert changed["stores"] == [] and changed["missing"] == ["eva"]
    assert (await body(client, "GET", "/api/stores?chain=eva&all=true"))["stores"] == []
    restored = await drive(clock, body(client, "POST", "/api/settings", json={"city_override": None}))
    assert restored == initial


async def test_eva_store_offer_and_shipping_contract(clock):
    responses = {**locations(), search("шампунь", 1): replay_json(200, fixture("search")),
                 ("GET", PRODUCT): replay_json(200, fixture("product")),
                 ("GET", SHIPPING): replay_json(200, fixture("shipping"))}
    eva, transport = provider(clock, responses)
    stores = await run_with_clock(eva.stores(HOME, "Київ"), clock)
    closest = next(store for store in stores if store.store_id == STORE.store_id)
    assert (closest.city, closest.name, closest.lat, closest.lon, closest.pickup_mode) == (
        "Київ", "EVA 329", 50.449577, 30.522922, "online_pickup")
    assert closest.address == "ВУЛ. ХРЕЩАТИК, БУД. 20-22 П/П-С-2"
    offer, = await run_with_clock(eva.search(closest, "шампунь", 1), clock)
    assert (offer.product_key, offer.store_id, offer.price_scope, offer.scope_id) == (
        "eva:1354171", STORE.store_id, "chain", "*")
    assert (offer.price, offer.old_price, offer.size_value, offer.size_unit, offer.unit_price) == (
        Decimal("247"), Decimal("330"), Decimal("200"), "ml", Decimal("1235"))
    assert (offer.stock, offer.stock_qty, offer.ean) == ("in_stock", Decimal("1293"), None)
    assert (offer.sale_kind, offer.pack_count) == ("packaged", None)
    assert offer.url == "https://eva.ua/ua/pr1354171/"
    assert offer.image == "https://pwa-api.eva.ua/img/300/300/resize/1/0/1050069_1_1791195629.jpg"
    assert "NYHAIR7" in offer.conditional_offer
    assert await eva.availability(closest, [offer]) == {offer.product_key: "in_stock"}
    terms = await run_with_clock(eva.pickup_terms(closest, offer.product_id), clock)
    assert (terms.fee, terms.free_from) == (Decimal("69"), Decimal("499"))
    shipping = fixture("shipping")
    shipping["data"]["shipping_methods"][0]["min_price"] = 79
    responses[("GET", SHIPPING)] = replay_json(200, shipping)
    assert await eva.pickup_terms(closest, offer.product_id) == terms
    clock.advance(timedelta(days=1))
    updated = await run_with_clock(eva.pickup_terms(closest, offer.product_id), clock)
    assert updated.fee == Decimal("79")
    for (_, url), headers in zip(transport.requests, transport.request_headers, strict=True):
        if url.startswith(API):
            assert headers["Origin"] == "https://eva.ua"
            assert headers["Referer"] == "https://eva.ua/"


async def test_eva_switching_pickup_points_keeps_online_offer_scope(clock):
    eva, _ = provider(clock, {**locations(),
                              ("GET", PRODUCT): replay_json(200, fixture("product")),
                              ("GET", SHIPPING): replay_json(200, fixture("shipping"))})
    stores = await run_with_clock(eva.stores(HOME, "Київ"), clock)
    stores_by_id = {store.store_id: store for store in stores}
    for store_id in ("eva-329", "eva-305a"):
        store = stores_by_id[store_id]
        offer = await run_with_clock(eva.fetch_offer(store, "1354171"), clock)
        assert offer is not None
        assert (offer.store_id, offer.pickup_mode, offer.price_scope, offer.scope_id) == (
            store_id, "online_pickup", "chain", "*")
        assert (offer.price, offer.stock, offer.stock_qty) == (Decimal("247"), "in_stock", Decimal("1293"))

        terms = await run_with_clock(eva.pickup_terms(store, offer.product_id), clock)
        assert terms is not None
        assert (terms.fee, terms.free_from) == (Decimal("69"), Decimal("499"))


async def test_eva_stock_and_empty_responses_are_not_format_errors(clock):
    product = fixture("product")
    row = product["data"]["product"]
    row.update(name="Шампунь", price=247, image=None, coupon=None, stock={"is_in_stock": True, "qty": 2})
    missing_query = "price-radar-fixture-nonexistent-22874313"
    responses = {("GET", PRODUCT): replay_json(200, product),
                 search(missing_query, 2): replay_json(200, {"query": missing_query, "total": 0,
                                                            "results": {"items": [], "categories": []}})}
    eva, _ = provider(clock, responses)
    offer = await eva.fetch_offer(STORE, "1354171")
    assert (offer.stock, offer.stock_qty, offer.size_value) == ("running_out", Decimal("2"), Decimal("200"))
    assert (offer.old_price, offer.image, offer.conditional_offer) == (None, None, None)
    assert await eva.search(STORE, missing_query, 2) == []
    row["stock"] = {"is_in_stock": False, "qty": 0}
    responses[("GET", PRODUCT)] = replay_json(200, product)
    assert (await run_with_clock(eva.fetch_offer(STORE, "1354171"), clock)).stock == "out_of_stock"
    responses[("GET", PRODUCT)] = replay_json(404, {})
    assert await run_with_clock(eva.fetch_offer(STORE, "1354171"), clock) is None
    responses[("GET", PRODUCT)] = replay_json(200, {"statusCode": 200, "data": {}})
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(eva.fetch_offer(STORE, "1354171"), clock)


async def test_eva_refreshes_rejected_search_id_from_public_config(clock):
    stale, fresh = search("шампунь", 1), search("шампунь", 1, "10780")
    config = (FIXTURES / "search-config.html").read_bytes().replace(b'projectId:"10779"', b'projectId:"10780"')
    page = "GET", "https://eva.ua/ua/"
    eva, transport = provider(clock, {
        stale: HttpResponse(404, b"404", {}), page: HttpResponse(200, config, {}),
        fresh: replay_json(200, fixture("search")), ("GET", PRODUCT): replay_json(200, fixture("product")),
    })
    for _ in range(2):
        offer, = await run_with_clock(eva.search(STORE, "шампунь", 1), clock)
        assert offer.product_key == "eva:1354171"
    assert transport.requests.count(page) == 1
    assert transport.requests.count(stale) == 1


@pytest.mark.parametrize("response", [HttpResponse(403, b"", {"cf-mitigated": "challenge"}),
                                      HttpResponse(418, b"", {})], ids=["403", "418"])
async def test_eva_search_and_health_respect_api_pause(open_client, postgres_dsn, clock, response):
    responses = {**locations(), search("шампунь", 20): replay_json(200, fixture("search")),
                 ("GET", PRODUCT): replay_json(200, fixture("product"))}
    browser = FakeBrowser({})
    transport = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, transport, browser=browser)
    assert {"id": "eva", "name": "EVA"} in await body(client, "GET", "/api/chains")
    settings = await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["eva"]}))
    assert settings["stores"][0]["pickup_mode"] == "online_pickup"
    route = "/api/search?q=шампунь&chain=eva"
    result = await drive(clock, body(client, "GET", route))
    offer, = result["offers"]
    assert (offer["price"], offer["price_scope"], offer["pickup_mode"]) == (247, "chain", "online_pickup")
    responses[("GET", PRODUCT)] = response
    failed = await drive(clock, body(client, "GET", route))
    assert failed["offers"] == []
    error = failed["errors"]["eva"]
    state = await health(client)
    assert error["kind"] == "paused" and state["providers"]["eva"] == error
    assert state["host_pauses"]["api.eva.ua"]["until"] == error["until"]
    assert "api.eva.ua" not in state["hosts"] and not browser.requests
    await drive(clock, body(client, "GET", route))
    assert transport.requests.count(("GET", PRODUCT)) == 2
