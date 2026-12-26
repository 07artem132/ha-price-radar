from datetime import timedelta
from pathlib import Path

import pytest

from price_radar.app.history.contract import online_product_id
from price_radar.app.http import HostPaused, HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.online.epicentr import EpicentrOnlineSource
from price_radar.app.online.maudau import MaudauSource
from price_radar.app.online.sources import OnlineTarget

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers"
CATEGORY = "tualetnaya-bumaga/fs/kilkist-v-upakovtsi-32"
EPIC_URL = f"https://epicentrk.ua/ua/shop/{CATEGORY}/"
MAU_SLUG = "tualetnyi-papir-smarahd-2-sharovi-bilyi-96-110-mm-32-v-upakovtsi"
MAU_URL = f"https://maudau.com.ua/product/{MAU_SLUG}"
MERCHANT = "de58bcd6-73ef-4c7c-b1c5-3f8bb4a45405"


def _fixture(relative):
    return (FIXTURES / relative).read_bytes()


def _source(cls, clock, url=None, body=b"", status=200, headers=None):
    responses = {("GET", url): HttpResponse(status, body, headers or {})} if url else {}
    transport = ReplayTransport(responses)
    return cls(HttpClient(transport, clock, MemoryPauseStore()), clock), transport


async def test_epicentr_category_joins_visible_prices_to_proven_sellers(clock):
    source, transport = _source(EpicentrOnlineSource, clock, EPIC_URL, _fixture("epicentr_online/category.html"))
    result = await source.observe(OnlineTarget("category", CATEGORY))
    assert (result.status, result.inspected, result.unresolved) == ("observed", 3, 0)
    assert [
        (item.product_key, item.scope_id, item.price_kop, item.availability, item.observed_at)
        for item in result.observations
    ] == [
        ("epicentr_online:" + online_product_id("epicentrk", "9141339", None), "*", 63000, "in_stock", clock.now()),
        ("epicentr_online:" + online_product_id(MERCHANT, "39340748", None), "*", 69900, "in_stock", clock.now()),
        ("epicentr_online:" + online_product_id("epicentrk", "9300069", None), "*", 90700, "in_stock", clock.now()),
    ]
    assert transport.requests == [("GET", EPIC_URL)]


@pytest.mark.parametrize("listing_id, status", [("39340748", "observed"), ("999999", "not_seen")])
async def test_epicentr_observes_only_explicit_listing_and_does_not_infer_sale(clock, listing_id, status):
    source, transport = _source(EpicentrOnlineSource, clock, EPIC_URL, _fixture("epicentr_online/category.html"))
    result = await source.observe(OnlineTarget("listing", listing_id, category=CATEGORY))
    assert result.status == status
    assert [offer.listing_id for offer in result.observations] == ([listing_id] if status == "observed" else [])
    assert transport.requests == [("GET", EPIC_URL)]


async def test_epicentr_supports_another_category_key_with_the_same_shape(clock):
    url = "https://epicentrk.ua/ua/shop/pobutova-khimiia/"
    body = _fixture("epicentr_online/category.html").replace(EPIC_URL.encode(), url.encode())
    source, transport = _source(EpicentrOnlineSource, clock, url, body)
    result = await source.observe(OnlineTarget("product", "39340748", category="pobutova-khimiia"))
    assert (result.status, [item.listing_id for item in result.observations]) == ("observed", ["39340748"])
    assert transport.requests == [("GET", url)]


async def test_epicentr_does_not_guess_variant_or_take_price_from_another_listing(clock):
    body = _fixture("epicentr_online/category.html").replace(b"merchantId:s,modelsCount:c", b"merchantId:s,modelsCount:l")
    body = body.replace(b'"price":630', b'"price":631')
    body = body.replace(b"productId:u,name:v,categoryId:g,seller:h", b"productId:u,name:v,categoryId:g,seller:p")
    source, _ = _source(EpicentrOnlineSource, clock, EPIC_URL, body)
    result = await source.observe(OnlineTarget("category", CATEGORY))
    assert (result.status, result.unresolved, result.observations) == ("partial", 3, ())


