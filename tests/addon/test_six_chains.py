import re
from datetime import timedelta
from urllib.parse import urlencode

import pytest

from price_radar.app.http import HttpResponse, ReplayTransport

import test_atb as atb
import test_avrora as avrora
import test_eva as eva
import test_silpo as silpo
import test_varus as varus
from test_price_collection import Catalogue, METRO, fixture as zakaz_fixture, wait_for_scan
from test_providers import ROOT, replay_json
from test_store_discovery import CENTER, body, drive, health, open_ready

ATB_KEY = "atb:97606"
ATB_DETAIL = "GET", atb.search_url("97606")


async def watch(client, clock, key, query):
    found = await drive(clock, body(client, "GET", "/api/search", params={"chain": key.split(":")[0], "q": query}))
    assert key in {offer["product_key"] for offer in found["offers"]}
    await body(client, "POST", "/api/watchlist", json={"product_key": key})


async def rescan(client, clock, last):
    await body(client, "POST", "/api/scan")
    return await wait_for_scan(client, last, clock=clock)


async def test_six_selected_chains_compare_and_scan_despite_atb_pause(open_client, postgres_dsn, clock):
    _, _, responses, _ = atb.replay(clock)
    metro = Catalogue()
    branch = silpo.fixture("product")
    gtin = branch["barcodes"][0]
    # Та сама GTIN і контрфактична ціна показують порядок пропозицій на записаному форматі METRO.
    product = {**zakaz_fixture("product"), "ean": "0" + gtin, "title": branch["title"],
               "price": 8000, "weight": 1000, "discount": None, "in_stock": True, "available_for_cart": True}
    metro_detail = "GET", f"{ROOT}{METRO}/products/0{gtin}/"
 
    def avrora_search(query):
        return "GET", avrora.SEARCH[1].rsplit("q=", 1)[0] + urlencode({"q": query})

    def metro_search(query):
        return "GET", f"{ROOT}{METRO}/products/search/?{urlencode({'q': query})}"

    fuzzy = "молоко ічня"
    no_avrora_matches = avrora.response('<div class="not-found-search"></div>')
    responses.update({
        **avrora.catalog(), **eva.locations(), **silpo.catalog(), **metro.responses,
        avrora.DETAIL: avrora.response(avrora.fixture("product.html")),
        avrora_search(gtin): no_avrora_matches, avrora_search(fuzzy): no_avrora_matches,
        eva.search(gtin, 20): replay_json(200, {"results": {"items": []}}),
        varus.route(varus.SITE): varus.config(),
        varus.search_route(gtin): replay_json(200, {"results": []}),
        varus.catalog_route("tms_city", size=100, _source_include="id,name,lat,long"):
            replay_json(200, varus.document("cities")),
        varus.catalog_route("tms_shop", q="city_id:8", size=100,
                            _source_include="id,city_id,lat,long,delivery_methods.key,is_darkhub,short_name,address"):
            replay_json(200, varus.document("shops")),
        silpo.control(silpo.LOCAL): silpo.catalog_ready(silpo.LOCAL),
        silpo.search_route(silpo.LOCAL, gtin, 20): replay_json(200, {"items": [branch]}),
        silpo.detail_route(silpo.LOCAL, 994247): replay_json(200, branch),
        metro_search(gtin): replay_json(200, {"results": [product]}),
        metro_detail: replay_json(200, {"product": product}),
        eva.search(fuzzy, 20): replay_json(200, {"results": {"items": []}}),
        varus.search_route(fuzzy): replay_json(200, {"results": []}),
        silpo.search_route(silpo.LOCAL, fuzzy, 20): replay_json(200, {"items": []}),
        metro_search(fuzzy): replay_json(200, {"results": []}),
    })
    replay = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    expected = {"atb": "1292", "avrora": "2771", "eva": "eva-329", "metro": "48215633",
                "silpo": "1edb6b38-214b-66d6-a8e0-7f2fdd178564", "varus": "130723"}
    settings = {**CENTER, "radius_km": 10, "chains": list(expected)}
    await drive(clock, body(client, "POST", "/api/settings", json=settings))
    found = await body(client, "GET", "/api/stores")
    assert found["missing"] == []
    assert {store["chain"]: store["store_id"] for store in found["stores"]} == expected
    assert all(store["distance_km"] <= 10 for store in found["stores"])
    last = await wait_for_scan(client)

    compared = await drive(clock, body(client, "GET", "/api/compare", params={"q": gtin}))
    assert compared["errors"] == {}
    assert [(row["chain"], row["price"]) for row in compared["offers"]] == [("metro", 80), ("silpo", 164)]
    stocks = await drive(clock, body(client, "POST", "/api/availability",
                                    json={"product_keys": [row["product_key"] for row in compared["offers"]]}))
    assert stocks["errors"] == {}
    assert [(row["product_key"], row["chain"], row["store_id"], row["stock"], row["stock_qty"])
            for row in stocks["items"]] == [
        (f"metro:0{gtin}", "metro", METRO, "running_out", None),
        ("silpo:994247", "silpo", silpo.LOCAL, "out_of_stock", 0),
    ]
    for item, offer in zip(stocks["items"], compared["offers"], strict=True):
        assert all(item[key] == offer[key] for key in ("title", "url", "image"))
    # Ціна АТБ записана для 1262, тому для цього кроку вибираємо саме його.
    await drive(clock, body(client, "POST", "/api/settings", json={**settings, "store_overrides": {"atb": "1262"}}))
    await watch(client, clock, ATB_KEY, "молоко")
    await watch(client, clock, avrora.KEY, "гречана")
    responses[ATB_DETAIL] = HttpResponse(429, b"", {})
    await rescan(client, clock, last)
    status = await health(client)
    assert status["providers"]["atb"]["kind"] == "paused"
    assert status["providers"]["atb"]["until"] == status["host_pauses"]["www.atbmarket.com"]["until"]
    assert "avrora" not in status["providers"]
    history = await body(client, "GET", "/api/history", params={"product_key": avrora.KEY})
    assert [point["price"] for point in history["points"]] == [64]


