import json
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode

import pytest

from price_radar.app.http import HttpClient, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.registry import create_registry
from price_radar.app.providers.base import ProviderError
from price_radar.app.server import DATABASE

from test_price_collection import scan, wait_for_scan
from test_providers import replay_json, run_with_clock
from test_store_discovery import CENTER, body, drive, health, open_ready

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/silpo"
BRANCHES = "https://sf-ecom-api.silpo.ua/v1/uk/branches"
LOCAL = "1edb6b38-214b-66d6-a8e0-7f2fdd178564"
OTHER = "1edb6b3e-a1b6-6e00-b76a-51de6a88d469"


def fixture(name):
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


def search_route(branch, query, limit):
    return "GET", f"{BRANCHES}/{branch}/products?{urlencode({'search': query, 'limit': limit})}"


def detail_route(branch, ref):
    return "GET", f"{BRANCHES}/{branch}/products/{ref}"


def control(branch):
    return search_route(branch, "молоко", 1)


def catalog():
    return {("GET", BRANCHES): replay_json(200, fixture("branches"))}


def catalog_ready(branch):
    ref = 834189 if branch == LOCAL else 719167
    return replay_json(200, {"items": [{"branchId": branch, "externalProductId": ref}]})


@pytest.fixture
async def silpo(clock):
    responses = catalog()
    provider = create_registry(HttpClient(ReplayTransport(responses), clock, MemoryPauseStore()), clock)["silpo"].provider
    stores = await provider.stores(tuple(CENTER.values()), "Київ")
    assert [store.store_id for store in stores] == [LOCAL, OTHER]
    return provider, stores[0], responses


async def test_branch_search_normalizes_weights_and_conditional_prices(silpo, clock, caplog):
    provider, store, responses = silpo
    products = fixture("search")["items"]
    responses[search_route(LOCAL, "сир", 3)] = replay_json(200, {"items": [{"unknown": True}, *products]})
    packed, bulk = await run_with_clock(provider.search(store, "сир", 3), clock)
    assert (packed.product_key, packed.store_id, packed.price_scope) == ("silpo:834189", LOCAL, "store")
    assert (packed.price, packed.old_price) == (Decimal("214.00"), None)
    assert packed.conditional_offer == "від 2 шт — 139.00 ₴"
    term, = packed.public_quantity.terms
    assert (term.kind, term.unit, term.threshold) == ("threshold", "piece", 2)
    assert (term.until - packed.seen_at).total_seconds() == 86400
    assert bulk.public_quantity is None
    assert (packed.size_value, packed.size_unit, packed.unit_price) == (100, "g", Decimal("2140.00"))
    assert (packed.sale_kind, packed.pack_count) == ("packaged", None)
    assert (bulk.sale_kind, bulk.pack_count) == ("weighted", None)
    assert (bulk.price, bulk.old_price, bulk.unit_price, bulk.unit_price_unit) == (399, 769, 399, "kg")
    assert (bulk.stock, bulk.stock_qty) == ("in_stock", Decimal("3.84"))
    assert "Сільпо" in caplog.text

    responses[search_route(LOCAL, "сир", 1)] = replay_json(200, {"items": [{**products[1], "branchId": OTHER}]})
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.search(store, "сир", 1), clock)


@pytest.mark.parametrize(("title", "display", "kind", "count"), [
    ("Яйце куряче", "1 шт", "piece", 1),
    ("Яйця курячі 10 шт", "6 шт", "packaged", 6),
    ("Яйця курячі, упаковка 1 шт", "1 шт", "packaged", 1),
    ("Яйця курячі, упаковка", "", "packaged", None),
    ("Яйця курячі", "", "unknown", None),
])
async def test_sale_kind_requires_evidence_of_package_contents(silpo, clock, title, display, kind, count):
    provider, store, responses = silpo
    row = {**fixture("product"), "title": title, "ratio": "шт", "displayRatio": display}
    responses[detail_route(LOCAL, 994247)] = replay_json(200, row)
    offer = await run_with_clock(provider.fetch_offer(store, "994247"), clock)
    assert (offer.sale_kind, offer.pack_count) == (kind, count)


