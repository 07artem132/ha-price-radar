from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.http import HttpResponse
from price_radar.app.listex import Listex
from price_radar.app.panel import create_panel
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, HTTP, MATCHING

from test_listex import PRODUCT, ROBOTS, SEARCH, listex_responses
from test_price_collection import Catalogue, METRO, OTHER
from test_product_panel import PREFIX
from test_product_panel_filters import catalog_get, metro_offer
from test_product_panel_search import MILK, configure, search, set_enabled
from test_providers import replay_json
from test_silpo import LOCAL, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_store_discovery import body, drive

PATH = "/products/reviews"
GTIN = "4820272180196"


def ingress(api, clock, tmp_path):
    accounts, db = api.app[ACCOUNTS], api.app[DATABASE]
    manager = LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path)
    return TestClient(TestServer(create_panel(
        manager, accounts, db, allowed_peer="127.0.0.1", matching=api.app[MATCHING],
        discovery=api.app[DISCOVERY], clock=clock, listex=Listex(api.app[HTTP], clock),
    )))


def review_request(row):
    return {field: row[field] for field in ("chain", "store_id", "product_key", "group_key")}


async def review(panel, body, *, status=200):
    async with panel.post(PATH, headers=PREFIX, json=body) as reply:
        assert reply.status == status, await reply.text()
        assert reply.headers["Cache-Control"] == "no-store"
        return await reply.json()