@pytest.mark.parametrize("chain", ["atb", "avrora"])
async def test_scan_checks_unknown_stock_only_for_deals(open_client, postgres_dsn, clock, chain):
    if chain == "atb":
        _, _, responses, url = atb.replay(clock)
        key, query, detail, stock = ATB_KEY, "молоко", ATB_DETAIL, ("GET", url)
        regular = responses[detail]
        high = HttpResponse(200, regular.body.replace(b'value="69.50"', b'value="100.00"'), {})
        missing = HttpResponse(404, "Товар не знайдено".encode(), {})
        overrides, state, price = {"atb": "1262"}, "in_stock", 69.50
    else:
        responses = avrora.catalog()
        key, query, detail, stock = avrora.KEY, "гречана", avrora.DETAIL, avrora.STOCK
        regular = avrora.response(avrora.fixture("product.html"))
        high = avrora.response(avrora.fixture("product.html").replace(">64</span>", ">100</span>"))
        responses[stock] = avrora.response(avrora.fixture("stock.html"))
        missing = avrora.response(re.sub(r'<div class="shops-item" data-rs-shop-number="2771">.*?</span>\s*</div>',
                                         "", avrora.fixture("stock.html"), flags=re.DOTALL))
        overrides, state, price = {}, "running_out", 64
    # Висока ціна — контрфактична база для порівняння із записаною ціною.
    responses[detail] = high
    replay = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": [chain],
                                                                     "store_overrides": overrides}))
    last = await wait_for_scan(client)
    await watch(client, clock, key, query)
    last = await rescan(client, clock, last)
    for _ in range(13):
        clock.advance(timedelta(days=1))
        last = await rescan(client, clock, last)
    assert stock not in replay.requests
    assert not (await body(client, "GET", "/api/deals"))["deals"]

    responses[detail] = regular
    clock.advance(timedelta(days=1))
    last = await rescan(client, clock, last)
    deal, = (await body(client, "GET", "/api/deals"))["deals"]
    assert (deal["offer"]["product_key"], deal["offer"]["stock"], deal["evaluation"]["verdict"]) == (key, state, "great")

    responses[stock] = missing
    clock.advance(timedelta(days=1, minutes=1))
    await rescan(client, clock, last)
    assert not (await body(client, "GET", "/api/deals"))["deals"]
    history = await body(client, "GET", "/api/history", params={"product_key": key})
    assert [point["price"] for point in history["points"]] == [100] * 14 + [price, price]


async def test_availability_keeps_price_history_and_reports_partial_failure(open_client, postgres_dsn, clock):
    _, _, responses, stock_url = atb.replay(clock)
    responses.update({**avrora.catalog(), avrora.DETAIL: avrora.response(avrora.fixture("product.html")),
                      avrora.STOCK: avrora.response(avrora.fixture("stock.html"))})
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(responses), scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["atb", "avrora"],
                                                                     "store_overrides": {"atb": "1262"}}))
    last = await wait_for_scan(client)
    await watch(client, clock, avrora.KEY, "гречана")
    await drive(clock, body(client, "GET", "/api/search", params={"chain": "atb", "q": "молоко"}))
    last = await rescan(client, clock, last)
    before = (await body(client, "GET", "/api/watchlist"))[0]["best"]
    assert (before["stock"], before["price"]) == ("unknown", 64)
    responses[avrora.DETAIL] = avrora.response(avrora.fixture("product.html").replace(">64</span>", ">59</span>"))
    responses[("GET", stock_url)] = HttpResponse(429, b"", {})
    endpoint = "/api/availability"
    invalid = await body(client, "POST", endpoint, json={"product_keys": [":97606"]}, status=400)
    assert invalid == {"error": "invalid_product_keys"}
    unknown = await body(client, "POST", endpoint, json={"product_keys": ["atb:99999"]}, status=404)
    assert unknown == {"error": "product_not_found"}
    result = await drive(clock, body(client, "POST", endpoint, json={"product_keys": [avrora.KEY, ATB_KEY, avrora.KEY]}))
    item, = result["items"]
    assert (item["product_key"], item["chain"], item["store_id"], item["stock"], item["stock_qty"]) == (
        avrora.KEY, "avrora", "2771", "running_out", None,
    )
    assert all(item[key] == before[key] for key in ("title", "url", "image"))
    assert result["errors"]["atb"]["kind"] == "paused"
    status = await health(client)
    assert status["providers"] == result["errors"]
    assert status["last_scan"] == last
    after = (await body(client, "GET", "/api/watchlist"))[0]["best"]
    assert (after["stock"], after["price"], after["last_seen"]) == ("running_out", 64, before["last_seen"])
    history = await body(client, "GET", "/api/history", params={"product_key": avrora.KEY})
    assert [point["price"] for point in history["points"]] == [64]
