import asyncio
from datetime import datetime, time, timedelta
from decimal import Decimal

import pytest

from price_radar.app.clock import KYIV
from price_radar.app.history.contract import DailyFacts, DailyPoint
from price_radar.app.history.storage import WriteResult, write_page
from price_radar.app.server import DATABASE
from test_price_collection import Catalogue, METRO, OTHER, request, scan, wait_for_scan
from test_retention import patch, policy
from test_storage import expect_database

WATCH = "history_retention_days"
CATALOG = "catalog_retention_days"


def point(clock, key, age, *, watch=False, catalog=True, scope=METRO, mcp=False, unknown=False, hour=3, price=100):
    return DailyPoint(key, scope, DailyFacts(
        price=Decimal(price), old_price=None,
        seen_at=datetime.combine(clock.today() - timedelta(days=age), time(hour), KYIV),
        from_mcp=mcp, winner_source="unknown" if unknown else "watch" if watch and not catalog else "catalog",
    ), watch_seen=watch, catalog_seen=catalog)


async def write(db, clock, *points):
    async with db.acquire() as connection, connection.transaction():
        return await write_page(connection, points, retention_day=clock.today())


async def seed(db, clock, age, *ids):
    async with db.acquire() as connection:
        await connection.executemany("""
            INSERT INTO products (chain, product_id, title, title_norm, norm_version, url, last_seen)
            VALUES ('metro', $1, $1, $1, 1, 'https://example.invalid/product', $2)
            ON CONFLICT (chain, product_id) DO NOTHING
            """, ((id_, clock.now() - timedelta(days=age)) for id_ in ids))


async def history(client, key, scope=METRO):
    return await request(client, "GET", "/api/history", params={"product_key": key, "store_id": scope})


async def shorten(client, field):
    days = 180 if field == WATCH else 91
    values = {field: days}
    await patch(client, values, confirmation=values)
    if field == WATCH:
        assert await request(client, "POST", "/api/scan") == {"started": True}
        async with asyncio.timeout(3):
            while (await request(client, "GET", "/api/scan"))["running"]:
                await asyncio.sleep(0.001)
    assert (await policy(client))["global"][field]["value"] == days


@pytest.mark.parametrize("own_days", [14, 2])
async def test_first_manual_watch_uses_only_its_public_catalog_days(open_client, postgres_dsn, clock, own_days):
    catalog = Catalogue()
    catalog.offer(METRO, price=7990)
    client = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",))
    await expect_database(client, "ok")
    await catalog.settings(client)
    last = await wait_for_scan(client)
    key = f"metro:{catalog.ean}"
    unrelated = "metro:unrelated"
    await seed(client.app[DATABASE], clock, 40, catalog.ean, "unrelated")
    await write(client.app[DATABASE], clock,
                *(point(clock, key, day) for day in range(1, own_days + 1)),
                *(point(clock, key, day, scope=OTHER) for day in range(1, 15)),
                *(point(clock, unrelated, day) for day in range(1, 15)),
                *(point(clock, key, day, watch=True, catalog=False, mcp=True, price=1) for day in range(15, 29)),
                *(point(clock, key, day, watch=True, catalog=False, unknown=True, price=1) for day in range(29, 43)))

    watch = await catalog.watch(client, clock)
    await scan(client, clock, last)
    active, = await request(client, "GET", "/api/watchlist")
    assert active["id"] == watch["id"]
    evaluation = active["best"]["evaluation"]
    assert evaluation["history_days"] == own_days
    assert ("short_history" in evaluation["flags"]) == (own_days == 2)
    result = await history(client, key)
    assert result["scope_id"] == METRO
    assert {row["day"] for row in result["points"] if row["price"] == 100} == {
        (clock.today() - timedelta(days=day)).isoformat() for day in range(1, own_days + 1)
    }
    assert len((await history(client, key, OTHER))["points"]) == 14
    deals = (await request(client, "GET", "/api/deals"))["deals"]
    if own_days == 14:
        deal, = deals
        assert deal["evaluation"]["verdict"] == "great"
        assert deal["evaluation"]["history_days"] == 14
        assert deal["evaluation"]["ref_price"] == 100
    else:
        assert deals == []


@pytest.mark.parametrize("first,second", [(CATALOG, WATCH), (WATCH, CATALOG)])
async def test_both_retention_orders_hide_then_prune_shared_history(open_client, postgres_dsn, clock, first, second):
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    db = client.app[DATABASE]
    await seed(db, clock, 90, "both")
    key = "metro:both"
    watch = point(clock, key, 1100, watch=True, catalog=False)
    catalog = point(clock, key, 1000)
    shared = point(clock, key, 200, watch=True)
    excluded = point(clock, key, 91)
    edge = point(clock, key, 90)
    assert await write(db, clock, watch, catalog, shared, excluded, edge) == WriteResult()

    async def days():
        return {row["day"] for row in (await history(client, key))["points"]}

    assert await db.prune_history_batch(clock.now()) == (0, 0)
    assert await days() == {p.day.isoformat() for p in (watch, catalog, shared, excluded, edge)}
    await shorten(client, first)
    assert (await policy(client))["global"][second]["value"] == "unlimited"
    expected = (watch, shared, edge) if first == CATALOG else (catalog, shared, excluded, edge)
    assert await days() == {p.day.isoformat() for p in expected}
    assert await db.prune_history_batch(clock.now(), batch_size=1) == (1, 0)
    assert shared.day.isoformat() in await days()
    async with db.acquire() as connection:
        assert await connection.fetchval("SELECT count(*) FROM prices WHERE product_key = $1", key) == 4

    await shorten(client, second)
    globals_ = (await policy(client))["global"]
    assert (globals_[WATCH]["value"], globals_[CATALOG]["value"]) == (180, 91)
    assert await days() == {edge.day.isoformat()}
    async with db.acquire() as connection:
        assert await connection.fetchval("SELECT count(*) FROM prices WHERE product_key = $1", key) == 4
    for _ in range(3):
        assert await db.prune_history_batch(clock.now(), batch_size=1) == (1, 0)
    assert await db.prune_history_batch(clock.now(), batch_size=1) == (0, 0)
    async with db.acquire() as connection:
        assert await connection.fetchval("SELECT day FROM prices WHERE product_key = $1", key) == edge.day


