import asyncio
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES, category_for
from price_radar.app.history.contract import online_product_id
from price_radar.app.http import HostPaused, HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport, http_attempt_budget
from price_radar.app.online.prom import PromOnlineSource
from price_radar.app.online.sources import OnlineTarget

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/prom"
MARKET = "https://prom.ua"
STORE = "https://welvart.prom.ua"
CATEGORY = f"{STORE}/ua/g94856908-chaj"
MIXED_PATH = "/ua/p1357829570-kontsentrirovannyj-fruktovyj-chaj.html"
WHOLESALE = f"{MARKET}/ua/p1386075258-fruktovo-yagidnij-kizilovij.html"
RETAIL = f"{MARKET}/ua/p354204552-shlyapa-vedmy-hellouin.html"


def _url(listing):
    return f"{MARKET}/ua/p{listing}-kontsentrirovannyj-fruktovyj-chaj.html"


def _fixture(name):
    return (FIXTURES / name).read_bytes()


def _source(clock, responses=None, *, browser=None):
    transport = ReplayTransport({
        ("GET", url): HttpResponse(200, body, {}) if isinstance(body, bytes) else body
        for url, body in (responses or {}).items()
    })
    return PromOnlineSource(HttpClient(transport, clock, MemoryPauseStore(), browser=browser), clock), transport


@pytest.mark.parametrize('change,expected', [
    (None, True),
    (('property="og:url" content="https://prom.ua/ua/p1357829570',
      'property="og:url" content="https://prom.ua/ua/p1234567890'), False),
    (('https://images.prom.ua/', 'https://images.prom.ua.invalid/'), False),
    (('<meta property="og:image"', '<meta property="og:image" content="https://images.prom.ua/other.jpg">'
                                  '<meta property="og:image"'), False),
])
async def test_prom_photo_belongs_to_one_exact_public_listing(clock, change, expected):
    body = _fixture('retail-and-wholesale.html')
    if change:
        body = body.replace(*(part.encode() for part in change))
    url = MARKET + MIXED_PATH
    source, transport = _source(clock, {url: body})
    row, = (await source.observe(OnlineTarget('listing', url))).observations
    assert row.image == ('https://images.prom.ua/3004091042_w700_h500_kontsentrirovannyj-fruktovyj-chaj.jpg' if expected else None)
    assert row.price_kop == 60000 and transport.requests == [('GET', url)]


@pytest.mark.parametrize("url,fixture,seller,listing,stock,expected", [
    (STORE + MIXED_PATH, "retail-and-wholesale.html", "3325549", "1357829570", "in_stock",
     [(1, 13, 600), (14, None, 348)]),
    (WHOLESALE, "wholesale-only.html", "3154791", "1386075258", "in_stock", [(36, None, 22)]),
    (RETAIL, "retail-only.html", "797033", "354204552", "out_of_stock", [(1, None, 90)]),
])
async def test_prom_exact_listing_keeps_each_sale_threshold(clock, url, fixture, seller, listing, stock, expected):
    market_url = url.replace(STORE, MARKET)
    source, transport = _source(clock, {market_url: _fixture(fixture)})
    result = await source.observe(OnlineTarget("listing", url))
    assert (result.status, result.inspected, result.unresolved) == ("observed", 1, 0)
    offer, = result.observations
    assert offer.product_key == "prom:" + online_product_id(seller, listing, None)
    assert (offer.url, offer.scope_id, offer.availability, offer.observed_at) == (market_url, "*", stock, clock.now())
    assert [(tier.minimum, tier.maximum, tier.price) for tier in offer.quantity_terms] == expected
    assert all((tier.step, tier.pack_size, tier.unit, tier.mode) == (Decimal(1), Decimal(1), "piece", "all")
               for tier in offer.quantity_terms)
    assert (offer.price_kop, offer.package_count) == (expected[0][2] * 100, None)
    assert transport.requests == [("GET", market_url)]  # Немає кошика або запиту тарифу доставки.


