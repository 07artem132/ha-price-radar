from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from price_radar.app.product_identity import ProductIdentity
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE, DISCOVERY

from test_price_collection import Catalogue, MEGAMARKET, METRO, OTHER, request
from test_product_panel import PATH, PREFIX
from test_product_panel_search import configure, ingress, search, zakaz_search
from test_providers import replay_json
from test_store_discovery import drive


def metro_offer(now, sku, price, **kwargs):
    return Offer("metro", METRO, "store", sku, "Тестова крупа", Decimal(price),
                 "https://example.invalid/product", "in_stock", now, **kwargs)


async def seed_history(db, offer, today, *, previous=100, days=14, **kwargs):
    for offset in range(days, 0, -1):
        seen = today - timedelta(days=offset)
        await db.record_observation(replace(offer, seen_at=seen, price=Decimal(previous), old_price=None), seen, **kwargs)


async def update_policy(api, **values):
    policy = (await request(api, "GET", "/api/settings"))["policy"]
    await request(api, "POST", "/api/settings", json={"policy": {
        "schema_version": policy["schema_version"], "revision": policy["revision"], "values": values,
    }})


async def catalog_get(panel, *, status=200, **filters):
    async with panel.get(PATH, headers=PREFIX, params=filters) as response:
        assert response.status == status, await response.text()
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json() if status == 200 else None


async def test_filters_continue_past_empty_bounded_batch_and_keep_full_coverage(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog, chains=["metro", "megamarket"],
                    store_overrides={"metro": METRO, "megamarket": MEGAMARKET})
    db = api.app[DATABASE]
    now = clock.now()
    for idx in range(48):
        await db.record_observation(metro_offer(now, f"sku{idx:02d}", 100, category="Крупи"), now)
    chosen = metro_offer(now, "zzz", 65, category="Бобові")
    await seed_history(db, chosen, now)
    await db.record_observation(chosen, now)
    other = replace(chosen, chain="megamarket", store_id=MEGAMARKET, category="Макарони")
    await db.record_observation(other, now)
    await db.record_observation(replace(chosen, product_id="unknown", category="Невидима", stock="unknown"), now)
    private = replace(chosen, product_id="private", category="Акаунтна", seen_at=now - timedelta(days=3))
    await db.record_observation(private, private.seen_at)
    await db.record_observation(replace(private, seen_at=now), now, from_mcp=True)
    baseline = catalog.transport.requests.copy()
    async with ingress(api, clock, tmp_path) as panel:
        first = await catalog_get(panel, chain="metro", deal="good")
        assert first["offers"] == [] and first["next_cursor"]
        assert first["categories"] == ["Бобові", "Крупи", "Макарони"]
        assert {row["chain"]: row["chain_name"] for row in first["stores"]} == {
            "metro": "МЕТРО", "megamarket": "Мегамаркет",
        }
        await catalog_get(panel, status=409, chain="metro", deal="fake", cursor=first["next_cursor"])
        second = await catalog_get(panel, chain="metro", deal="good", cursor=first["next_cursor"])
        assert second["next_cursor"] is None
        offer, = second["offers"]
        assert (offer["product_key"], offer["category"], offer["discount"]["verdict"]) == (
            "metro:zzz", "Бобові", "great",
        )
        by_category = await catalog_get(panel, category="Бобові")
        assert [row["product_key"] for row in by_category["offers"]] == ["metro:zzz"]
        assert by_category["next_cursor"] is None
        empty = await catalog_get(panel, chain="megamarket", category="Бобові")
        assert empty["offers"] == [] and empty["next_cursor"] is None and empty["coverage"] == "known"
        await update_policy(api, min_real_discount_overrides={"metro": 50})
        assert (await catalog_get(panel, chain="metro", deal="good"))["filter_context"] != first["filter_context"]
        await catalog_get(panel, status=409, chain="metro", deal="good", cursor=first["next_cursor"])
    assert catalog.transport.requests == baseline


