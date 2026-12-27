import json
import re
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

import pytest

from price_radar.app.analysis import evaluate
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.registry import create_registry
from price_radar.app.providers.base import Offer, ProviderError

from test_price_collection import scan, wait_for_scan
from test_providers import run_with_clock
from test_store_discovery import CENTER, body, drive, open_ready

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/avrora"
PRODUCT = "20907"
KEY = "avrora:20907"
LOCAL, OTHER, FAR = "2771", "2253", "3371"


def route(dispatch, **params):
    return "GET", "https://avrora.ua/index.php?" + urlencode({"dispatch": dispatch, **params})


CITIES = route("rescarriers.get_city_list", q="Київ", is_ajax=1)
STORES = route("rescarriers.get_stores", city_id=9825, is_ajax=1, page_size=250)
DETAIL = route("products.view", product_id=PRODUCT)
CANONICAL = ("GET", "https://avrora.ua/konservi-hapay-kasha-grechana-z-kurkoyu-ovochami-doy-pak-350-g/")
STOCK = route("products.popup_get_item_in_shops", product_code=106420, city_id=9825)
SEARCH = ("GET", "https://avrora.ua/index.php?dispatch=products.search&"
          "subcats=Y&status=A&pshort=Y&pfull=Y&pname=Y&pkeywords=Y&pcode_from_q=Y&search_performed=Y&"
          "items_per_page=48&" + urlencode({"q": "гречана"}))


def fixture(name):
    return (FIXTURES / name).read_text(encoding="utf-8")


def response(text):
    return HttpResponse(200, text.encode(), {})


def catalog():
    return {CITIES: response(fixture("cities.json")), STORES: response(fixture("stores.json")),
            SEARCH: response(fixture("search.html"))}


async def test_card_and_daily_availability_use_separate_requests(clock):
    responses = catalog()
    replay = ReplayTransport(responses)
    provider = create_registry(HttpClient(replay, clock, MemoryPauseStore()), clock)["avrora"].provider

    async def run(operation):
        return await run_with_clock(operation, clock)

    stores = await run(provider.stores(tuple(CENTER.values()), "Київ"))
    by_id = {store.store_id: store for store in stores}
    # The listing has the same priced SKU even where the stock response says it is absent.
    for store in (OTHER, FAR):
        listed, = await run(provider.search(by_id[store], "гречана", 20))
        assert (listed.product_key, listed.store_id, listed.scope_id) == (KEY, store, "*")
        assert (listed.price, listed.stock) == (64, "unknown")

    promo = fixture("search.html").replace(
        '<div class="product-label--wrap"></div>', '<div class="product-label--wrap">від 2 шт</div>',
    ).replace('>64</span>', '>46</span><span id="sec_list_price_20907">56</span>')
    responses[SEARCH] = response(promo)
    offer, = await run(provider.search(by_id[LOCAL], "гречана", 20))
    assert (offer.product_key, offer.store_id, offer.scope_id) == (KEY, LOCAL, "*")
    assert (offer.price, offer.old_price, offer.conditional_offer) == (46, 56, "від 2 шт")
    assert offer.public_quantity.text == "від 2 шт" and offer.public_quantity.terms == ()
    assert offer.stock == "unknown"
    assert (offer.sale_kind, offer.size_value, offer.size_unit, offer.pack_count) == ("packaged", 350, "g", None)
    assert offer.url.endswith("/konservi-hapay-kasha-grechana-z-kurkoyu-ovochami-doy-pak-350-g/")
    assert offer.image == "https://images.avrora.ua/images/thumbnails/250/250/detailed/96/106420_001.jpg"
    assert replay.requests == [CITIES, STORES, SEARCH, SEARCH, SEARCH]

    responses.update({DETAIL: HttpResponse(301, b"", {"location": CANONICAL[1]}),
                      CANONICAL: response(fixture("product.html")), STOCK: response(fixture("stock.html"))})
    for store, expected in ((LOCAL, "running_out"), (OTHER, "in_stock"), (FAR, "out_of_stock")):
        assert await run(provider.availability(by_id[store], [offer])) == {KEY: expected}
    assert replay.requests[-3:] == [DETAIL, CANONICAL, STOCK]

    responses[STOCK] = response(re.sub(r'<div class="shops-item" data-rs-shop-number="2771">.*?</span>\s*</div>',
                                      "", fixture("stock.html"), flags=re.DOTALL))
    clock.advance(timedelta(hours=24))
    assert await run(provider.availability(by_id[LOCAL], [offer])) == {KEY: "out_of_stock"}
    assert replay.requests.count(DETAIL) == 1
    assert replay.requests.count(STOCK) == 2

    responses[SEARCH] = response('<div class="not-found-search"><p>По вашому запиту нічого не знайдено. Уточніть ваш запит</p></div>')
    assert await run(provider.search(by_id[LOCAL], "гречана", 20)) == []
    responses[SEARCH] = response(fixture("search.html").replace('id="sec_discounted_price_20907"', 'id="changed"'))
    with pytest.raises(ProviderError, match="format_changed"):
        await run(provider.search(by_id[LOCAL], "гречана", 20))


