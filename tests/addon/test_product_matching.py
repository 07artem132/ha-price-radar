from datetime import datetime, timedelta
from decimal import Decimal
from urllib.parse import urlencode

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.reference.storage import ReferencePoint, write_page
from price_radar.app.server import DATABASE, SCHEDULER
from test_atb import FIXTURES as ATB_FIXTURES, replay as atb_replay, search_url as atb_search_url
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
    evaluated = await drive(clock, body(client, "GET", "/api/search",
        params={"q": "гречка", "chains": "silpo,novus", "evaluate": "true"}))
    assert {row["product_key"]: row["evaluation"]["verdict"] for row in evaluated["offers"]} == {
        NOVUS_KEY: "normal", SILPO_KEY: "normal", f"novus:{unrelated['ean']}": "normal",
    }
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
    watched, = await body(client, "GET", "/api/watchlist")
    assert watched["best"]["product_key"] == NOVUS_KEY
    match, = watched["matches"]
    assert match == {key: deals["offer"][key] for key in ("product_key", "title", "url", "image")}
    history = await body(client, "GET", "/api/history", params={"product_key": NOVUS_KEY})
    assert len(history["points"]) == 1 and history["points"][0]["price"] == 80
    assert {key: history[key] for key in ("product_key", "title", "url", "image")} == match

    responses[("GET", f"{ROOT}{NOVUS}/products/0{GTIN}/")] = replay_json(
        200, {"product": {**novus, "in_stock": False}})
    last = await scan(client, clock, last)
    assert (await body(client, "GET", "/api/deals"))["deals"] == []
    assert (await body(client, "GET", "/api/watchlist"))[0]["best"]["product_key"] == SILPO_KEY
    latest = await body(client, "GET", "/api/history", params={"product_key": NOVUS_KEY})
    updated, = latest["points"]
    original, = history["points"]
    assert datetime.fromisoformat(updated["seen_at"]) > datetime.fromisoformat(original["seen_at"])
    assert updated == {**original, "seen_at": updated["seen_at"]}

    await request(client, "POST", f"/api/watchlist/{watch['id']}/reject",
                  json={"product_key": NOVUS_KEY}, status=204)
    clock.advance(timedelta(days=7))
    await drive(clock, wait_for_scan(client, last))
    retained = await body(client, "GET", "/api/history", params={"product_key": NOVUS_KEY})
    assert retained["points"] == latest["points"]
    watched, = await body(client, "GET", "/api/watchlist")
    assert watched["best"]["product_key"] == SILPO_KEY
    assert watched["matches"] == []

    responses[novus_search(GTIN)] = replay_json(503, {})
    partial = await drive(clock, body(client, "GET", "/api/compare", params={"product_key": SILPO_KEY}))
    assert [row["product_key"] for row in partial["offers"]] == [SILPO_KEY]
    assert partial["errors"] == {"novus": {"kind": "unavailable"}}


async def test_atb_without_ean_matches_compatible_packs_and_changes_verdict(open_client, postgres_dsn, clock):
    _, _, responses, _ = atb_replay(clock)
    silpo = {**fixture("product-other"), "title": "Молоко Галичина 2,5% 950г", "brandTitle": None,
             "price": 50, "displayRatio": "950г"}
    listing = {key: value for key, value in silpo.items() if key != "barcodes"}
    responses.update({**catalog(), control(OTHER): catalog_ready(OTHER),
                      search_route(OTHER, "молоко", 20): replay_json(200, {"items": [listing]}),
                      detail_route(OTHER, 961183): replay_json(200, silpo)})
    # Контрфактичні товари у форматі записаної картки АТБ.
    card = (ATB_FIXTURES / "search.html").read_text(encoding="utf-8")
    card = card.replace("Ічня", "Галичина").replace(
        "Молоко 300г Галичина згущене з цукром та какао",
        "Молоко 950 г Галичина ультрапастеризоване 2,5%",
    )
    route = "GET", atb_search_url("молоко галичина")

    def atb_offer(price, size="950 г"):
        html = card.replace("69.50", price).replace("950 г", size)
        responses[route] = HttpResponse(200, html.encode(), {})
        responses[("GET", atb_search_url("97606"))] = responses[route]

    atb_offer("70.00")
    transport = ReplayTransport(responses)
    client = await open_ready(open_client, postgres_dsn, transport, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["silpo", "atb"],
        "radius_km": 15, "store_overrides": {"silpo": OTHER, "atb": "1262"}}))
    last = await wait_for_scan(client)
    found = await drive(clock, body(client, "GET", "/api/search", params={"q": "молоко", "chain": "silpo"}))
    assert [row["product_key"] for row in found["offers"]] == [SILPO_KEY]

    async def compared():
        return (await drive(clock, body(client, "GET", "/api/compare",
                                       params={"product_key": SILPO_KEY})))["offers"]

    baseline = await compared()
    assert [row["product_key"] for row in baseline] == [SILPO_KEY, "atb:97606"]
    assert baseline[0]["evaluation"]["verdict"] == "good"

    atb_offer("35.00", "1,5 кг")
    assert [row["product_key"] for row in await compared()] == [SILPO_KEY]

    atb_offer("35.00", "960 г")
    cheap, same = await compared()
    assert [cheap["product_key"], same["product_key"]] == ["atb:97606", SILPO_KEY]
    assert same["evaluation"]["verdict"] == "normal"
    assert "cheaper_elsewhere" in same["evaluation"]["flags"]

    watch = await body(client, "POST", "/api/watchlist", json={"product_key": SILPO_KEY})
    assert await body(client, "POST", "/api/scan") == {"started": True}
    await wait_for_scan(client, last, clock=clock)
    watched, = await body(client, "GET", "/api/watchlist")
    assert watched["best"]["product_key"] == "atb:97606"
    assert watched["best"]["stock"] == "in_stock"

    # Переходимо до стеження АТБ: GTIN може позичатися лише від чинного відповідника Сільпо.
    await request(client, "DELETE", f"/api/watchlist/{watch['id']}", status=204)
    watch = await body(client, "POST", "/api/watchlist", json={"product_key": "atb:97606"})
    db = client.app[DATABASE]
    work = await client.app[SCHEDULER].catalog.runs.collection_work()
    async with work.transaction():
        await db.sync_watch_matches(work.scope)
    evaluations = [row["evaluation"] for row in await compared()]
    async with db.acquire() as conn:
        result = await write_page(conn, (ReferencePoint(
            "pereplata", "atb", GTIN, "city:kyiv", "unknown", clock.today(), Decimal("12.34"),
            region="Київ", source_url=f"https://pereplata.com.ua/ai/ean/{GTIN}?city=kyiv", fetched_at=clock.now(),
        ),))
        assert result.written == 1
    params = {"product_key": "atb:97606"}
    history = await body(client, "GET", "/api/history", params=params)
    series, = history["reference"]
    assert (series["chain"], series["via_match"], series["points"][0]["price"]) == ("atb", True, 12.34)
    assert [row["evaluation"] for row in await compared()] == evaluations
    await request(client, "POST", f"/api/watchlist/{watch['id']}/reject",
                  json={"product_key": SILPO_KEY}, status=204)
    assert await body(client, "GET", "/api/history", params=params) == {**history, "reference": []}