async def test_product_groups_are_stable_across_pages_and_filters(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog, chains=["metro", "megamarket"],
                    store_overrides={"metro": METRO, "megamarket": MEGAMARKET})
    db = api.app[DATABASE]
    now = clock.now()
    milk = replace(metro_offer(now, "milk", 50, brand="Світанок", category="Молоко",
                               size_value=Decimal(900), size_unit="g"),
                   title="Молоко ультрапастеризоване «Світанок» 2,5 % 900 г")
    earlier = now - timedelta(seconds=2)
    peer = replace(milk, chain="megamarket", store_id=MEGAMARKET, product_id="other-milk",
                   title='молоко ультрапастеризоване "Світанок" 2.5% 0,900 кг', price=Decimal(45),
                   seen_at=earlier)
    different_brand = replace(milk, product_id="brand", brand="Діброва",
                              title="Молоко «Діброва» 2,5% ультрапастеризоване")
    different_fat = replace(milk, product_id="fat", title=milk.title.replace("2,5", "3,2"))
    different_type = replace(milk, product_id="type", title=milk.title.replace("ультрапастеризоване", "пастеризоване"))
    gtin = "4006381333931"
    coded = replace(milk, product_id="code", ean=gtin)
    coded_peer = replace(peer, product_id="same-code", ean=f"0{gtin}", title="UHT Світанок 900 г")
    other_gtin = replace(milk, product_id="different-code", ean="5901234123457")
    invalid_gtin = replace(milk, product_id="invalid-code", ean="4006381333930")
    different_size = replace(coded, product_id="size", title=milk.title.replace("900", "950"), size_value=Decimal(950))
    different_unit = replace(coded, product_id="unit", title=milk.title.replace("900 г", "900 мл"), size_unit="ml")
    multipack = replace(coded, product_id="multipack", title=milk.title.replace("900 г", "2×450 г"), pack_count=2)
    unknown_brand = replace(milk, product_id="unknown-brand", brand=None)
    for offer in (milk, peer, different_brand, different_fat, different_type, coded, coded_peer, other_gtin,
                  invalid_gtin, different_size, different_unit, multipack, unknown_brand):
        await db.record_observation(offer, offer.seen_at)
    for idx in range(24):
        await db.record_observation(metro_offer(earlier + timedelta(seconds=1), f"filler{idx:02d}", 30),
                                    earlier + timedelta(seconds=1))

    async with ingress(api, clock, tmp_path) as panel:
        first = await catalog_get(panel)
        second = await catalog_get(panel, cursor=first["next_cursor"])
        assert len(first["offers"]) == 24 and second["next_cursor"] is None
        rows = {row["product_key"]: row for row in first["offers"] + second["offers"]}
        left, right = rows[milk.product_key], rows[peer.product_key]
        assert (left["price"], left["store_id"], right["price"], right["store_id"]) == (50, METRO, 45, MEGAMARKET)
        assert left["group_key"] == right["group_key"] == rows[invalid_gtin.product_key]["group_key"]
        assert left["brand"] == right["brand"] == "Світанок"
        assert rows[coded.product_key]["group_key"] == rows[coded_peer.product_key]["group_key"]
        separate = (milk, different_brand, different_fat, different_type, coded, other_gtin, different_size,
                    different_unit, multipack, unknown_brand)
        assert len({rows[offer.product_key]["group_key"] for offer in separate}) == len(separate)
        assert left["family_key"] == right["family_key"] == rows[different_brand.product_key]["family_key"]
        assert left["family_title"] == "Молоко ультрапастеризоване 2,5% · 900 г"
        assert rows[unknown_brand.product_key]["brand"] is None
        assert "Світанок" in rows[unknown_brand.product_key]["family_title"]
        for variant in (different_fat, different_type, different_size, different_unit, multipack, unknown_brand):
            assert rows[variant.product_key]["family_key"] != left["family_key"]
        filtered = await catalog_get(panel, chain="megamarket", category="Молоко")
        assert {row["product_key"]: row["group_key"] for row in filtered["offers"]} == {
            peer.product_key: right["group_key"],
            coded_peer.product_key: rows[coded.product_key]["group_key"],
        }