async def test_epicentr_availability_is_unknown_without_provider_status(clock):
    body = _fixture("epicentr_online/category.html").replace(b"avail:l", b"avail:c")
    source, _ = _source(EpicentrOnlineSource, clock, EPIC_URL, body)
    result = await source.observe(OnlineTarget("listing", "39340748", category=CATEGORY))
    item, = result.observations
    assert (result.status, item.availability) == ("unknown_availability", "unknown")


async def test_maudau_exact_card_has_merchant_package_and_public_price(clock):
    source, transport = _source(MaudauSource, clock, MAU_URL, _fixture("maudau/product.html"))
    result = await source.observe(OnlineTarget("product", MAU_SLUG))
    item, = result.observations
    assert result.status == "observed"
    assert item.product_key == "maudau:" + online_product_id("600", "3526272", None)
    assert (item.scope_id, item.package_count, item.price_kop, item.availability, item.stock_qty) == (
        "*", 32, 79000, "in_stock", None,
    )
    assert item.observed_at == clock.now()
    assert transport.requests == [("GET", MAU_URL)]


@pytest.mark.parametrize("fragment,replacement,status", [
    (b'InStock', b'LimitedAvailability', "unknown_availability"),
    (rb'\"merchant_id\":600', rb'\"merchant_id\":601', "partial"),
    (rb'\"variations\":null', rb'\"variations\":[{}]', "partial"),
    (b'790.00', b'890.00', "partial"),
    (b'getProductBySlug', b'otherProductQuery', "format_changed"),
])
async def test_maudau_distinguishes_missing_proof_from_missing_availability(clock, fragment, replacement, status):
    body = _fixture("maudau/product.html").replace(fragment, replacement)
    source, _ = _source(MaudauSource, clock, MAU_URL, body)
    result = await source.observe(OnlineTarget("product", MAU_SLUG))
    assert result.status == status
    if status == "unknown_availability":
        offer, = result.observations
        assert offer.availability == "unknown"
    else:
        assert not result.observations


@pytest.mark.parametrize("status, expected", [(302, "unavailable"), (404, "not_seen"), (410, "closed")])
async def test_maudau_redirect_and_missing_page_are_not_explicit_closure(clock, status, expected):
    source, transport = _source(MaudauSource, clock, MAU_URL, status=status, headers={"Location": "https://other.test"})
    result = await source.observe(OnlineTarget("listing", MAU_SLUG))
    assert (result.status, result.observations) == (expected, ())
    assert transport.requests == [("GET", MAU_URL)]


@pytest.mark.parametrize("cls,target", [
    (EpicentrOnlineSource, OnlineTarget("category", "https://other.test/category")),
    (EpicentrOnlineSource, OnlineTarget("category", "cat/fs/%2e%2e")),
    (EpicentrOnlineSource, OnlineTarget("product", "39340748")),
    (MaudauSource, OnlineTarget("product", "x?redirect=https://other.test")),
    (MaudauSource, OnlineTarget("category", "tualetnyi-papir")),
])
async def test_online_sources_never_fetch_unsupported_target(clock, cls, target):
    source, transport = _source(cls, clock)
    assert (await source.observe(target)).status == "unsupported"
    assert not transport.requests


@pytest.mark.parametrize("cls,target,url,http_status", [
    (EpicentrOnlineSource, OnlineTarget("category", CATEGORY), EPIC_URL, 403),
    (MaudauSource, OnlineTarget("product", MAU_SLUG), MAU_URL, 429),
])
async def test_online_sources_use_host_pause_without_network_retries(clock, cls, target, url, http_status):
    source, transport = _source(cls, clock, url, status=http_status)
    with pytest.raises(HostPaused) as first:
        await source.observe(target)
    assert first.value.status == http_status
    clock.advance(timedelta(seconds=1))
    with pytest.raises(HostPaused) as second:
        await source.observe(target)
    assert second.value.until == first.value.until
    assert transport.requests == [("GET", url)]
