import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from yarl import URL

from price_radar.app.clock import ManualClock
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import ProviderError, Store
from price_radar.app.providers.varus import VarusProvider
from test_providers import replay_json, run_with_clock
from test_store_discovery import CENTER, body, drive, open_ready

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/varus"
SITE = "https://varus.ua/"
CATALOG = SITE + "api/catalog/vue_storefront_catalog_2/"
MULTISEARCH = "https://api.multisearch.io/"
STORE = Store("varus", "130723", "Варус-525", "вул. Костянтинівська, 2А", 50.46494, 30.51541, "Київ")


def document(name):
    return json.loads((FIXTURES / f"{name}.json").read_bytes())


def config(key="redacted", site=12138):
    body = (FIXTURES / "config.html").read_bytes().replace(b"redacted", key.encode()).replace(b"12138", str(site).encode())
    return HttpResponse(200, body, {})


def route(url, **params):
    return "GET", str(URL(url).extend_query(params))


def catalog_route(index, **params):
    return route(f"{CATALOG}{index}/_search", **params)


def product_route(*ids):
    return catalog_route("product_v2", q=f"id:({' OR '.join(ids)})", size=len(ids),
                         _source_include="id,sku,name,url_path,brand_data.name,barCode,fv_image_timestamp,"
                                         "category.category_id,category.level,category.is_product_category,sqpp_data_130723")


def search_route(query="гречка", key="redacted", site=12138):
    return route(MULTISEARCH, query=query, id=site, key=key, fields="id", limit=40)


def provider_for(responses):
    # Опівночі 22 грудня в Києві ще 21 грудня за UTC.
    clock = ManualClock(datetime(2026, 12, 21, 22, 10, tzinfo=UTC))
    return VarusProvider(HttpClient(ReplayTransport(responses), clock, MemoryPauseStore()), clock), clock


@pytest.mark.parametrize("city, home", [("", (50.4501, 30.5234)), ("Київ", (48.468, 35.04))])
async def test_varus_city_pickup_and_darkhub(city, home):
    shops = document("shops")
    darkhub, excluded, _ = (hit["_source"] for hit in shops["hits"]["hits"])
    darkhub.update(lat=50.4501, long=30.5234, is_darkhub="1", delivery_methods=[{"key": "PICKUP"}])
    excluded.pop("delivery_methods")
    provider, clock = provider_for({
        catalog_route("tms_city", size=100, _source_include="id,name,lat,long"): replay_json(200, document("cities")),
        catalog_route("tms_shop", q="city_id:8", size=100,
                      _source_include="id,city_id,lat,long,delivery_methods.key,is_darkhub,short_name,address"):
            replay_json(200, shops),
    })
    store, = await run_with_clock(provider.stores(home, city), clock)
    assert (store.chain, store.store_id, store.address, store.city) == ("varus", "130723", STORE.address, "Київ")
    assert (store.lat, store.lon) == pytest.approx((STORE.lat, STORE.lon), abs=0.00001)


@pytest.mark.parametrize("coordinates", [{"lat": None, "long": "30.52"}, {"lat": "північ", "long": "30.52"}, {}])
async def test_varus_rejects_unknown_city_coordinates(coordinates):
    cities = document("cities")
    cities["hits"]["hits"].append({"_source": {"id": 100, "name": "Тестове місто", **coordinates}})
    provider, clock = provider_for({
        catalog_route("tms_city", size=100, _source_include="id,name,lat,long"): replay_json(200, cities),
    })
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.stores((CENTER["latitude"], CENTER["longitude"]), "Київ"), clock)


async def test_varus_search_uses_only_selected_shop_and_preserves_ranking():
    products = document("products")
    first, second, third = products["hits"]["hits"]
    first["_source"].pop("sqpp_data_130723")
    products["hits"]["hits"] = [third, first, second]
    third["_source"]["sqpp_data_130723"]["qty"] = 2
    provider, clock = provider_for({
        route(SITE): config(),
        search_route(): replay_json(200, document("search")),
        product_route("70349", "69607", "27900"): replay_json(200, products),
        search_route("без збігів"): replay_json(200, {"results": []}),
    })
    discounted, regular = await run_with_clock(provider.search(STORE, "гречка", 2), clock)
    assert (discounted.product_key, discounted.ean, discounted.scope_id) == ("varus:69607", "4820153600164", "130723")
    assert (discounted.price, discounted.old_price) == (Decimal("46.10"), Decimal("113.00"))
    assert (discounted.promo_from.isoformat(), discounted.promo_until.isoformat()) == ("2026-02-17", "2026-12-31")
    assert discounted.url == "https://varus.ua/krupa-ekorod-grechka-400g"
    assert discounted.image == "https://varus.ua/img/product/294/294/2519459?t=1660225204"
    assert (discounted.brand, discounted.size_value, discounted.size_unit) == ("Екород", 400, "g")
    assert (discounted.stock, discounted.stock_qty) == ("out_of_stock", 0)
    assert (regular.product_id, regular.price, regular.old_price) == ("27900", Decimal("94.30"), None)
    assert regular.promo_from is regular.promo_until is None
    assert (regular.stock, regular.stock_qty) == ("running_out", 2)
    assert await provider.availability(STORE, [discounted, regular]) == {
        "varus:69607": "out_of_stock", "varus:27900": "running_out",
    }
    assert await run_with_clock(provider.search(STORE, "без збігів", 3), clock) == []


