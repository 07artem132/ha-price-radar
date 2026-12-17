import asyncio
from datetime import timedelta
from decimal import Decimal

import pytest

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayResponse, ReplayTransport
from price_radar.app.listex import Listex, ListexUnavailable
from price_radar.app.providers.base import ReviewAggregate

GTIN = "4820272180196"
ORIGIN = "https://listex.info"
ROBOTS = ORIGIN + "/robots.txt"
SEARCH = ORIGIN + f"/uk/search/?q={GTIN}&type=goods"
PRODUCT_PATH = f"/uk/product/moloko-pasterizovane-25-ferma-pet-840g-ua-{GTIN}"
PRODUCT = ORIGIN + PRODUCT_PATH


def _html(body: str) -> HttpResponse:
    return HttpResponse(200, body.encode(), {"Content-Type": "text/html; charset=UTF-8"})


def _robots(body: str) -> HttpResponse:
    return HttpResponse(200, body.encode(), {"Content-Type": "text/plain"})


def _grid(body: str) -> HttpResponse:
    return _html(f'<div class="catalog__grid-view"><div>{body}</div></div>')


def _product(gtin: str, rating: str = '"ratingValue":"5","ratingCount":"1"') -> HttpResponse:
    return _html(
        '<script type="application/ld+json">{"@type":"Organization"}</script>'
        '<script type="application/ld+json">'
        f'{{"@type":"Product","gtin13":"{gtin}",'
        f'"aggregateRating":{{"@type":"AggregateRating","bestRating":"5","worstRating":"0",{rating}}}}}'
        '</script>'
    )


def listex_responses() -> dict[tuple[str, str], HttpResponse]:
    return {
        ("GET", ROBOTS): _robots("User-agent: *\nCrawl-delay: 2\n\nUser-agent: *\n"
                                 "Allow: *\nDisallow: /uk/product/passport/\n"),
        ("GET", SEARCH): _grid(f'<a href="{PRODUCT_PATH}">Молоко 2.5% пастеризоване Ферма</a>'),
        ("GET", PRODUCT): _product(GTIN),
    }


def _client(clock, responses):
    transport = ReplayTransport(responses)
    return Listex(HttpClient(transport, clock, MemoryPauseStore()), clock), transport


async def _drive(clock, awaitable):
    task = asyncio.create_task(awaitable)
    try:
        async with asyncio.timeout(1):
            while not task.done():
                await asyncio.sleep(0)
                clock.advance(timedelta(seconds=1))
            return await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_exact_gtin_uses_fresh_aggregate_and_shared_crawl_delay(clock):
    responses = listex_responses()
    # Вказану сайтом довшу затримку теж треба дотримати.
    responses["GET", ROBOTS] = _robots("User-agent: *\nCrawl-delay: 2.5\n")
    lookup, replay = _client(clock, responses)
    task = asyncio.create_task(lookup.lookup(GTIN))
    try:
        await asyncio.sleep(0)
        assert replay.requests == [("GET", ROBOTS)]
        for expected in (SEARCH, PRODUCT):
            clock.advance(timedelta(milliseconds=2499))
            await asyncio.sleep(0)
            assert ("GET", expected) not in replay.requests
            clock.advance(timedelta(milliseconds=1))
            await asyncio.sleep(0)
            assert replay.requests[-1] == ("GET", expected)
        assert await task == ReviewAggregate(Decimal(5), 1)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    responses["GET", PRODUCT] = _product(GTIN, '"ratingValue":"4.5","ratingCount":"2"')
    assert await _drive(clock, lookup.lookup(GTIN)) == ReviewAggregate(Decimal("4.5"), 2)
    assert replay.requests == [("GET", url) for url in (ROBOTS, SEARCH, PRODUCT, SEARCH, PRODUCT)]


async def test_concurrent_lookups_share_two_second_floor(clock):
    responses = listex_responses()
    responses["GET", ROBOTS] = _robots("User-agent: *\nCrawl-delay: 1\n")
    lookup, replay = _client(clock, responses)
    tasks = [asyncio.create_task(lookup.lookup(GTIN)) for _ in range(2)]
    try:
        await asyncio.sleep(0)
        assert replay.requests == [("GET", ROBOTS)]
        for starts in range(1, 5):
            clock.advance(timedelta(milliseconds=1999))
            await asyncio.sleep(0)
            assert len(replay.requests) == starts
            clock.advance(timedelta(milliseconds=1))
            await asyncio.sleep(0)
            assert len(replay.requests) == starts + 1
        async with asyncio.timeout(1):
            assert await asyncio.gather(*tasks) == [ReviewAggregate(Decimal(5), 1)] * 2
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def test_exact_gtin_must_be_in_product_schema_not_only_slug(clock):
    responses = listex_responses()
    responses["GET", PRODUCT] = _product("4006381333931")
    lookup, _ = _client(clock, responses)
    assert await _drive(clock, lookup.lookup(GTIN)) is None