async def test_product_search_groups_survive_chain_filter_and_refresh(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    shared = {**catalog.product, "ean": "4006381333931", "brand": "Діброва", "weight": 900,
              "title": "Молоко ультрапастеризоване Діброва 2,5% 900 г"}
    catalog.responses[zakaz_search(METRO)] = replay_json(200, {"results": [{**shared, "price": 5000}]})
    catalog.responses[zakaz_search(MEGAMARKET)] = replay_json(200, {"results": [{**shared, "price": 4500}]})
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog, chains=["metro", "megamarket"],
                    store_overrides={"metro": METRO, "megamarket": MEGAMARKET})
    async with ingress(api, clock, tmp_path) as panel:
        result = await drive(clock, search(panel, {"query": "молоко"}))
        metro, mega = sorted(result["offers"], key=lambda row: row["price"], reverse=True)
        assert (metro["price"], metro["store_id"], mega["price"], mega["store_id"]) == (50, METRO, 45, MEGAMARKET)
        assert metro["group_key"] == mega["group_key"]
        assert metro["brand"] == mega["brand"] == "Діброва"
        assert metro["family_key"] == mega["family_key"]
        filtered = await drive(clock, search(panel, {"query": "молоко", "chains": ["metro"]}))
        assert [row["group_key"] for row in filtered["offers"]] == [metro["group_key"]]
        refreshed = await request(panel, "POST", "/products/search/refresh", headers=PREFIX,
                                  json={"token": result["refresh_token"]})
        assert {row["store_id"]: row["group_key"] for row in refreshed["offers"]} == {
            METRO: metro["group_key"], MEGAMARKET: mega["group_key"],
        }