async def test_details_keep_zero_stock_and_product_media(silpo, clock):
    provider, store, responses = silpo
    row = fixture("product")
    route = detail_route(LOCAL, 994247)
    responses[route] = replay_json(200, row)
    offer = await run_with_clock(provider.fetch_offer(store, "994247"), clock)
    assert (offer.price, offer.old_price, offer.ean) == (164, None, "4820179685343")
    assert (offer.stock, offer.stock_qty) == ("out_of_stock", 0)
    assert await provider.availability(store, [offer]) == {"silpo:994247": "out_of_stock"}
    assert offer.url == "https://silpo.ua/product/krupa-grechana-sacramento-iadrytsia-shvydkorozvariuvana-994247"
    assert offer.image == "https://images.silpo.ua/products/300x300/6c2b581b-3250-49e3-8f28-33d508421448.png"

    del row["icon"]
    responses[route] = replay_json(200, row)
    assert (await run_with_clock(provider.fetch_offer(store, "994247"), clock)).image is None

    weighted = fixture("search")["items"][1]
    del weighted["weighted"]  # Деталі API не містять цього поля, ознака ціни за кг — ratio.
    responses[detail_route(LOCAL, 861132)] = replay_json(200, weighted)
    assert (await run_with_clock(provider.fetch_offer(store, "861132"), clock)).unit_price == 399


async def test_silpo_promotion_requires_matching_price_and_converts_exclusive_kyiv_end(silpo, clock):
    provider, store, responses = silpo
    row = fixture("product-promotion")
    route = detail_route(LOCAL, row["externalProductId"])

    # У записі є кампанія, але немає її ціни: самі дати не доводять зв'язок.
    responses[route] = replay_json(200, row)
    offer = await run_with_clock(provider.fetch_offer(store, str(row["externalProductId"])), clock)
    assert offer.promo_from is offer.promo_until is None

    [observed] = row["promotionsDetails"]
    matching = {**observed, "price": row["price"], "stopAt": "2026-12-24T22:00:00Z"}
    row["promotionsDetails"] = [{**observed, "price": 1}, matching]
    responses[route] = replay_json(200, row)
    offer = await run_with_clock(provider.fetch_offer(store, str(row["externalProductId"])), clock)
    assert (offer.promo_from, offer.promo_until) == (date(2026, 12, 24), date(2026, 12, 24))

    row["oldPrice"] = None
    responses[route] = replay_json(200, row)
    offer = await run_with_clock(provider.fetch_offer(store, str(row["externalProductId"])), clock)
    assert offer.promo_from is offer.promo_until is None


@pytest.mark.parametrize(("campaigns", "expected"), [
    ([{"startAt": "2026-03-28T22:00:00Z", "stopAt": "2026-03-29T21:00:00Z"}],
     (date(2026, 3, 29), date(2026, 3, 29))),
    ([{"stopAt": "2026-12-24T22:00:00Z"}], (None, date(2026, 12, 24))),
    ([{"startAt": "2026-12-24T00:00:00Z"}], (date(2026, 12, 24), None)),
    ([{"startAt": "2026-12-24T00:00:00", "stopAt": "невідома дата"}], (None, None)),
    ([{"stopAt": "2026-12-24T22:00:00Z"}, {"stopAt": "2026-12-25T22:00:00Z"}], (None, None)),
], ids=["kyiv-dst", "only-end", "only-start", "invalid-dates", "ambiguous-campaign"])
async def test_silpo_reads_only_confirmed_promotion_bounds(silpo, clock, campaigns, expected):
    provider, store, responses = silpo
    row = fixture("product-promotion")
    row["promotionsDetails"] = [{"price": row["price"], **campaign} for campaign in campaigns]
    responses[detail_route(LOCAL, row["externalProductId"])] = replay_json(200, row)
    offer = await run_with_clock(provider.fetch_offer(store, str(row["externalProductId"])), clock)
    assert (offer.price, offer.old_price) == (Decimal("77.82"), Decimal("94.90"))
    assert (offer.promo_from, offer.promo_until) == expected


async def test_buckwheat_photo_and_gtin_use_the_selected_branch(silpo, clock):
    provider, _, responses = silpo
    responses[detail_route(OTHER, 961183)] = replay_json(200, fixture("product-other"))
    stores = await run_with_clock(provider.stores(tuple(CENTER.values()), "Київ"), clock)
    store = next(store for store in stores if store.store_id == OTHER)
    offer = await run_with_clock(provider.fetch_offer(store, "961183"), clock)
    assert (offer.ean, offer.stock, offer.stock_qty) == ("4823096431123", "in_stock", 11)
    assert offer.url == "https://silpo.ua/product/krupa-grechana-sytyi-dvir-iadrytsia-961183"
    assert offer.image == "https://images.silpo.ua/products/300x300/fffea958-ffcf-450f-bbca-1a143b084c31.png"


