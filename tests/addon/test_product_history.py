from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import asyncpg
import pytest

from price_radar.app.http import ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE

from test_eva import locations as eva_locations
from test_price_collection import Catalogue, METRO, OTHER, read_png, request, scan, wait_for_scan
from test_product_panel import PREFIX, ready
from test_product_panel_search import configure, ingress
from test_retention import patch
from test_store_discovery import CENTER, drive


PATH = "/products/history"
METRO_NAME = "METRO Kyiv Troieschyna DRIVE"


async def test_page_rollback_and_replay_preserve_daily_store_histories(open_client, postgres_dsn, clock, tmp_path):
    api = await open_client(postgres_dsn, transport=Catalogue().transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    db = api.app[DATABASE]
    original = offer_at(clock)
    now = clock.now()
    changed = replace(original, title="Нова назва крупи", price=Decimal("38.50"), old_price=Decimal("48.50"))
    other = replace(changed, store_id=OTHER, price=Decimal("51"), old_price=None)
    new = replace(original, product_id="next-sku", price=Decimal("60"))
    invalid = replace(new, product_id="zz-invalid", unit_price_unit="invalid")

    async def read_history(offer):
        return await request(api, "GET", "/api/history", params={
            "product_key": offer.product_key, "store_id": offer.store_id,
        })

    await db.record_observation(original, now)
    before = await read_history(original)
    with pytest.raises(asyncpg.CheckViolationError):
        await db.record_observation_page((changed, other, new, invalid), now)
    assert await read_history(original) == before
    assert not (await read_history(other))["points"]
    assert "title" not in await read_history(new)

    page = original, changed, other, new
    await db.record_observation_page(page, now)
    await db.record_observation_page(page, now)
    day = clock.today().isoformat()
    history = await read_history(original)
    assert history["title"] == changed.title
    assert history["points"] == before["points"]  # однаковий ранг: лишається перший пакет
    for offer, price in ((other, 51.0), (new, 60.0)):
        point, = (await read_history(offer))["points"]
        assert (point["day"], point["price"], point["old_price"], point["winner_source"]) == (day, price, None, "watch")

    later = now + timedelta(seconds=1)
    await db.record_observation_page((changed,), later)
    point, = (await read_history(original))["points"]
    assert (point["day"], point["price"], point["old_price"], point["seen_at"]) == (day, 38.5, 48.5, later.isoformat())


def offer_at(clock, chain="metro", store=METRO, scope="store"):
    return Offer(chain, store, scope, "history-sku", "Тестова крупа", Decimal("42.50"),
                 "https://example.invalid/product", "in_stock", clock.now())


async def panel_history(panel, offer, days, *, status=200, **overrides):
    params = {"chain": offer.chain, "store_id": offer.store_id, "product_key": offer.product_key,
              "days": days, **overrides}
    async with panel.get(PATH, params=params, headers=PREFIX) as reply:
        assert reply.status == status, await reply.text()
        assert reply.headers["Cache-Control"] == "no-store"
        return await reply.json()


async def test_history_reads_exact_store_sku_and_only_elapsed_public_observations(
    open_client, postgres_dsn, clock, tmp_path,
):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    last = await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    offer = offer_at(clock)
    now = clock.now()
    today = clock.today()

    async def record(offset, price, *, from_mcp=False, **fields):
        seen = now + offset
        await db.record_observation(replace(offer, seen_at=seen, price=Decimal(price), **fields), seen,
                                    from_mcp=from_mcp)

    await record(-timedelta(days=1100), "0.50")
    await record(-timedelta(days=900), "3.50", from_mcp=True)
    await record(-timedelta(days=24), "29.90")
    await record(-timedelta(days=13), "42.50")
    await record(-timedelta(days=3), "52.00", old_price=Decimal("60.00"))
    await record(-timedelta(days=2), "1.00", from_mcp=True)
    await record(-timedelta(days=1), "2.00", store_id=OTHER)
    await record(-timedelta(days=1), "3.00", product_id="different-sku")
    await record(-timedelta(days=1), "4.00", price_scope="chain")
    await record(timedelta(seconds=1), "5.00")
    network = catalogue.transport.requests.copy()

    async with ingress(api, clock, tmp_path) as panel:
        result = await panel_history(panel, offer, 14)
        assert result == {
            "days": 14, "retained_days": None, "from_day": (today - timedelta(days=13)).isoformat(),
            "to_day": today.isoformat(), "price_scope": "store", "store_name": METRO_NAME,
            "points": [
                {"day": (today - timedelta(days=13)).isoformat(), "price": 42.5, "old_price": None},
                {"day": (today - timedelta(days=3)).isoformat(), "price": 52.0, "old_price": 60.0},
            ],
            "summary": {"ref_price": 42.5, "min_price_90d": 29.9, "pre_promo_min": 29.9},
        }
        expanded = await panel_history(panel, offer, 30)
        assert expanded["from_day"] == (today - timedelta(days=29)).isoformat()
        assert expanded["points"] == [
            {"day": (today - timedelta(days=24)).isoformat(), "price": 29.9, "old_price": None},
            *result["points"],
        ]
        assert expanded["summary"] == result["summary"]
        all_history = await panel_history(panel, offer, "all")
        assert all_history == {
            **expanded, "days": "all", "from_day": (today - timedelta(days=1100)).isoformat(),
            "points": [
                {"day": (today - timedelta(days=1100)).isoformat(), "price": 0.5, "old_price": None},
                *expanded["points"],
            ],
        }
        clock.advance(timedelta(seconds=1))
        visible = await panel_history(panel, offer, 14)
        assert visible["points"][-1] == {"day": today.isoformat(), "price": 5.0, "old_price": None}
        await panel_history(panel, offer, 13, status=400)
        await panel_history(panel, offer, 14, store_id=OTHER, status=409)
        await panel_history(panel, offer, 14, product_key="metro:absent", status=404)

    params = {"product_key": offer.product_key, "store_id": METRO}
    default = await request(api, "GET", "/api/history", params=params)
    assert await request(api, "GET", "/api/history", params={**params, "days": "all"}) == default
    assert [point["price"] for point in default["points"]] == [0.5, 3.5, 29.9, 42.5, 52.0, 1.0, 5.0]
    assert default["points"][0]["day"] == (today - timedelta(days=1100)).isoformat()
    finite = await request(api, "GET", "/api/history", params={**params, "days": 901})
    assert finite == {**default, "points": default["points"][1:]}
    assert default["ref_price"] == 36.2  # API також бачить спостереження MCP за 2 дні до сьогодні.
    assert default["min_price_90d"] == 1
    assert catalogue.transport.requests == network
    assert await wait_for_scan(api) == last
    assert await request(api, "GET", "/api/watchlist") == []


async def test_chain_history_uses_chain_observation_not_store_price(open_client, postgres_dsn, clock, tmp_path):
    transport = ReplayTransport(eva_locations())
    api = await open_client(postgres_dsn, transport=transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    settings = await drive(clock, request(api, "POST", "/api/settings", json={**CENTER, "chains": ["eva"]}))
    await wait_for_scan(api, timeout=15)
    selected, = settings["stores"]
    stores = (await request(api, "GET", "/api/stores?chain=eva&all=true"))["stores"]
    other = next(store["store_id"] for store in stores if store["store_id"] != selected["store_id"])
    db = api.app[DATABASE]
    offer = offer_at(clock, "eva", selected["store_id"], "chain")
    await db.record_observation(replace(offer, store_id=other), offer.seen_at)
    await db.record_observation(replace(offer, price_scope="store", price=Decimal(1)), offer.seen_at)
    network = transport.requests.copy()
    async with ingress(api, clock, tmp_path) as panel:
        result = await panel_history(panel, offer, 14)
    assert result["price_scope"] == "chain"
    assert result["points"] == [{"day": clock.today().isoformat(), "price": 42.5, "old_price": None}]
    assert transport.requests == network


@pytest.mark.parametrize("offsets", [(90,), (90, 89)])
async def test_active_retention_keeps_inclusive_boundary_and_empty_window(
    open_client, postgres_dsn, clock, tmp_path, offsets,
):
    catalogue = Catalogue()
    api = await open_client(postgres_dsn, transport=catalogue.transport, scan_times=("01:00",), data_dir=tmp_path)
    last = await configure(api, clock, catalogue, store_overrides={"metro": METRO})
    db = api.app[DATABASE]
    offer = offer_at(clock)
    for offset in offsets:
        seen = offer.seen_at - timedelta(days=offset)
        await db.record_observation(replace(offer, seen_at=seen), seen)
    # A normal scan activates the confirmed change before the panel reads the window.
    limits = {"history_retention_days": 90}
    await patch(api, limits, confirmation=limits)
    await scan(api, clock, last)
    await db.remember_products([offer])  # Re-discovering a SKU does not create a history point.

    today = clock.today()
    points = ([{"day": (today - timedelta(days=89)).isoformat(), "price": 42.5, "old_price": None}]
              if 89 in offsets else [])
    value = 42.5 if points else None
    async with ingress(api, clock, tmp_path) as panel:
        assert await panel_history(panel, offer, 90) == {
            "days": 90, "retained_days": 90, "from_day": (today - timedelta(days=89)).isoformat(),
            "to_day": today.isoformat(), "price_scope": "store", "store_name": METRO_NAME,
            "points": points, "summary": {"ref_price": value, "min_price_90d": value, "pre_promo_min": None},
        }
        all_history = await panel_history(panel, offer, "all")
        assert all_history["points"] == points
        assert all_history["from_day"] == (points[0]["day"] if points else today.isoformat())
    params = {"product_key": offer.product_key, "store_id": METRO, "days": "all"}
    history = (await request(api, "GET", "/api/history", params=params))["points"]
    assert history == [
        {**point, "seen_at": (offer.seen_at - timedelta(days=89)).isoformat(), "from_mcp": False,
         "winner_source": "watch", "watch_seen": True, "catalog_seen": False, "conditional_offer": None,
         "unit_price_unit": None, "public_quantity": None, "quantity_terms": []}
        for point in points
    ]
    chart_path = f"/api/chart/{offer.product_key}.png"
    chart_params = {"store_id": METRO, "days": "all"}
    if points:
        await read_png(api, chart_path, (800, 400), params=chart_params)
    else:
        assert await request(api, "GET", chart_path, params=chart_params, status=404) == {"error": "Історії цін немає"}
