from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.providers.base import Offer, Store

from test_atb import FIXTURES as ATB_FIXTURES, replay as atb_replay, search_url as atb_search_url
from test_price_collection import MEGAMARKET, METRO, fixture as zakaz_fixture, request, wait_for_scan
from test_product_matching import GTIN, NOVUS, SILPO_KEY, novus_search
from test_product_panel import PREFIX
from test_product_panel_search import ingress, zakaz_search
from test_providers import ROOT, replay_json
from test_silpo import OTHER, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_store_discovery import CENTER, drive, open_ready


async def test_comparison_shares_verified_matching_in_selected_stores(open_client, postgres_dsn, clock, tmp_path):
    silpo = {**fixture("product-other"), "title": "Молоко Галичина 2,5% 950г", "brandTitle": None,
             "price": 95, "displayRatio": "950г"}
    listing = {key: value for key, value in silpo.items() if key != "barcodes"}
    exact = {**zakaz_fixture("product"), "ean": "0" + GTIN, "title": "Молоко Галичина 2,5%",
             "price": 8000, "weight": 500, "unit": "pcs", "discount": None,
             "in_stock": True, "available_for_cart": True}
    liters = {**exact, "title": "Молоко Галичина 2,5% 1 л", "price": 100, "weight": None}
    _, _, responses, _ = atb_replay(clock)
    responses.update({
        **catalog(), control(OTHER): catalog_ready(OTHER),
        search_route(OTHER, "молоко", 20): replay_json(200, {"items": [listing]}),
        detail_route(OTHER, 961183): replay_json(200, silpo),
        ("GET", ROOT): replay_json(200, zakaz_fixture("catalog")),
        novus_search(GTIN): replay_json(200, {"results": [exact]}),
        zakaz_search(METRO, GTIN): replay_json(200, {"results": [liters]}),
        zakaz_search(MEGAMARKET, GTIN): replay_json(200, {"results": []}),
    })
    card = (ATB_FIXTURES / "search.html").read_text(encoding="utf-8").replace("Ічня", "Галичина").replace(
        "Молоко 300г Галичина згущене з цукром та какао", "Молоко 960 г Галичина ультрапастеризоване 2,5%",
    )
    responses["GET", atb_search_url("молоко галичина")] = HttpResponse(200, card.encode(), {})
    transport = ReplayTransport(responses)
    api = await open_ready(open_client, postgres_dsn, transport, scan_times=("01:00",))
    await drive(clock, request(api, "POST", "/api/settings", json={
        **CENTER, "chains": ["silpo", "atb", "novus", "metro", "megamarket"], "radius_km": 15,
        "store_overrides": {"silpo": OTHER, "atb": "1262", "novus": NOVUS, "metro": METRO, "megamarket": MEGAMARKET},
    }))
    await wait_for_scan(api)
    found = await drive(clock, request(api, "GET", "/api/search", params={"q": "молоко", "chain": "silpo"}))
    assert [row["product_key"] for row in found["offers"]] == [SILPO_KEY]
    selection = {"chain": "silpo", "store_id": OTHER, "product_key": SILPO_KEY}

    async with ingress(api, clock, tmp_path) as panel:
        async def compare(selected=selection):
            result = await drive(clock, request(panel, "POST", "/products/compare", headers=PREFIX, json=selected))
            return {row["chain"]: row for row in result["rows"]}

        before = len(transport.requests)
        rows = await compare()
        assert detail_route(OTHER, 961183) in transport.requests[before:]
        assert {chain: (row["store_id"], row["status"], row["match"], row["comparable"], row["cheapest"])
                for chain, row in rows.items()} == {
            "silpo": (OTHER, "matched", "source", True, True),
            "novus": (NOVUS, "matched", "exact", True, False),
            "atb": ("1262", "matched", "similar", False, False),
            "metro": (METRO, "matched", "exact", False, False),
            "megamarket": (MEGAMARKET, "no_match", None, False, False),
        }
        assert rows["silpo"]["store_name"]
        assert {chain: (row["offer"]["price"], row["offer"]["size_value"], row["offer"]["size_unit"],
                        row["offer"]["unit_price"], row["offer"]["unit_price_unit"])
                for chain, row in rows.items() if row["offer"] is not None} == {
            "silpo": (95, 950, "g", 100, "kg"), "novus": (80, 500, "g", 160, "kg"),
            "atb": (69.5, 960, "g", 72.4, "kg"), "metro": (1, 1000, "ml", 1, "l"),
        }
        assert rows["atb"]["offer"]["stock"] == "unknown"
        assert rows["megamarket"]["offer"] is None

        original = await drive(clock, request(api, "GET", "/api/compare", params={"product_key": SILPO_KEY}))
        assert {row["product_key"] for row in original["offers"]} == {
            SILPO_KEY, "atb:97606", f"novus:0{GTIN}", f"metro:0{GTIN}",
        }
        assert original["errors"] == {}
        assert all("match" not in row for row in original["offers"])

        # Картка без штрихкоду з однаковою назвою не стає точним збігом без перевірки.
        unrelated = {**listing, "externalProductId": 961184, "price": 1}
        responses[search_route(OTHER, GTIN, 20)] = replay_json(200, {"items": [unrelated, listing]})
        responses[detail_route(OTHER, 961184)] = replay_json(200, {**unrelated, "barcodes": []})
        responses["GET", f"{ROOT}{NOVUS}/products/0{GTIN}/"] = replay_json(200, {"product": exact})
        before = len(transport.requests)
        reversed_rows = await compare({"chain": "novus", "store_id": NOVUS, "product_key": f"novus:0{GTIN}"})
        assert detail_route(OTHER, 961184) in transport.requests[before:]
        assert (reversed_rows["silpo"]["match"], reversed_rows["silpo"]["offer"]["price"]) == ("exact", 95)

        responses[novus_search(GTIN)] = replay_json(200, {"results": [{**exact, "in_stock": False, "price": 10}]})
        responses[zakaz_search(MEGAMARKET, GTIN)] = replay_json(503, {})
        rows = await compare()
        assert rows["megamarket"]["status"] == "error" and rows["megamarket"]["offer"] is None
        assert rows["novus"]["offer"]["stock"] == "out_of_stock" and not rows["novus"]["comparable"]
        assert rows["silpo"]["comparable"] and not any(row["cheapest"] for row in rows.values())

        before = len(transport.requests)
        responses[detail_route(OTHER, 961183)] = replay_json(200, {**silpo, "externalProductId": 1})
        rows = await compare()
        assert rows["silpo"]["status"] == "error" and rows["silpo"]["offer"] is None
        assert not any(row["comparable"] for row in rows.values())
        assert transport.requests[before:] == [detail_route(OTHER, 961183)]

    assert (await request(api, "GET", "/api/history", params={"product_key": SILPO_KEY}))["points"] == []
    assert await request(api, "GET", "/api/watchlist") == []


