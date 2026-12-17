from datetime import UTC, datetime, time, timedelta
from decimal import Decimal
from itertools import product

from price_radar.app.clock import KYIV
from price_radar.app.http import ReplayTransport
from price_radar.app.server import DATABASE
from price_radar.app.target_evaluation import cell_key
from price_radar.app.target_list import evaluate_list

import test_eva as eva
from test_price_collection import replay_json, request, wait_for_scan
from test_price_targets import PATH, SETTING, create, policy
from test_store_discovery import CENTER, body, drive, open_ready


NOW = datetime(2026, 1, 1, tzinfo=UTC)


def offer(sku, price, qty=5, *, mode="shelf", fee=None, free_from=None, **size):
    fact = {"product_key": sku, "price": str(price), "stock_qty": str(qty) if qty is not None else None,
            "until": (NOW + timedelta(hours=10)).isoformat(), "size": "500", "size_unit": "g",
            "weighted": False, "pack_count": None, "pickup_mode": mode, **size}
    if fee is not None:
        fact["pickup_mode"] = "online_pickup"
        fact["pickup"] = {"fee": str(fee), "free_from": str(free_from) if free_from is not None else None,
                          "until": (NOW + timedelta(hours=6)).isoformat()}
    return fact


def evaluate(store_facts, amounts, *, node_limit=50000):
    items = [{"watch_id": index, "amount": str(amount), "unit": unit}
             for index, (amount, unit) in enumerate(amounts)]
    stores = [{"chain": chain, "store_id": place} for chain, place in store_facts]
    refs = {cell_key(item["watch_id"], store["chain"], store["store_id"]): [] for item in items for store in stores}
    coverage = {cell_key(index, chain, place): {"reference": [], "facts": facts}
                for (chain, place), rows in store_facts.items() for index, facts in enumerate(rows)}
    record = {"definition": {"kind": "list", "items": items, "stores": stores}, "threshold_cents": 60000}
    return evaluate_list(record, refs, coverage, NOW, lambda: False, node_limit=node_limit)


def test_fixed_basket_matches_complete_small_oracle_and_breaks_ties():
    first, second = ("eva", "eva-329"), ("metro", "west")
    rates = {first: (Decimal(59), Decimal(500)), second: (Decimal(0), None)}
    amounts = [(3, "pcs"), (1, "kg"), (1, "pack")]
    for metro_price, eva_price in product((85, 98, 128), (130, 170, 250)):
        candidates = {
            first: [[offer("a", 45, pack_count=2, fee=59, free_from=500)],
                    [offer("b", eva_price, fee=59, free_from=500)], [offer("c", 90, fee=59, free_from=500)]],
            second: [[offer("d", metro_price, pack_count=3)], [offer("e", 160)], [offer("f", 100)]],
        }
        total, assignment = min((sum(subtotals.values()) + sum(
            rates[shop][0] for shop, subtotal in subtotals.items()
            if subtotal and (rates[shop][1] is None or subtotal < rates[shop][1])), assignment)
            for assignment in product((first, second), repeat=3)
            if (subtotals := {shop: sum(Decimal(candidates[shop][index][0]["price"]) * (
                2 if index == 1 or (shop == first and index == 0) else 1
            ) for index, chosen in enumerate(assignment) if shop == chosen) for shop in (first, second)}))
        evaluation, _ = evaluate(candidates, amounts)
        assert evaluation["amount_uah"] == f"{total:.2f}"
        assert evaluation["stores"] == [{"chain": chain, "store_id": place} for chain, place in sorted(set(assignment))]
    tied = {second: [[offer("d", 45)]], first: [[offer("a", 45)]]}
    assert evaluate(tied, [(1, "pack")])[0]["stores"] == [{"chain": "eva", "store_id": "eva-329"}]


def test_fixed_basket_needs_shared_stock_and_every_alternative():
    shop = ("metro", "west")
    requirements = [(1, "pack"), (1, "pack")]
    exact = {shop: [[offer("a", 45, None), offer("b", 55)], [offer("a", 45, None)]]}
    assert evaluate(exact, requirements)[0]["amount_uah"] == "100.00"
    assert evaluate(exact, requirements, node_limit=3)[0]["issues"] == [{"code": "calculation_limit"}]
    no_stock = {shop: [[offer("a", 45, 1)], [offer("a", 45, 1)]]}
    assert evaluate(no_stock, requirements)[0]["issues"] == [{"code": "insufficient_coverage"}]
    weighted = {shop: [[offer("a", 51, None, weighted=True)]]}
    assert evaluate(weighted, [("0.125", "kg")])[0]["issues"][0]["code"] == "unknown_stock"
    weighted[shop][0][0]["stock_qty"] = "0.250"
    assert evaluate(weighted, [("0.125", "kg")])[0]["amount_uah"] == "6.38"
    eva_shop = ("eva", "eva-329")
    offered = {shop: [[offer("a", 45)]], eva_shop: [[offer("b", 80, mode="online_pickup")]]}
    assert evaluate(offered, [(1, "pack")])[0]["issues"][0]["code"] == "unknown_pickup"
    offered[eva_shop][0] = [{"issue": "collection_error"}]
    assert evaluate(offered, [(1, "pack")])[0]["issues"][0]["code"] == "collection_error"


