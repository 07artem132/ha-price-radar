import json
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


async def test_epicentr_current_grid_joins_sellers_and_ignores_ads_and_hidden_listings(clock):
    key = "rybnye-konservy/fs/vyd-ryby-shprota"
    url = f"https://epicentrk.ua/ua/shop/{key}/"
    data = _fixture("epicentr_online/sprats.html")
    source, transport = _source(EpicentrOnlineSource, clock, url, data)
    section = OnlineTarget("category", key)
    listing = OnlineTarget("listing", "37694048", category=key)
    result, selected = await source.observe_page((section, listing))
    assert (result.status, result.inspected, result.unresolved) == ("observed", 2, 0)
    assert [(o.listing_id, o.seller_id, o.price_kop, o.category) for o in result.observations] == [
        ("1723141", "epicentrk", 17520, "6280"),
        ("37694048", "4d5f803a-128e-4419-9737-cc710657e967", 14800, "6280"),
    ]
    assert selected.observations == result.observations[1:]
    assert transport.requests == [("GET", url)]

    # У стані сторінки лишається прихована позиція, яку не опубліковано в ItemList.
    start, raw = data.split(b'<script type="application/ld+json">')
    listing_json, rest = raw.split(b"</script>", 1)
    document = json.loads(listing_json)
    document["itemListElement"].pop()
    hidden = start + b'<script type="application/ld+json">' + json.dumps(document).encode() + b"</script>" + rest
    source, _ = _source(EpicentrOnlineSource, clock, url, hidden)
    absent = await source.observe(listing)
    assert absent.status == "not_seen" and not absent.observations


@pytest.mark.parametrize("change", [
    (b"merchantId:s", b"merchantId:a"),
    (b"merchantId:s,modelsCount:c", b"merchantId:s,modelsCount:l"),
    (b'"price":148', b'"price":149'),
])
async def test_epicentr_nested_images_do_not_replace_offer_identity_or_price(clock, change):
    key = "rybnye-konservy/fs/vyd-ryby-shprota"
    url = f"https://epicentrk.ua/ua/shop/{key}/"
    data = _fixture("epicentr_online/sprats.html").replace(*change)
    source, _ = _source(EpicentrOnlineSource, clock, url, data)
    result = await source.observe(OnlineTarget("category", key))
    assert (result.status, result.unresolved) == ("partial", 1)
    assert [o.listing_id for o in result.observations] == ["1723141"]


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


MAU_SECTION = "tualetnyi-papir/kilkist_rulonivupakovok=32-sht-9"
MAU_LIST = f"https://maudau.com.ua/category/{MAU_SECTION}"
MAU_POWDER = "sukhe-moloko-zhyrnist-12-1-kh"


async def test_maudau_one_page_does_not_follow_redirects_or_recommendations(clock):
    data = _fixture("maudau/category.html")
    source, replay = _source(MaudauSource, clock, MAU_LIST, data)
    result = await source.observe(OnlineTarget("category", MAU_SECTION))
    assert (result.status, result.inspected, result.unresolved) == ("partial", 3, 1)
    assert [(item.seller_id, item.listing_id, item.price_kop, item.availability) for item in result.observations] == [
        ("600", "3526272", 79000, "in_stock"), ("824", "4960472", 76800, "out_of_stock")]
    first = result.observations[0]
    assert first.url == MAU_URL and first.category == "tualetnyi-papir" and first.package_count is None
    assert first.image == "https://image.maudau.com.ua/webp/size/md/products/a9/b9/5a/a9b95a4ffc36faa6dbd48f507feb32f5.jpg"
    assert replay.requests == [("GET", MAU_LIST)]


@pytest.mark.parametrize("fragment, replacement, expected", [
    (b'"UAH"', b'"EUR"', "format_changed"),
    (rb'item_list\":\"tualetnyi-papir', rb'item_list\":\"other', "format_changed"),
    (b'kilkist_rulonivupakovok=32-sht-9', b'other', "format_changed"),
    (b'/product/tualetnyi-papir-smarahd', b'/product/other', "partial"),
    (rb'\"merchant\":{\"id\":600', rb'\"merchant\":{\"id\":null', "partial"),
    (rb'\"variations\":null', rb'\"variations\":[{}]', "partial"),
    (rb'\"redirect_url\":null', rb'\"redirect_url\":\"https://other.test\"', "partial"),
    (rb'\"price\":79000', rb'\"price\":0', "partial"),
    (rb'\"li\",\"3526272\"', rb'\"li\",\"99\"', "partial"),
    (b'$L6a', b'$L0', "partial"),
])
async def test_maudau_missing_or_ambiguous_grid_evidence_never_becomes_an_offer(clock, fragment, replacement, expected):
    body = _fixture("maudau/category.html").replace(fragment, replacement)
    reader, replay = _source(MaudauSource, clock, MAU_LIST, body)
    result = await reader.observe(OnlineTarget("listing", MAU_SLUG, category=MAU_SECTION))
    assert (result.status, result.observations) == (expected, ())
    assert replay.requests == [("GET", MAU_LIST)]


@pytest.mark.parametrize("slug, status", [(MAU_SLUG, "observed"), ("other", "not_seen")])
async def test_maudau_slug_selection_only_considers_the_requested_product_in_the_list(clock, slug, status):
    reader, replay = _source(MaudauSource, clock, MAU_LIST, _fixture("maudau/category.html"))
    result = await reader.observe(OnlineTarget("product", slug, category=MAU_SECTION))
    assert result.status == status
    assert [item.listing_id for item in result.observations] == (["3526272"] if slug == MAU_SLUG else [])
    assert replay.requests == [("GET", MAU_LIST)]


@pytest.mark.parametrize("status", [404, 410])
async def test_maudau_gone_section_is_not_a_closed_listing(clock, status):
    reader, _ = _source(MaudauSource, clock, MAU_LIST, status=status)
    result = await reader.observe(OnlineTarget("listing", MAU_SLUG, category=MAU_SECTION))
    assert result.status == "unavailable" and result.closed_key is None


@pytest.mark.parametrize("threshold", ["0", "1", "true", "3.5"])
async def test_maudau_drops_unproved_bulk_thresholds(clock, threshold):
    data = _fixture("maudau/wholesale.html").replace(rb'\"min_order_quantity\":3', rb'\"min_order_quantity\":' + threshold.encode())
    reader, _ = _source(MaudauSource, clock, f"https://maudau.com.ua/product/{MAU_POWDER}", data)
    result = await reader.observe(OnlineTarget("product", MAU_POWDER))
    assert result.status == "partial" and not result.observations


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
    (MaudauSource, OnlineTarget("category", "tualetnyi-papir/../other")),
    (MaudauSource, OnlineTarget("category", "moloko", category="other")),
    (MaudauSource, OnlineTarget("listing", MAU_SLUG, category="moloko?next=external")),
])
async def test_online_sources_never_fetch_unsupported_target(clock, cls, target):
    source, transport = _source(cls, clock)
    assert (await source.observe(target)).status == "unsupported"
    assert not transport.requests


@pytest.mark.parametrize("cls,target,url,http_status", [
    (EpicentrOnlineSource, OnlineTarget("category", CATEGORY), EPIC_URL, 403),
    (MaudauSource, OnlineTarget("product", MAU_SLUG), MAU_URL, 429),
    (MaudauSource, OnlineTarget("category", MAU_SECTION), MAU_LIST, 403),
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