@pytest.mark.parametrize("invalidity", ["stale", "future", "expired", "no_unit", "zero", "out_of_stock"])
def test_comparison_excludes_invalid_unit_prices_at_the_time_of_response(clock, invalidity):
    from price_radar.app.product_comparison import comparison_payload

    now = clock.now()
    stores = [Store(chain, chain, chain, "", 0, 0) for chain in ("silpo", "metro", "novus")]
    source = Offer("silpo", "silpo", "store", "1", "Джерело", Decimal(12), "", "running_out", now,
                   unit_price=Decimal(12), unit_price_unit="kg")
    cheap = replace(source, chain="metro", store_id="metro", price=Decimal(1), unit_price=Decimal(1))
    cheap = replace(cheap, **{
        "stale": {"seen_at": now - timedelta(hours=24)},
        "future": {"seen_at": now + timedelta(seconds=1)},
        "expired": {"promotion_ends_at": now},
        "no_unit": {"unit_price": None, "unit_price_unit": None},
        "zero": {"price": Decimal(0), "unit_price": Decimal(0)},
        "out_of_stock": {"stock": "out_of_stock"},
    }[invalidity])
    better = replace(source, chain="novus", store_id="novus", price=Decimal(9), unit_price=Decimal(9))
    matches = [(source, "source"), (cheap, "exact"), (better, "exact")]
    rows = comparison_payload(stores, matches, {}, now)["rows"]
    assert [(row["comparable"], row["cheapest"]) for row in rows] == [(True, False), (False, False), (True, True)]
    if invalidity == "no_unit":
        assert rows[1]["offer"]["unit_price"] is None

    invalid_source = replace(cheap, chain="silpo", store_id="silpo")
    rows = comparison_payload(stores, [(invalid_source, "source"), *matches[1:]], {}, now)["rows"]
    assert not any(row["comparable"] or row["cheapest"] for row in rows)