async def test_varus_search_ean_reads_grouped_variants_as_one_product():
    products = document("products")
    products["hits"]["hits"] = [products["hits"]["hits"][1]]
    provider, clock = provider_for({
        route(SITE): config(),
        search_route("4820153600164"): replay_json(200, document("search-ean")),
        product_route("69607"): replay_json(200, products),
    })
    offer, = await run_with_clock(provider.search(STORE, "4820153600164", 5), clock)
    assert (offer.product_key, offer.ean, offer.price) == ("varus:69607", "4820153600164", Decimal("46.10"))
    assert (offer.sale_kind, offer.size_value, offer.size_unit, offer.pack_count) == ("packaged", 400, "g", None)


async def test_varus_search_and_refresh_keep_the_catalog_category():
    milk = document("catalog-category-samples")[0]
    provider, clock = provider_for({
        route(SITE): config(),
        search_route("молоко"): replay_json(200, {"results": [{"items": [{"id": "6"}]}]}),
        product_route("6"): replay_json(200, {"hits": {"hits": [milk]}}),
    })
    found, = await run_with_clock(provider.search(STORE, "молоко", 1), clock)
    refreshed = await run_with_clock(provider.fetch_offer(STORE, found.product_id), clock)

    assert (found.category, refreshed.category) == ("53047", "53047")


async def test_varus_refresh_offer_obeys_kyiv_dates_and_keeps_conditional_price_separate():
    products = document("conditional")
    price = products["hits"]["hits"][0]["_source"]["sqpp_data_130723"]
    price.update(special_price=25, special_price_from_date="2026-12-22", special_price_to_date="2026-12-22")
    responses = {
        product_route("24779"): replay_json(200, products),
        product_route("1"): replay_json(200, {"hits": {"hits": []}}),
    }
    provider, clock = provider_for(responses)
    offer = await run_with_clock(provider.fetch_offer(STORE, "24779"), clock)
    assert (offer.price, offer.old_price, offer.conditional_offer) == (Decimal("25"), Decimal("30.9"), None)
    assert offer.promo_from.isoformat() == offer.promo_until.isoformat() == "2026-12-22"
    clock.advance(timedelta(days=1))
    offer = await run_with_clock(provider.fetch_offer(STORE, "24779"), clock)
    assert (offer.price, offer.old_price, offer.conditional_offer) == (Decimal("30.9"), None, None)
    assert offer.public_quantity is None
    price["promo_price_to_date"] = "2026-12-23"
    responses[product_route("24779")] = replay_json(200, products)
    offer = await run_with_clock(provider.fetch_offer(STORE, "24779"), clock)
    assert (offer.price, offer.old_price, offer.conditional_offer) == (Decimal("30.9"), None, "від 5 шт — 0.10 ₴")
    assert offer.promo_from is offer.promo_until is None
    term, = offer.public_quantity.terms
    assert (term.kind, term.unit, term.threshold, term.until.isoformat()) == (
        "threshold", "piece", 5, "2026-12-24T00:00:00+02:00",
    )
    assert await run_with_clock(provider.fetch_offer(STORE, "1"), clock) is None
    price["price"] = "invalid"
    responses[product_route("24779")] = replay_json(200, products)
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.fetch_offer(STORE, "24779"), clock)


@pytest.mark.parametrize("status", [401, 403])
async def test_varus_reloads_rejected_search_config_without_breaking_host_pause(status):
    responses = {
        route(SITE): config(),
        search_route(): replay_json(200, {"results": []}),
        search_route(key="renewed", site=12139): replay_json(200, {"results": []}),
    }
    provider, clock = provider_for(responses)
    assert await run_with_clock(provider.search(STORE, "гречка", 1), clock) == []
    responses[search_route()] = replay_json(status, {})
    responses[route(SITE)] = config("renewed", 12139)
    if status == 401:
        assert await run_with_clock(provider.search(STORE, "гречка", 1), clock) == []
    else:
        with pytest.raises(ProviderError, match="paused") as paused:
            await run_with_clock(provider.search(STORE, "гречка", 1), clock)
        # Нова конфігурація кешується, але хост не обходить паузу.
        del responses[route(SITE)]
        with pytest.raises(ProviderError, match="paused"):
            await run_with_clock(provider.search(STORE, "гречка", 1), clock)
        clock.advance(paused.value.until - clock.now())
        assert await run_with_clock(provider.search(STORE, "гречка", 1), clock) == []


async def test_api_varus_search_shows_the_selected_shop_price(open_client, postgres_dsn, clock):
    clock.advance(datetime(2026, 12, 15, 6, tzinfo=UTC) - clock.now())
    transport = ReplayTransport({
        catalog_route("tms_city", size=100, _source_include="id,name,lat,long"): replay_json(200, document("cities")),
        catalog_route("tms_shop", q="city_id:8", size=100,
                      _source_include="id,city_id,lat,long,delivery_methods.key,is_darkhub,short_name,address"):
            replay_json(200, document("shops")),
        route(SITE): config(),
        search_route(): replay_json(200, document("search")),
        product_route("70349", "69607", "27900"): replay_json(200, document("products")),
    })
    client = await open_ready(open_client, postgres_dsn, transport)
    selected = await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["varus"]}))
    assert selected["missing"] == []
    store, = selected["stores"]
    assert (store["chain"], store["store_id"], store["address"]) == ("varus", "130723", STORE.address)
    result = await drive(clock, body(client, "GET", "/api/search", params={"q": "гречка", "chain": "varus"}))
    offer = next(offer for offer in result["offers"] if offer["product_key"] == "varus:70349")
    assert (offer["store_id"], offer["product_key"], offer["price"], offer["old_price"]) == (
        "130723", "varus:70349", 48.9, 113,
    )
    assert (offer["promo_from"], offer["promo_until"]) == ("2026-02-17", "2026-12-31")