async def test_prune_deletes_only_stale_orphans_and_protects_live_references(open_client, postgres_dsn, clock):
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    db = client.app[DATABASE]
    # Зістарюємо картки тільки з уже записаними зв'язками: фонове очищення
    # при запуску може видалити давню сироту між окремими транзакціями.
    await seed(db, clock, 0, "watch", "history", "bookmark", "purchase", "cart", "match", "orphan_older", "orphan_newer")
    await seed(db, clock, 179, "fresh")
    await write(db, clock, point(clock, "metro:history", 1000))
    watch = await request(client, "POST", "/api/watchlist", json={"kind": "product", "product_key": "metro:watch"})
    assert watch["sources"] == ["manual"]
    async with db.acquire() as connection:
        await connection.execute("""
            INSERT INTO product_bookmarks (product_key, saved_at, title_snapshot)
            VALUES ('metro:bookmark', $1, 'Закладка')
            """, clock.now())
        await connection.execute("""
            INSERT INTO receipts (id, hash, imported_at) VALUES ('receipt', 'hash', $1)
            """, clock.now())
        await connection.execute("""
            INSERT INTO purchases (receipt_id, line_no, day, title, title_norm, title_key, qty, price, total, product_key)
            VALUES ('receipt', 1, $1, 'Покупка', 'покупка', 'покупка', 1, 100, 100, 'metro:purchase')
            """, clock.today())
        await connection.execute("""
            INSERT INTO local_cart_lines (id, added_revision, kind, title, quantity, unit, chain, store_id, product_key)
            VALUES ('00000000-0000-0000-0000-000000000001', 1, 'sku', 'Кошик', 1, 'piece', 'metro', $1, 'metro:cart')
            """, METRO)
        await connection.execute("""
            INSERT INTO watch_products (watch_id, product_key, role, refreshed_at)
            VALUES ($1, 'metro:match', 'match', $2)
            """, watch["id"], clock.now())
        await connection.execute("""
            UPDATE products SET last_seen = CASE WHEN product_id = 'orphan_newer' THEN $1::timestamptz
                                                 ELSE $2::timestamptz END
            WHERE product_id <> 'fresh'
            """, clock.now() - timedelta(days=190), clock.now() - timedelta(days=191))

    assert await db.prune_history_batch(clock.now(), batch_size=1) == (0, 1)
    async with db.acquire() as connection:
        assert await connection.fetchval("SELECT product_id FROM products WHERE product_id LIKE 'orphan_%'") == (
            "orphan_newer"
        )
    assert await db.prune_history_batch(clock.now(), batch_size=1) == (0, 1)
    assert await db.prune_history_batch(clock.now(), batch_size=1) == (0, 0)
    async with db.acquire() as connection:
        assert {row["product_key"] for row in await connection.fetch("SELECT product_key FROM products")} == {
            "metro:watch", "metro:history", "metro:bookmark", "metro:fresh",
            "metro:purchase", "metro:cart", "metro:match",
        }
    assert len((await history(client, "metro:history"))["points"]) == 1
    active, = await request(client, "GET", "/api/watchlist")
    assert active["id"] == watch["id"]


async def test_historical_write_filters_after_merging_page_and_stored_memberships(open_client, postgres_dsn, clock):
    client = await open_client(postgres_dsn, transport=Catalogue().transport)
    await expect_database(client, "ok")
    db = client.app[DATABASE]
    await seed(db, clock, 120, "stored", "page", "expired", "not_cleanup_yet")
    persisted = point(clock, "metro:stored", 120, watch=True, catalog=False)
    old_catalog = point(clock, "metro:not_cleanup_yet", 120)
    assert await write(db, clock, persisted, old_catalog) == WriteResult()
    await shorten(client, CATALOG)
    stored = point(clock, "metro:stored", 120, hour=4, price=98)
    page = point(clock, "metro:page", 120, hour=4, price=97)
    page_watch = point(clock, "metro:page", 120, watch=True, catalog=False)
    expired = point(clock, "metro:expired", 120)
    result = await write(db, clock, stored, page, page_watch, expired, old_catalog)
    assert result == WriteResult(expired=(expired.key, old_catalog.key))
    for expected in (stored, page):
        row, = (await history(client, expected.product_key))["points"]
        assert row["price"] == expected.facts.price
        async with db.acquire() as connection:
            saved = await connection.fetchrow("""
                SELECT watch_seen, catalog_seen, winner_source FROM prices WHERE product_key = $1
                """, expected.product_key)
        assert tuple(saved) == (True, True, "catalog")
    assert (await history(client, expired.product_key))["points"] == []
    assert (await history(client, old_catalog.product_key))["points"] == []
    async with db.acquire() as connection:
        await connection.execute("UPDATE products SET last_seen = $1", clock.now() - timedelta(days=200))
    assert await db.prune_history_batch(clock.now()) == (1, 2)