async def test_prom_mixed_storefront_is_scoped_and_caps_details_under_shared_budget(clock):
    valid = ["1357829570", "1360539710", "1360555424"]
    # Імітуємо сторонній рядок у видимому списку, не змінюючи власника вітрини.
    storefront = _fixture("category.html").replace(
        b'data-product-id="1360517599" data-company-id="3325549"',
        b'data-product-id="1360517599" data-company-id="88221"',
    )
    responses = {CATEGORY: storefront, _url(valid[0]): _fixture("retail-and-wholesale.html")}
    responses.update({_url(id): _fixture(f"{id}.html") for id in valid[1:]})
    source, transport = _source(clock, responses)
    starts = []

    async def charge():
        starts.append(clock.now())

    with http_attempt_budget(charge):
        job = asyncio.create_task(source.observe(OnlineTarget("category", CATEGORY)))
        try:
            await asyncio.sleep(0)
            assert transport.requests == [("GET", CATEGORY), ("GET", _url(valid[0]))]
            clock.advance(timedelta(milliseconds=999))
            await asyncio.sleep(0)
            assert len(transport.requests) == 2
            clock.advance(timedelta(milliseconds=1))
            await asyncio.sleep(0)
            assert transport.requests[-1] == ("GET", _url(valid[1]))
            clock.advance(timedelta(seconds=1))
            result = await job
        finally:
            job.cancel()
            await asyncio.gather(job, return_exceptions=True)

    assert (result.status, result.inspected, result.unresolved) == ("partial", 5, 2)
    assert [(item.seller_id, item.listing_id, item.category) for item in result.observations] == [
        ("3325549", id, "3325549:94856908") for id in valid
    ]
    first_variant, second_variant = result.observations[1:]
    assert first_variant.title == second_variant.title
    assert first_variant.product_key != second_variant.product_key  # Різні p<ID>, хоч назва однакова.
    assert transport.requests == [("GET", url) for url in [CATEGORY, *map(_url, valid)]]
    assert len(starts) == 4
    assert starts[2] - starts[1] == starts[3] - starts[2] == timedelta(seconds=1)


async def test_unrelated_prom_seller_cannot_reuse_a_verified_group_number(clock):
    body = _fixture("category.html").replace(b'3325549', b'7654321')
    transport = ReplayTransport({("GET", CATEGORY): HttpResponse(200, body, {})})
    scope = CollectionScope(CATEGORIES, mode="selected", included=["tea"], excluded=[])
    source = PromOnlineSource(
        HttpClient(transport, clock, MemoryPauseStore()), clock,
        classify_detail=lambda native: scope.decide((category_for("prom", native),)),
    )
    result = await source.observe(OnlineTarget("listing", "1357829570", category=CATEGORY))
    assert result.skipped == ("unclassified",)
    assert not result.observations
    assert transport.requests == [("GET", CATEGORY)]


async def test_prom_background_listing_requires_proof_before_requesting_its_card(clock):
    exact = OnlineTarget("listing", MARKET + MIXED_PATH)
    mixed = OnlineTarget("category", CATEGORY)
    transport = ReplayTransport({("GET", CATEGORY): HttpResponse(200, _fixture("category.html"), {})})
    scope = CollectionScope(CATEGORIES, mode="selected", included=["pantry"], excluded=["pets"])
    source = PromOnlineSource(
        HttpClient(transport, clock, MemoryPauseStore()), clock,
        classify_detail=lambda native: scope.decide((category_for("prom", native),)),
    )

    result = await source.observe(exact)
    assert result.skipped == ("unclassified",)
    assert not result.observations and not transport.requests
    result = await source.observe(mixed)
    assert result.skipped.count("unselected") > 1
    assert result.inspected == len(result.skipped) + result.unresolved
    assert not result.observations
    assert transport.requests == [("GET", CATEGORY)]


