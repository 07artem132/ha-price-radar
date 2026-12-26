import shutil
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import asyncpg
import pytest
from aiohttp import ServerDisconnectedError

from price_radar.app.db import MIGRATIONS
from price_radar.app.providers.base import Offer
from price_radar.app.quantity_offers import PublicQuantityOffer, QuantityTerm
from price_radar.app.server import DATABASE

from test_plan_api import set_quantity_explanations
from test_price_collection import Catalogue, METRO, OTHER, request, wait_for_scan
from test_product_panel import ingress, products, ready
from test_silpo_account_prices import PRODUCT_KEY, prices
from test_storage import expect_database
from test_store_discovery import drive


def versions(offer):
    return offer["card_version"], offer["package_version"]


async def current_offer(panel):
    offer, = (await products(panel))["offers"]
    return offer


async def points(api, product_key, store=METRO):
    history = await request(api, "GET", "/api/history", params={"product_key": product_key, "store_id": store})
    return history["points"]


async def configure(api, clock, catalog):
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    return await wait_for_scan(api, timeout=15)


async def test_price_only_change_and_retry_keep_the_card(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    last = await configure(api, clock, catalog)
    key = (await drive(clock, catalog.watch(api, clock)))["product_key"]
    route = catalog.detail_route(METRO)

    async def scan():
        nonlocal last
        clock.advance(timedelta(seconds=1))
        assert await request(api, "POST", "/api/scan") == {"started": True}
        last = await wait_for_scan(api, last, clock=clock, timeout=15)

    async with ingress(api, clock, tmp_path) as panel:
        catalog.offer(METRO, price=5000, weight=500, discount={"status": True, "old_price": 6000})
        await scan()
        original = await current_offer(panel)
        assert original["size_value"] == 500
        baseline, = await points(api, key)
        assert (baseline["price"], baseline["old_price"]) == (50, 60)

        catalog.offer(METRO, price=5000, weight=500, discount={"status": True, "old_price": 7000})
        reply = catalog.responses[route]
        catalog.responses[route] = ServerDisconnectedError()
        await scan()
        assert await points(api, key) == [baseline]
        assert (await current_offer(panel))["seen_at"] == original["seen_at"]

        catalog.responses[route] = reply
        await scan()
        updated = await current_offer(panel)
        assert versions(updated) == versions(original)
        assert updated["seen_at"] != original["seen_at"]
        assert await points(api, key) == [{**baseline, "old_price": 70, "seen_at": updated["seen_at"]}]

        await scan()
        latest = await current_offer(panel)
        assert versions(latest) == versions(original)
        assert latest["seen_at"] != updated["seen_at"]
        assert await points(api, key) == [{**baseline, "old_price": 70, "seen_at": latest["seen_at"]}]


async def test_quantity_change_and_other_store_do_not_rewrite_cards(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await configure(api, clock, catalog)
    await set_quantity_explanations(api, True)
    database = api.app[DATABASE]
    now = clock.now()
    base = Offer("metro", METRO, "store", "package", "Гречка", Decimal(50), "https://example.org/groats",
                 "in_stock", now, size_value=Decimal(500), size_unit="g", stock_qty=Decimal(10),
                 sale_kind="packaged", explicit_package=True)
    other = replace(base, store_id=OTHER)

    async def plan():
        return await drive(clock, request(api, "POST", "/api/plan", json={
            "items": [{"product_key": base.product_key, "amount": 3}],
        }))

    async with ingress(api, clock, tmp_path) as panel:
        await database.record_observation_page((base, other), now)
        original = await current_offer(panel)
        assert "quantity_explanations" not in (await plan())["stores"][0]

        quantity = PublicQuantityOffer("Дві покупки, третя одиниця безплатно", (
            QuantityTerm("two_plus_one", "piece", now + timedelta(hours=1), max_bundles=1),
        ))
        conditioned = replace(base, public_quantity=quantity)
        await database.record_observation_page((conditioned,), now)
        result = await plan()
        explanation, = result["stores"][0]["quantity_explanations"]
        assert (explanation["kind"], explanation["bundles"], explanation["remaining"], result["total"]) == (
            "two_plus_one", 1, 0, 150,
        )
        assert versions(await current_offer(panel)) == versions(original)

        renamed = replace(conditioned, title="Гречка добірна")
        await database.record_observation_page((renamed,), now)
        renamed_row = await current_offer(panel)
        assert renamed_row["card_version"] != original["card_version"]
        assert renamed_row["package_version"] == original["package_version"]

        smaller = replace(renamed, size_value=Decimal(450))
        invalid = replace(base, product_id="zz-invalid", unit_price_unit="invalid")
        with pytest.raises(asyncpg.CheckViolationError):
            await database.record_observation_page((smaller, invalid), now)
        assert versions(await current_offer(panel)) == versions(renamed_row)

        await database.record_observation_page((smaller,), now)
        updated = await current_offer(panel)
        assert updated["size_value"] == 450
        assert all(left != right for left, right in zip(versions(updated), versions(renamed_row), strict=True))

        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        previous = await current_offer(panel)
        assert previous["store_id"] == OTHER
        assert (previous["title"], previous["size_value"], versions(previous)) == (
            base.title, 500, versions(original),
        )


async def test_account_price_is_not_public_and_does_not_refresh_public_card(prices, tmp_path):
    await prices.connect()
    prices.provider(503)
    prices.mcp.items = [prices.mcp.matching(basePrice=63.99, available=True)]
    async with ingress(prices.client, prices.clock, tmp_path) as panel:
        await prices.scan()
        assert await prices.history() == [63.99]
        assert (await products(panel))["offers"] == []

        prices.provider(price=58.90, stock=10)
        await prices.scan()
        public = await current_offer(panel)
        assert (public["product_key"], public["price"]) == (PRODUCT_KEY, 58.90)

        prices.provider(503)
        await prices.scan()
        retained = await current_offer(panel)
        assert (retained["price"], retained["seen_at"], versions(retained)) == (
            public["price"], public["seen_at"], versions(public),
        )
        assert await prices.history() == [58.90]


async def test_upgrade_links_legacy_offer_without_inventing_origin_or_packaging(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    key = f"metro:{catalog.ean}"
    now = clock.now()
    previous = tmp_path / "previous"
    previous.mkdir()
    for migration in MIGRATIONS.glob("*.sql"):
        if int(migration.name[:4]) <= 35:
            shutil.copy(migration, previous)
    with (previous / "0035_offer_promotion_dates.sql").open("a", encoding="utf-8") as seed:
        seed.write(f"""
            INSERT INTO products (chain, product_id, title, title_norm, norm_version,
                                  brand, size_value, size_unit, url, last_seen)
            VALUES ('metro', '{catalog.ean}', 'Гречка', 'гречка', 1,
                    'Тестова марка', 1000, 'g', 'https://example.org/', '{now}');
            INSERT INTO offers (product_key, store_id, price, old_price, stock, seen_at, sale_kind, promo_from, promo_until)
            VALUES ('{key}', '{METRO}', 49, 55, 'in_stock', '{now}', 'packaged', '{clock.today()}', '{clock.today()}');
            INSERT INTO prices (product_key, scope_id, day, price, old_price, seen_at)
            VALUES ('{key}', '{METRO}', '{clock.today()}', 49, 55, '{now}');
        """)
    old = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), migrations=previous)
    await expect_database(old, "ok", version=35)
    await old.close()

    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    last = await configure(api, clock, catalog)
    policy = (await request(api, "GET", "/api/settings"))["policy"]
    await request(api, "POST", "/api/settings", json={"policy": {
        "schema_version": policy["schema_version"], "revision": policy["revision"],
        "values": {"package_history_enabled": True},
    }})
    await request(api, "POST", "/api/watchlist", json={"kind": "product", "product_key": key})
    watched, = await request(api, "GET", "/api/watchlist")
    best = watched["best"]
    assert (best["price"], best["brand"], best["size_value"]) == (49, "Тестова марка", None)
    legacy, = await points(api, key)
    assert (legacy["price"], legacy["old_price"], legacy["package"]) == (49, 55, None)

    async with ingress(api, clock, tmp_path) as panel:
        assert (await products(panel))["offers"] == []
        catalog.offer(METRO, price=5000, weight=450, discount={"status": False})
        clock.advance(timedelta(days=1))
        await wait_for_scan(api, last, clock=clock, timeout=15)
        fresh = await current_offer(panel)
        assert (fresh["product_key"], fresh["price"], fresh["size_value"]) == (key, 50, 450)
        prior, latest = await points(api, key)
        assert prior == legacy
        assert (latest["package"]["source"], latest["package"]["size_value"]) == ("public", 450)