@pytest.mark.parametrize("invalid", ["4820272180195", "04820272180196", "４８２０２７２１８０１９６"])
async def test_invalid_gtin_does_not_reach_the_network(clock, invalid):
    lookup, replay = _client(clock, {})
    assert await lookup.lookup(invalid) is None
    assert not replay.requests


async def test_search_ignores_untrusted_links_and_nonresult_products(clock):
    responses = listex_responses()
    responses["GET", SEARCH] = _html(
        f'<a href="{PRODUCT_PATH}">Переглянуті раніше</a>'
        '<div class="catalog__grid-view">'
        f'<a href="https://other.example{PRODUCT_PATH}">Чужий сайт</a>'
        f'<a href="//other.example{PRODUCT_PATH}">Чужий сайт</a>'
        f'<a href="/uk/product/passport/{GTIN}">Паспорт</a>'
        f'<a href="{PRODUCT_PATH}?ref=other">Не маршрут каталогу</a>'
        '</div>'
    )
    lookup, replay = _client(clock, responses)
    assert await _drive(clock, lookup.lookup(GTIN)) is None
    assert replay.requests == [("GET", ROBOTS), ("GET", SEARCH)]


async def test_robots_disallow_from_later_group_prevents_product_request(clock):
    responses = listex_responses()
    responses["GET", ROBOTS] = _robots(
        "User-agent: *\nCrawl-delay: 2\n\nUser-agent: *\nAllow: *\nDisallow: /uk/product/*\n"
    )
    lookup, replay = _client(clock, responses)
    with pytest.raises(ListexUnavailable):
        await _drive(clock, lookup.lookup(GTIN))
    assert replay.requests == [("GET", ROBOTS), ("GET", SEARCH)]


@pytest.mark.parametrize("response", [
    HttpResponse(302, b"redirect", {"Location": "https://other.example/", "Content-Type": "text/html"}),
    HttpResponse(200, b"not HTML", {"Content-Type": "application/json"}),
    _html("<html><title>Службова сторінка</title></html>"),
])
async def test_unusable_search_is_not_reported_as_an_empty_result(clock, response):
    responses = listex_responses()
    responses["GET", SEARCH] = response
    lookup, replay = _client(clock, responses)
    with pytest.raises(ListexUnavailable):
        await _drive(clock, lookup.lookup(GTIN))
    assert replay.requests == [("GET", ROBOTS), ("GET", SEARCH)]


async def test_large_page_stops_stream_before_reading_remainder(clock):
    responses = listex_responses()
    chunk = b"x" * (64 * 1024)
    responses["GET", SEARCH] = ReplayResponse(200, {"Content-Type": "text/html"}, (chunk,) * 64)
    lookup, replay = _client(clock, responses)
    with pytest.raises(ListexUnavailable):
        await _drive(clock, lookup.lookup(GTIN))
    assert replay.response_bytes_read[-1] <= 2 * 1024 * 1024 + 1
    assert replay.requests == [("GET", ROBOTS), ("GET", SEARCH)]


async def test_rate_limited_site_keeps_shared_d4_pause(clock):
    responses = listex_responses()
    responses["GET", SEARCH] = HttpResponse(429, b"too many requests", {})
    lookup, replay = _client(clock, responses)
    for _ in range(2):
        with pytest.raises(ListexUnavailable):
            await _drive(clock, lookup.lookup(GTIN))
    assert replay.requests == [("GET", ROBOTS), ("GET", SEARCH)]


@pytest.mark.parametrize("rating", [
    '"ratingValue":"NaN","ratingCount":"3"',
    '"ratingValue":"5.5","ratingCount":"2"',
    '"ratingValue":"5","ratingCount":true',
])
async def test_unusable_aggregate_is_never_returned(clock, rating):
    responses = listex_responses()
    responses["GET", PRODUCT] = _product(GTIN, rating)
    lookup, _ = _client(clock, responses)
    with pytest.raises(ListexUnavailable):
        await _drive(clock, lookup.lookup(GTIN))


async def test_zero_votes_returns_no_aggregate(clock):
    responses = listex_responses()
    responses["GET", PRODUCT] = _product(GTIN, '"ratingValue":"0","ratingCount":"0"')
    lookup, _ = _client(clock, responses)
    assert await _drive(clock, lookup.lookup(GTIN)) is None
