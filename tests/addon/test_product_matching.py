from datetime import timedelta
from urllib.parse import urlencode

from price_radar.app.http import ReplayTransport
from test_price_collection import fixture as zakaz_fixture
from test_price_collection import request, scan, wait_for_scan
from test_providers import ROOT, replay_json
from test_silpo import OTHER, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_store_discovery import CENTER, body, drive, open_ready

GTIN = "4823096431123"
NOVUS = "482010105"
NOVUS_KEY = f"novus:0{GTIN}"
SILPO_KEY = "silpo:961183"


def novus_search(query):
    return "GET", f"{ROOT}{NOVUS}/products/search/?{urlencode({'q': query})}"


async def test_compare_and_scan_only_share_verified_products(open_client, postgres_dsn, clock):
    silpo = fixture("product-other")
    listing = {key: value for key, value in silpo.items() if key != "barcodes"}
    # Контрфактичні ціна й наявність для реального формату Zakaz, а не знімок каталогу Novus.
    novus = {**zakaz_fixture("product"), "ean": "0" + GTIN, "title": silpo["title"],
             "price": 8000, "weight": 1000, "discount": None, "in_stock": True, "available_for_cart": True}
    unrelated = {**novus, "ean": "04820086630382", "price": 4000, "weight": 500}
    responses = {**catalog(), ("GET", ROOT): replay_json(200, zakaz_fixture("catalog")),
                 control(OTHER): catalog_ready(OTHER),
                 search_route(OTHER, "гречка", 20): replay_json(200, {"items": [listing]}),
                 search_route(OTHER, GTIN, 20): replay_json(200, {"items": [listing]}),
                 detail_route(OTHER, 961183): replay_json(200, silpo),
                 ("GET", f"{ROOT}{NOVUS}/products/0{GTIN}/"): replay_json(200, {"product": novus}),
                 novus_search("гречка"): replay_json(200, {"results": [novus, unrelated]}),
                 novus_search(GTIN): replay_json(200, {"results": [unrelated]})}
    transport = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, transport, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["silpo", "novus"],
        "store_overrides": {"silpo": OTHER, "novus": NOVUS}}))
    last = await wait_for_scan(client)
    found = await drive(clock, body(client, "GET", "/api/search", params={"q": "гречка", "chain": "silpo"}))
    assert [row["product_key"] for row in found["offers"]] == [SILPO_KEY]
    watch = await body(client, "POST", "/api/watchlist", json={"product_key": SILPO_KEY})
    last = await scan(client, clock, last)
    comparisons = await drive(clock, body(client, "GET", "/api/compare", params={"product_key": SILPO_KEY}))
    assert [row["product_key"] for row in comparisons["offers"]] == [SILPO_KEY]
    assert (await body(client, "GET", "/api/deals"))["deals"] == []

    responses[novus_search(GTIN)] = replay_json(200, {"results": [unrelated, novus]})
    last = await scan(client, clock, last)
    assert (await body(client, "GET", "/api/watchlist"))[0]["best"]["product_key"] == SILPO_KEY
    clock.advance(timedelta(days=7))
    last = await drive(clock, wait_for_scan(client, last))
    expected = [(NOVUS_KEY, NOVUS, "good"), (SILPO_KEY, OTHER, "normal")]
    for params in ({"product_key": SILPO_KEY}, {"q": "гречка"}, {"q": "0" + GTIN}):
        matched = (await drive(clock, body(client, "GET", "/api/compare", params=params)))["offers"]
        assert [(row["product_key"], row["store_id"], row["evaluation"]["verdict"]) for row in matched] == expected
        assert "cheaper_elsewhere" in matched[1]["evaluation"]["flags"]
    deals, = (await body(client, "GET", "/api/deals"))["deals"]
    assert deals["offer"]["product_key"] == NOVUS_KEY
    assert "медіан" in deals["message"]
    assert (await body(client, "GET", "/api/watchlist"))[0]["best"]["product_key"] == NOVUS_KEY
    history = await body(client, "GET", "/api/history", params={"product_key": NOVUS_KEY})
    assert len(history["points"]) == 1 and history["points"][0]["price"] == 80

    responses[("GET", f"{ROOT}{NOVUS}/products/0{GTIN}/")] = replay_json(
        200, {"product": {**novus, "in_stock": False}})
    last = await scan(client, clock, last)
    assert (await body(client, "GET", "/api/deals"))["deals"] == []
    assert (await body(client, "GET", "/api/watchlist"))[0]["best"]["product_key"] == SILPO_KEY

    await request(client, "POST", f"/api/watchlist/{watch['id']}/reject",
                  json={"product_key": NOVUS_KEY}, status=204)
    clock.advance(timedelta(days=7))
    await drive(clock, wait_for_scan(client, last))
    retained = await body(client, "GET", "/api/history", params={"product_key": NOVUS_KEY})
    assert retained["points"] == history["points"]
    assert (await body(client, "GET", "/api/watchlist"))[0]["best"]["product_key"] == SILPO_KEY

    responses[novus_search(GTIN)] = replay_json(503, {})
    partial = await drive(clock, body(client, "GET", "/api/compare", params={"product_key": SILPO_KEY}))
    assert [row["product_key"] for row in partial["offers"]] == [SILPO_KEY]
    assert partial["errors"] == {"novus": {"kind": "unavailable"}}