async def test_fixed_basket_scans_public_offers_pickup_and_one_crossing(open_client, postgres_dsn, clock):
    routes = eva.locations()
    shipping = eva.fixture("shipping")
    terms = next(row for row in shipping["data"]["shipping_methods"] if row["code"] == "pickup_pickup")
    terms.update(min_price=59, min_shipping_price=600)
    refs = ("1354171", "1354172")
    queries = ("шампунь", "крем")

    def set_offer(index, price, qty=10):
        ref = refs[index]
        payload = eva.fixture("product")
        payload["data"]["product"].update(id=ref, name=queries[index], price=price, final_price=price,
                                         stock={"is_in_stock": qty != 0, "qty": qty})
        routes["GET", f"{eva.API}/products/{ref}"] = replay_json(200, payload)

    for index, query in enumerate(queries):
        ref = refs[index]
        set_offer(index, (45, 410)[index])
        routes[eva.search(query, 20)] = replay_json(200, {"results": {"items": [{"id": ref}]}})
        routes["GET", f"{eva.API}/products/{ref}/shipping-info/{eva.CITY_REF}?qty=1"] = replay_json(200, shipping)
    replay = ReplayTransport(routes)
    client = await open_ready(open_client, postgres_dsn, replay, scan_times=("01:00",))
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["eva"]}))
    last = await wait_for_scan(client, timeout=15)
    watches = []
    for query, ref in zip(queries, refs, strict=True):
        found = await drive(clock, body(client, "GET", "/api/search", params={"q": query, "chain": "eva"}))
        assert found["offers"][0]["product_key"] == f"eva:{ref}"
        row = await request(client, "POST", "/api/watchlist", json={"kind": "product", "product_key": f"eva:{ref}"})
        watches.append(row["id"])
    target = await create(client, {"name": "Тижнева закупівля", "kind": "list", "enabled": True,
                                   "threshold_uah": "600", "stores": [{"chain": "eva", "store_id": eva.STORE.store_id}],
                                   "items": [{"watch_id": key, "unit": "pack", "amount": str(qty)}
                                             for key, qty in zip(watches, (3, 1), strict=True)]})
    await policy(client, **{SETTING: True})

    async def scan():
        nonlocal last
        clock.advance(timedelta(seconds=5))
        await request(client, "POST", "/api/scan")
        last = await wait_for_scan(client, last, clock=clock, timeout=15)
        entry, = (await request(client, "GET", PATH))["targets"]
        return entry

    start = await scan()
    assert (start["evaluation"]["status"], start["evaluation"]["amount_uah"]) == ("above", "604.00")
    set_offer(0, 45, qty=0)
    absent = await scan()
    assert absent["evaluation"]["status"] == "incomplete" and "amount_uah" not in absent["evaluation"]
    assert absent["last_complete"]["amount_uah"] == "604.00"
    set_offer(0, 45)
    set_offer(1, 405)
    restored = await scan()
    assert (restored["evaluation"]["status"], restored["evaluation"]["amount_uah"]) == ("at_or_below", "599.00")
    candidate, = (await request(client, "GET", PATH, params={"projection": "candidates"}))["candidates"]
    assert (candidate["target_id"], candidate["kind"], candidate["amount_uah"]) == (target["id"], "list", "599.00")
    assert not {"items", "product_key", "stores"} & candidate.keys()
    assert sum("/shipping-info/" in url for _, url in replay.requests) == len(refs)
    assert sum("search.eva.ua" in url for _, url in replay.requests) == len(refs)
    async with client.app[DATABASE]._connection() as connection:
        assert await connection.fetchval("SELECT count(*) FROM plans") == 0
    midnight = datetime.combine(clock.today() + timedelta(days=1), time(), KYIV)
    assert datetime.fromisoformat(candidate["valid_until"]) == midnight
    clock.advance(midnight - clock.now())
    assert (await request(client, "GET", PATH, params={"projection": "candidates"}))["candidates"] == []
    routes["GET", eva.SHIPPING] = replay_json(200, {"data": {"shipping_methods": []}})
    no_pickup = await scan()
    assert no_pickup["evaluation"]["issues"] == [
        {"code": "unknown_pickup", "watch_id": watches[0], "chain": "eva", "store_id": eva.STORE.store_id},
    ]
    assert no_pickup["last_complete"]["amount_uah"] == "599.00"