@pytest.mark.parametrize("listing,group,status,requests_detail", [
    ("1357829570", b"94856908", "observed", True),
    ("1357829570", b"98765", "partial", True),
    ("999999", b"94856908", "not_seen", False),
])
async def test_prom_exact_selection_from_storefront_never_inspects_other_offers(clock, listing, group, status, requests_detail):
    detail = _fixture("retail-and-wholesale.html").replace(b'"groupId":94856908', b'"groupId":' + group)
    source, transport = _source(clock, {CATEGORY: _fixture("category.html"), MARKET + MIXED_PATH: detail})
    result = await source.observe(OnlineTarget("listing", listing, category=CATEGORY))
    assert result.status == status
    assert [item.listing_id for item in result.observations] == ([listing] if status == "observed" else [])
    expected = [CATEGORY, MARKET + MIXED_PATH] if requests_detail else [CATEGORY]
    assert transport.requests == [("GET", url) for url in expected]


@pytest.mark.parametrize("fragment,replacement,status", [
    (b'"price":"348"', b'"price":"349"', "partial"),
    (b'"priceFrom":false', b'"priceFrom":true', "partial"),
    (b'"@type":"Product",', b'"@type":"Product","hasVariant":[{}],', "partial"),
    (b'"@type":"Organization"', b'"@type":"Person"', "partial"),
    (b'"company_id":3325549', b'"company_id":88221', "partial"),
    (b'"availability":"http://schema.org/InStock"', b'"availability":"http://schema.org/LimitedAvailability"',
     "unknown_availability"),
    (b'window.ApolloCacheState', b'window.OtherState', "format_changed"),
])
async def test_prom_does_not_record_unproven_price_identity_or_stock(clock, fragment, replacement, status):
    url = MARKET + MIXED_PATH
    body = _fixture("retail-and-wholesale.html").replace(fragment, replacement, 1)
    source, _ = _source(clock, {url: body})
    result = await source.observe(OnlineTarget("product", url))
    assert result.status == status
    if status == "unknown_availability":
        offer, = result.observations
        assert offer.availability == "unknown"
    else:
        assert not result.observations


@pytest.mark.parametrize("http_status", [403, 429])
async def test_prom_stops_at_host_pause_without_browser_or_retry(clock, http_status):
    url = MARKET + MIXED_PATH
    browser = ReplayTransport({})
    source, transport = _source(clock, {
        CATEGORY: _fixture("category.html"), url: HttpResponse(http_status, b"", {"CF-Mitigated": "challenge"}),
    }, browser=browser)
    with pytest.raises(HostPaused) as paused:
        await source.observe(OnlineTarget("category", CATEGORY))
    assert paused.value.status == http_status
    clock.advance(timedelta(seconds=1))
    with pytest.raises(HostPaused) as still_paused:
        await source.observe(OnlineTarget("listing", url))
    assert still_paused.value.until == paused.value.until
    assert transport.requests == [("GET", CATEGORY), ("GET", url)]
    assert not browser.requests


@pytest.mark.parametrize("response,status", [
    (TimeoutError(), "unavailable"), (HttpResponse(503, b"", {}), "unavailable"),
    (HttpResponse(302, b"", {"Location": "https://example.test/"}), "unavailable"),
    (HttpResponse(404, b"", {}), "not_seen"), (HttpResponse(410, b"", {}), "closed"),
])
async def test_prom_never_retries_or_conflates_absence_with_closure(clock, response, status):
    url = MARKET + MIXED_PATH
    source, transport = _source(clock, {url: response})
    result = await source.observe(OnlineTarget("listing", url))
    assert (result.status, result.observations) == (status, ())
    assert transport.requests == [("GET", url)]


@pytest.mark.parametrize("target", [
    OnlineTarget("category", "https://prom.ua/ua/Chaj-prochnyj.html"),
    OnlineTarget("category", CATEGORY + "?page=2"),
    OnlineTarget("listing", "https://other.test" + MIXED_PATH),
    OnlineTarget("listing", "https://prom.ua:443" + MIXED_PATH),
    OnlineTarget("listing", "https://prom.ua/ua/m-1287941769703870080-kontsentrirovannyj-fruktovyj-chaj.html"),
    OnlineTarget("listing", "https://other.prom.ua" + MIXED_PATH, category=CATEGORY),
])
async def test_prom_rejects_aggregate_and_unconfigured_targets_without_an_attempt(clock, target):
    source, transport = _source(clock)
    assert (await source.observe(target)).status == "unsupported"
    assert not transport.requests