async def test_store_switch_retains_chain_history(open_client, postgres_dsn, clock):
    responses = catalog()
    responses[DETAIL] = response(fixture("product.html"))
    replay = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    assert {"id": "avrora", "name": "Аврора"} in await body(client, "GET", "/api/chains")
    settings = await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["avrora"]}))
    assert [store["store_id"] for store in settings["stores"]] == [LOCAL]
    last = await wait_for_scan(client)
    result = await drive(clock, body(client, "GET", "/api/search", params={"q": "гречана", "chain": "avrora"}))
    assert [offer["product_key"] for offer in result["offers"]] == [KEY]
    await body(client, "POST", "/api/watchlist", json={"kind": "product", "product_key": KEY})
    last = await scan(client, clock, last)
    assert STOCK not in replay.requests

    async def availability(store, stock):
        result = await drive(clock, body(client, "POST", "/api/availability", json={"product_keys": [KEY]}))
        item, = result["items"]
        assert result["errors"] == {}
        assert (item["product_key"], item["chain"], item["store_id"]) == (KEY, "avrora", store)
        assert (item["stock"], item["stock_qty"]) == (stock, None)

    responses[STOCK] = response(fixture("stock.html"))
    await availability(LOCAL, "running_out")

    clock.advance(timedelta(days=1, seconds=1))
    responses[DETAIL] = response(fixture("product.html").replace('>64</span>', '>59</span>'))
    stores = json.loads(fixture("stores.json"))["objects"]
    responses[STORES] = response(json.dumps({"objects": [row for row in stores if row["id"] != LOCAL]}))
    settings = await drive(clock, body(client, "GET", "/api/stores"))
    assert [store["store_id"] for store in settings["stores"]] == [OTHER]
    await wait_for_scan(client, last, clock=clock)
    for store in (LOCAL, OTHER):
        history = await body(client, "GET", "/api/history", params={"product_key": KEY, "store_id": store})
        assert (history["price_scope"], history["scope_id"]) == ("chain", "*")
        assert [point["price"] for point in history["points"]] == [64, 59]
    await client.close()
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await availability(OTHER, "in_stock")


@pytest.mark.parametrize("avrora_is_cheaper", [False, True])
@pytest.mark.parametrize(("price", "peer_price", "flag"), [
    ("46.90", "46", "cheapest_nearby"), ("50", "49", "cheapest_nearby"),
    ("50", "48", "cheaper_elsewhere"), ("200", "198", "cheapest_nearby"),
])
def test_whole_hryvnia_compare_tolerance(clock, avrora_is_cheaper, price, peer_price, flag):
    offer = Offer("varus" if avrora_is_cheaper else "avrora", LOCAL, "chain", PRODUCT, "Гречка",
                  Decimal(price), "https://avrora.ua/", "in_stock", clock.now(),
                  unit_price=Decimal(price), unit_price_unit="kg")
    peer = replace(offer, chain="avrora" if avrora_is_cheaper else "varus", price=Decimal(peer_price),
                   unit_price=Decimal(peer_price))
    result = evaluate(offer, [], today=clock.now().date(), peers=[peer])
    assert flag in result.flags