async def test_empty_catalog_is_not_a_missing_product(silpo, clock):
    provider, store, responses = silpo
    responses.update({
        search_route(LOCAL, "невідомий товар", 1): replay_json(200, {"items": []}),
        detail_route(LOCAL, 961183): replay_json(200, fixture("product-default")),
        detail_route(LOCAL, 999999999999): replay_json(404, {"code": 404, "message": "entity.not_found"}),
        detail_route(LOCAL, 994247): TimeoutError(),
        control(LOCAL): catalog_ready(LOCAL),
    })
    assert await run_with_clock(provider.search(store, "невідомий товар", 1), clock) == []
    for ref in ("961183", "999999999999"):
        assert await run_with_clock(provider.fetch_offer(store, ref), clock) is None
    with pytest.raises(ProviderError, match="unavailable"):
        await run_with_clock(provider.fetch_offer(store, "994247"), clock)

    responses[control(LOCAL)] = replay_json(200, {"items": []})
    with pytest.raises(ProviderError, match="unavailable"):
        await run_with_clock(provider.search(store, "невідомий товар", 1), clock)
    with pytest.raises(ProviderError, match="unavailable"):
        await run_with_clock(provider.fetch_offer(store, "961183"), clock)


async def test_search_binds_guest_rating_to_the_returned_product(silpo, clock):
    provider, store, responses = silpo
    rated, unrated, *other = fixture("search-milk")["items"]
    rated.update(guestProductRating=4.8, guestProductRatingCount=176)
    responses[search_route(LOCAL, "молоко", 3)] = replay_json(200, {"items": [rated, unrated, *other]})

    first, second, third = await run_with_clock(provider.search(store, "молоко", 3), clock)

    assert first.product_key == "silpo:837449"
    assert first.review is not None
    assert (first.review.mean, first.review.count) == (Decimal("4.8"), 176)
    assert second.review is None
    assert third.review is None


@pytest.mark.parametrize(("fields", "expected"), [
    ({"guestProductRating": 1, "guestProductRatingCount": 1}, (Decimal("1"), 1)),
    ({"guestProductRating": 5, "guestProductRatingCount": 2}, (Decimal("5"), 2)),
    ({"guestProductRating": 4.8, "reviewCount": 176}, None),
    ({"guestProductRating": None, "guestProductRatingCount": 176}, None),
    ({"guestProductRating": 5, "guestProductRatingCount": 0}, None),
    ({"guestProductRating": 5, "guestProductRatingCount": -1}, None),
    ({"guestProductRating": 5, "guestProductRatingCount": 2.5}, None),
    ({"guestProductRating": 5, "guestProductRatingCount": "176"}, None),
    ({"guestProductRating": 5, "guestProductRatingCount": True}, None),
    ({"guestProductRating": True, "guestProductRatingCount": 1}, None),
    ({"guestProductRating": float("nan"), "guestProductRatingCount": 1}, None),
    ({"guestProductRating": float("inf"), "guestProductRatingCount": 1}, None),
    ({"guestProductRating": 0.9, "guestProductRatingCount": 1}, None),
    ({"guestProductRating": 5.1, "guestProductRatingCount": 1}, None),
])
async def test_details_require_a_valid_guest_rating_and_vote_count(silpo, clock, fields, expected):
    provider, store, responses = silpo
    row = {**fixture("product-milk"), **fields}
    responses[detail_route(LOCAL, 951611)] = replay_json(200, row)

    offer = await run_with_clock(provider.fetch_offer(store, "951611"), clock)

    assert offer.product_key == "silpo:951611"
    assert offer.price == Decimal("77.99")
    assert (None if offer.review is None else (offer.review.mean, offer.review.count)) == expected


async def test_selection_skips_empty_silpo_catalog(open_client, postgres_dsn, clock):
    responses = {**catalog(), control(LOCAL): replay_json(200, {"items": []}), control(OTHER): catalog_ready(OTHER)}
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(responses))
    assert {"id": "silpo", "name": "Сільпо"} in await body(client, "GET", "/api/chains")
    result = await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["silpo"]}))
    assert "silpo" not in result["missing"]
    store, = [store for store in result["stores"] if store["chain"] == "silpo"]
    assert store["store_id"] == OTHER
    assert store["address"] == "пл. Спортивна, 1А"
    assert store["distance_km"] < 5