async def test_discount_evidence_uses_exact_public_history_and_live_policy(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    now = clock.now()
    fake = metro_offer(now, "fake", 95, old_price=Decimal(150))
    short = metro_offer(now, "short", 70, old_price=Decimal(150))
    good = metro_offer(now, "good", 80)
    await seed_history(db, fake, now)
    await seed_history(db, short, now, days=3)
    await seed_history(db, replace(short, store_id=OTHER), now)
    for delta in range(4, 15):
        at = now - timedelta(days=delta)
        await db.record_observation(replace(short, seen_at=at, price=Decimal(150)), at, from_mcp=True)
    await seed_history(db, good, now)
    earliest = now - timedelta(days=15)
    await db.record_observation(replace(good, price=Decimal(75), seen_at=earliest), earliest)
    for offer in (fake, short, good):
        await db.record_observation(offer, now)
    async with ingress(api, clock, tmp_path) as panel:
        rows = {row["product_key"]: row["discount"] for row in (await catalog_get(panel))["offers"]}
        assert rows["metro:fake"]["verdict"] == "fake"
        assert rows["metro:fake"]["real_discount"] == 5
        assert rows["metro:fake"]["claimed_discount"] > 36
        assert {"inflated_old_price", "overstated_discount"} <= set(rows["metro:fake"]["flags"])
        assert rows["metro:fake"]["reasons"] and "promotion_evidence" not in rows["metro:fake"]
        assert rows["metro:short"]["verdict"] == "normal"
        assert "short_history" in rows["metro:short"]["flags"]
        assert rows["metro:short"]["history_days"] == 3
        assert rows["metro:good"]["verdict"] == "good" and rows["metro:good"]["claimed_discount"] is None
        await update_policy(api, min_real_discount_overrides={"metro": 25}, promotion_evidence_enabled=True)
        assert (await catalog_get(panel, deal="good"))["offers"] == []
        row, = (await catalog_get(panel, deal="fake"))["offers"]
        evidence = row["discount"].pop("promotion_evidence")
        assert evidence["scope_id"] == METRO
        assert row["discount"] == {**rows["metro:fake"], "min_real_discount": 25}


async def test_search_rechecks_trusted_offers_without_provider_or_history_writes(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    product = {**catalog.product, "price": 8000, "category": "Крупи", "discount": {"status": False}}
    catalog.responses[catalog.search_route(METRO)] = replay_json(200, {"results": [product]})
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    now = clock.now()
    await seed_history(db, metro_offer(now, catalog.ean, 80), now)
    async with ingress(api, clock, tmp_path) as panel:
        result = await drive(clock, search(panel, {"query": "гречка"}))
        row, = result["offers"]
        assert result["categories"] == ["Крупи"] and row["category"] == "Крупи"
        assert result["stores"][0]["chain_name"] == "МЕТРО"
        assert row["discount"]["verdict"] == "great"
        assert (await catalog_get(panel))["offers"] == []
        attempts = catalog.transport.requests.copy()
        clock.advance(timedelta(minutes=30))
        await update_policy(api, min_real_discount_overrides={"metro": 25})
        refresh = "/products/search/refresh"
        token = result["refresh_token"]
        async with panel.post(refresh, headers=PREFIX, json={"token": token}) as response:
            assert response.status == 200 and response.headers["Cache-Control"] == "no-store"
            reread = await response.json()
        altered, = reread["offers"]
        assert altered["discount"]["verdict"] == "normal"
        assert altered["seen_at"] == row["seen_at"]
        assert (await catalog_get(panel))["offers"] == []
        await request(panel, "POST", refresh, status=404, headers=PREFIX, json={"token": "x" * len(token)})
        async with panel.post(refresh, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"},
                              json={"token": token}) as denied:
            assert denied.status == 403
        async with api.post(refresh, headers=PREFIX, json={"token": token}) as missing:
            assert missing.status == 404
        assert catalog.transport.requests == attempts
        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        await request(panel, "POST", refresh, status=409, headers=PREFIX, json={"token": token})
        clock.advance(timedelta(hours=23, minutes=30))
        await request(panel, "POST", refresh, status=404, headers=PREFIX, json={"token": token})


async def test_short_history_requires_fresh_comparable_verified_peer(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog, chains=["metro", "megamarket"],
                    store_overrides={"metro": METRO, "megamarket": MEGAMARKET})
    db = api.app[DATABASE]
    now = clock.now()
    cases = (
        ("valid", "4006381333931", "kg", "in_stock", now + timedelta(minutes=5)),
        ("litres", "5901234123457", "l", "in_stock", None),
        ("unknown", "9780201379624", "kg", "unknown", None),
        ("already-expired", "9783161484100", "kg", "in_stock", now),
        ("invalid", "4006381333930", "kg", "in_stock", None),
    )
    for sku, ean, unit, stock, ends_at in cases:
        main = metro_offer(now, sku, 50, ean=ean, unit_price=Decimal(50), unit_price_unit="kg")
        peer = replace(main, chain="megamarket", store_id=MEGAMARKET,
                       title="Інша назва" if sku == "valid" else main.title,
                       price=Decimal(100), unit_price=Decimal(100), unit_price_unit=unit,
                       stock=stock, promotion_ends_at=ends_at)
        await db.record_observation(main, now)
        await db.record_observation(peer, now)
    same_title = metro_offer(now, "same-title", 50, unit_price=Decimal(50), unit_price_unit="kg")
    similar_peer = replace(same_title, chain="megamarket", store_id=MEGAMARKET,
                           price=Decimal(100), unit_price=Decimal(100))
    await db.record_observation(same_title, now)
    await db.record_observation(similar_peer, now)
    async with ingress(api, clock, tmp_path) as panel:
        page = await catalog_get(panel, chain="metro")
        results = {row["product_key"]: row["discount"] for row in page["offers"]}
        assert results["metro:valid"]["verdict"] == "good"
        assert "cheapest_nearby" in results["metro:valid"]["flags"]
        assert results["metro:valid"]["history_days"] == 0
        for key, discount in results.items():
            if key != "metro:valid":
                assert discount["verdict"] == "normal" and "cheapest_nearby" not in discount["flags"], key
        assert [row["product_key"] for row in (await catalog_get(panel, deal="good"))["offers"]] == ["metro:valid"]
        clock.advance(timedelta(minutes=5))
        assert (await catalog_get(panel, deal="good"))["offers"] == []
        megamarket, = await api.app[DISCOVERY].selected_stores(chains=["megamarket"])
        await db.link_products(ProductIdentity.from_offer(same_title), megamarket, similar_peer, clock.now(),
                               score=Decimal(".9"))
        assert [row["product_key"] for row in (await catalog_get(panel, deal="good"))["offers"]] == [
            "metro:same-title",
        ]