async def test_only_explicit_ingress_sends_a_verified_canonical_gtin(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    catalogue.responses.update(listex_responses())
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    now = clock.now()
    valid = metro_offer(now, "valid", 40, ean=f"0{GTIN}")
    invalid = replace(valid, product_id="invalid", ean=GTIN[:-1] + "7")
    stale_at = now - timedelta(days=2)
    stale = replace(valid, product_id="stale", seen_at=stale_at)
    unavailable = replace(valid, product_id="unavailable", stock="out_of_stock")
    for offer in (valid, invalid, stale, unavailable):
        await db.record_observation(offer, offer.seen_at)

    async with ingress(api, clock, tmp_path) as panel:
        baseline = len(catalogue.transport.requests)
        grid = {row["product_key"]: row for row in (await catalog_get(panel))["offers"]}
        body = review_request(grid[valid.product_key])
        assert grid[valid.product_key]["review"] is None
        assert catalogue.transport.requests[baseline:] == []
        await review(panel, {**body, "gtin": GTIN}, status=400)
        await review(panel, {**body, "url": PRODUCT}, status=400)
        await review(panel, {**body, "group_key": "gtin:" + "0" * 64}, status=404)
        await review(panel, {**body, "store_id": OTHER}, status=409)
        await review(panel, review_request(grid[invalid.product_key]), status=404)
        await review(panel, {**body, "product_key": stale.product_key}, status=404)
        await review(panel, {**body, "product_key": unavailable.product_key}, status=404)
        async with panel.get(PATH, headers=PREFIX) as reply:
            assert reply.status == 405
        async with panel.post(PATH, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"}, json=body) as reply:
            assert reply.status == 403
        async with api.post(PATH, json=body) as reply:
            assert reply.status == 404
        await set_enabled(api, False)
        await review(panel, body, status=403)
        await set_enabled(api, True)
        assert catalogue.transport.requests[baseline:] == []

        result = await drive(clock, review(panel, body))
        payload = result["review"]
        observed = datetime.fromisoformat(payload["observed_at"])
        assert now <= observed <= clock.now()
        assert result == {"review": {"source": "Listex", "mean": 5, "count": 1,
                                      "observed_at": payload["observed_at"]}}
        assert catalogue.transport.requests[baseline:] == [("GET", url) for url in (ROBOTS, SEARCH, PRODUCT)]
        assert {row["product_key"]: row for row in (await catalog_get(panel))["offers"]}[valid.product_key]["review"] is None

        catalogue.responses["GET", SEARCH] = HttpResponse(200, b'<div class="catalog__grid-view"></div>',
                                                            {"Content-Type": "text/html"})
        assert await drive(clock, review(panel, body)) == {"review": None}
        catalogue.responses["GET", SEARCH] = HttpResponse(403, b"", {"Content-Type": "text/html"})
        assert await drive(clock, review(panel, body, status=503)) == {"error": "reviews_unavailable"}
        assert catalogue.transport.requests[baseline + 3:] == [("GET", SEARCH), ("GET", SEARCH)]


async def test_search_grant_is_variant_specific_and_expires(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    route = search_route(LOCAL, MILK, 20)
    milk = {**fixture("product"), "title": "Тестове молоко 900 г", "displayRatio": "900г", "stock": 3,
            "barcodes": [GTIN]}
    catalogue.responses.update({**catalog(), control(LOCAL): catalog_ready(LOCAL), **listex_responses()})
    catalogue.responses[route] = replay_json(200, {"items": [milk]})
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, chains=["silpo"], store_overrides={"silpo": LOCAL})
    async with ingress(api, clock, tmp_path) as panel:
        start = len(catalogue.transport.requests)
        initial = await drive(clock, search(panel, {"query": MILK}))
        row, = initial["offers"]
        body = review_request(row)
        await review(panel, body, status=404)
        await review(panel, {**body, "search_token": "x" * 32}, status=404)
        assert catalogue.transport.requests[start:] == [route]
        original = {**body, "search_token": initial["refresh_token"]}
        assert (await drive(clock, review(panel, original)))["review"]["source"] == "Listex"
        assert catalogue.transport.requests[start:] == [route, *(("GET", url) for url in (ROBOTS, SEARCH, PRODUCT))]

        catalogue.responses[route] = replay_json(200, {"items": [
            {**milk, "title": "Тестове молоко 500 г", "displayRatio": "500г"},
        ]})
        newer = await drive(clock, search(panel, {"query": MILK}))
        new_body = review_request(newer["offers"][0])
        assert new_body["group_key"] != body["group_key"]
        after_search = len(catalogue.transport.requests)
        await review(panel, original, status=404)
        await review(panel, {**new_body, "search_token": initial["refresh_token"]}, status=404)
        clock.advance(timedelta(hours=24))
        await review(panel, {**new_body, "search_token": newer["refresh_token"]}, status=404)
        assert catalogue.transport.requests[after_search:] == []


async def test_external_result_is_discarded_when_the_variant_changes_in_flight(open_client, postgres_dsn, clock, tmp_path):
    catalogue = Catalogue()
    responses = listex_responses()
    catalogue.responses.update(responses)
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    old = replace(metro_offer(clock.now(), "sku", 40, ean=GTIN), title="Молоко 900 г",
                  size_value=Decimal(900), size_unit="g")
    await db.record_observation(old, old.seen_at)

    async def change_variant():
        now = clock.now()
        await db.record_observation(replace(old, title="Молоко 500 г", size_value=Decimal(500), seen_at=now), now)
        return responses["GET", PRODUCT]

    async with ingress(api, clock, tmp_path) as panel:
        offer, = (await catalog_get(panel))["offers"]
        body = review_request(offer)
        catalogue.responses["GET", PRODUCT] = change_variant()
        assert await drive(clock, review(panel, body, status=404)) == {"error": "invalid_product"}
        newer, = (await catalog_get(panel))["offers"]
        assert newer["group_key"] != body["group_key"]


async def test_assistant_fresh_reviews_are_variant_specific_and_external_is_opt_in(
    open_client, postgres_dsn, clock, tmp_path,
):
    catalogue = Catalogue()
    listing = {**fixture("product"), "title": "Молоко тестове 840 г", "displayRatio": "840г", "stock": 3,
               "barcodes": [GTIN], "guestProductRating": 4.6, "guestProductRatingCount": 32}
    key = "silpo:994247"
    lookup = detail_route(LOCAL, 994247)
    catalogue.responses.update({
        **catalog(), control(LOCAL): catalog_ready(LOCAL), **listex_responses(),
        search_route(LOCAL, MILK, 20): replay_json(200, {"items": [listing, {
            **listing, "externalProductId": 994248, "barcodes": [], "guestProductRatingCount": 0,
        }]}), lookup: replay_json(200, listing),
    })
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalogue, chains=["silpo"], store_overrides={"silpo": LOCAL})
    params = {"product_key": key, "review_source": "listex"}

    async def compare():
        return await drive(clock, body(api, "GET", "/api/compare", params=params))

    def external():
        return [url for _, url in catalogue.transport.requests if url.startswith("https://listex.info/")]

    search_result = await drive(clock, body(api, "GET", "/api/search", params={"q": MILK, "evaluate": "true"}))
    first, second = search_result["offers"]
    assert first["review"] == {"source": "silpo", "mean": 4.6, "count": 32,
                               "observed_at": first["seen_at"], "scale": 5}
    assert second["review"] is None
    basic = await drive(clock, body(api, "GET", "/api/compare", params={"product_key": key}))
    assert basic["offers"][0]["review"]["count"] == 32 and "independent_review" not in basic
    for bad in ({"q": MILK, "review_source": "listex"}, {**params, "gtin": GTIN}, {**params, "url": PRODUCT}):
        assert (await api.get("/api/compare", params=bad)).status == 400
    catalogue.responses[lookup] = replay_json(200, {**listing, "stock": 0})
    assert (await compare())["independent_review"]["status"] == "unverified"
    catalogue.responses[lookup] = replay_json(200, {**listing, "barcodes": []})
    assert (await compare())["independent_review"]["status"] == "unverified"
    assert external() == []

    catalogue.responses[lookup] = replay_json(200, listing)
    rated = await compare()
    checked = rated["independent_review"]
    assert external() == [ROBOTS, SEARCH, PRODUCT]
    assert checked["status"] == "found" and checked["for_product_key"] == key
    assert checked["review"] == {"source": "Listex", "mean": 5, "count": 1, "scale": 5,
                                 "observed_at": checked["review"]["observed_at"]}
    assert rated["offers"][0]["review"]["count"] == 32

    async def new_package():
        now = clock.now()
        changed = replace(metro_offer(now, "994247", 55, ean=GTIN), chain="silpo", store_id=LOCAL,
                          title="Молоко тестове 500 г", size_value=Decimal(500), size_unit="g")
        await api.app[DATABASE].record_observation(changed, now)
        return listex_responses()["GET", PRODUCT]

    catalogue.responses["GET", PRODUCT] = new_package()
    changed = (await compare())["independent_review"]
    assert changed["status"] == "changed" and "review" not in changed
    catalogue.responses["GET", PRODUCT] = HttpResponse(
        200, f'<script type="application/ld+json">{{"@type":"Product","gtin13":"{GTIN}"}}</script>'.encode(),
        {"Content-Type": "text/html"},
    )
    assert (await compare())["independent_review"]["status"] == "no_rating"
    catalogue.responses["GET", PRODUCT] = HttpResponse(403, b"", {})
    failed = await compare()
    assert failed["independent_review"]["status"] == "unavailable"
    assert failed["offers"][0]["price"] == listing["price"]