async def test_first_scan_does_not_backfill_declared_promotional_dates(open_client, postgres_dsn, clock):
    clock.advance(datetime(2026, 12, 24, 6, tzinfo=UTC) - clock.now())
    row = fixture("product-promotion")
    [campaign] = row["promotionsDetails"]
    campaign.update(price=row["price"], startAt="2026-12-14T00:00:00Z")
    route = detail_route(LOCAL, row["externalProductId"])
    responses = {
        **catalog(), control(LOCAL): catalog_ready(LOCAL), control(OTHER): catalog_ready(OTHER),
        search_route(LOCAL, "лимон", 20): replay_json(200, {"items": [row]}), route: replay_json(200, row),
    }
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(responses), scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["silpo"]}))
    last = await wait_for_scan(client)
    clock.advance(timedelta(seconds=1))
    found = await body(client, "GET", "/api/search?q=лимон&chain=silpo&limit=20")
    offer, = found["offers"]
    assert (offer["promo_from"], offer["promo_until"]) == ("2026-12-14", "2026-12-30")
    key = offer["product_key"]
    await body(client, "POST", "/api/watchlist", json={"kind": "product", "product_key": key})
    last = await scan(client, clock, last)
    watch, = await body(client, "GET", "/api/watchlist")
    assert (watch["best"]["promo_from"], watch["best"]["promo_until"]) == ("2026-12-14", "2026-12-30")
    history = await body(client, "GET", "/api/history", params={"product_key": key})
    point, = history["points"]
    assert (point["day"], point["price"]) == ("2026-12-24", 77.82)
    assert not {"promo_from", "promo_until"} & point.keys()

    last = await scan(client, clock, last)
    watch, = await body(client, "GET", "/api/watchlist")
    assert (watch["best"]["promo_from"], watch["best"]["promo_until"]) == ("2026-12-14", "2026-12-30")
    repeated = await body(client, "GET", "/api/history", params={"product_key": key})
    observed, = repeated["points"]
    assert datetime.fromisoformat(observed["seen_at"]) > datetime.fromisoformat(point["seen_at"])
    assert observed == {**point, "seen_at": observed["seen_at"]}

    responses[route] = replay_json(200, {**row, "oldPrice": None})
    await scan(client, clock, last)
    watch, = await body(client, "GET", "/api/watchlist")
    assert watch["best"]["promo_from"] is watch["best"]["promo_until"] is None


async def test_scans_keep_zero_stock_price_and_do_not_reselect_after_one_empty_catalog(open_client, postgres_dsn, clock):
    row = fixture("product")
    route = detail_route(LOCAL, 994247)
    responses = {**catalog(), control(LOCAL): catalog_ready(LOCAL), control(OTHER): catalog_ready(OTHER),
                 search_route(LOCAL, "гречка", 20): replay_json(200, {"items": [row]}),
                 route: replay_json(200, {**row, "displayRatio": "8×100г"})}
    client = await open_ready(open_client, postgres_dsn, ReplayTransport(responses), scan_times=("01:00",))
    result = await drive(clock, body(client, "POST", "/api/settings", json={
        **CENTER, "chains": ["silpo"], "radius_km": 1.1, "radius_overrides": {"silpo": 5},
    }))
    assert result["stores"][0]["store_id"] == LOCAL
    last = await wait_for_scan(client)
    clock.advance(timedelta(seconds=1))
    found = await body(client, "GET", "/api/search?q=гречка&chain=silpo&limit=20")
    offer, = found["offers"]
    key = offer["product_key"]
    await body(client, "POST", "/api/watchlist", json={"kind": "product", "product_key": key})
    last = await scan(client, clock, last)
    history = await body(client, "GET", "/api/history", params={"product_key": key})
    assert history["scope_id"] == LOCAL and history["points"][0]["price"] == 164
    watched, = await body(client, "GET", "/api/watchlist")
    assert watched["best"]["stock"] == "out_of_stock"
    # Вхід калькуляції читає кеш після HTTP-сканування, без повторного пошуку.
    database = client.app[DATABASE]
    stores = await database.selected_stores(["silpo"])
    cached = (await database.plan_offers([key], stores, {"silpo": "store"}))["silpo", LOCAL, key]
    assert (cached.sale_kind, cached.pack_count, cached.size_value, cached.size_unit) == ("packaged", 8, 800, "g")

    responses[route] = replay_json(404, {"code": 404, "message": "entity.not_found"})
    responses[control(LOCAL)] = replay_json(200, {"items": []})
    for expected in (LOCAL, LOCAL, OTHER):
        last = await drive(clock, scan(client, clock, last))
        assert (await body(client, "GET", "/api/stores"))["stores"][0]["store_id"] == expected
        assert (await health(client))["providers"]["silpo"] == {"kind": "unavailable"}
