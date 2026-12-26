import asyncio
import shutil
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from price_radar.app.history.contract import QuantityTier
from price_radar.app.history.storage import WriteResult, write_page
from price_radar.app.http import ReplayTransport
from price_radar.app.providers.base import Offer
from price_radar.app.server import DATABASE

from test_history_contract import _price, sample  # noqa: F401 — спільна вибірка 0.2
from test_price_collection import request
from test_storage import MIGRATIONS, expect_database


async def _open(open_client, dsn, clock, **kwargs):
    clock.advance(datetime(2026, 12, 20, 8, tzinfo=UTC) - clock.now())
    return await open_client(dsn, transport=ReplayTransport({}), **kwargs)


async def _write(db, clock, *points):
    async with db.acquire() as connection, connection.transaction():
        return await write_page(connection, points, retention_day=clock.today())


async def _history(client, point):
    history = await request(client, "GET", "/api/history", params={
        "product_key": point["product_key"], "store_id": point["scope_id"],
    })
    assert (history["product_key"], history["scope_id"], history["price_scope"]) == (
        point["product_key"], point["scope_id"], "store",
    )
    return history["points"]


def _expected(row, *, unit_price=None, **changed):
    package = row["package"]
    return {
        "day": row["day"], "price": float(row["price"]),
        "old_price": float(row["old_price"]) if row["old_price"] is not None else None,
        "seen_at": datetime.fromisoformat(row["seen_at"]).astimezone(UTC).isoformat(),
        "from_mcp": row["from_mcp"], "winner_source": row["winner_source"],
        "watch_seen": row["watch_seen"], "catalog_seen": row["catalog_seen"],
        "conditional_offer": row["conditional_offer"], "unit_price_unit": row["unit_price_unit"],
        "public_quantity": row["public_quantity"], "quantity_terms": [],
        "package": None if package is None else {
            **package, "size_value": float(package["size_value"]), "unit_price": unit_price, "unit_price_unit": "kg",
        },
        **changed,
    }


async def _seed(db, card):
    async with db.acquire() as connection:
        await connection.execute("""
            INSERT INTO products (chain, product_id, title, title_norm, norm_version,
                                  ean, size_value, size_unit, url, last_seen)
            VALUES ($1, $2, $3, $3, 1, $4, $5, $6, 'https://example.invalid/milk', $7)
        """, card["chain"], card["product_id"], card["title"], card["ean"], Decimal(card["size_value"]),
            card["size_unit"], datetime.fromisoformat(card["last_seen"]))
        await connection.execute("INSERT INTO settings (key, value) VALUES ('policy.package_history_enabled', 'true')")


async def _current_offers(db, key):
    async with db.acquire() as connection:
        return [dict(row) for row in await connection.fetch(
            "SELECT * FROM offers WHERE product_key = $1 ORDER BY store_id", key,
        )]


@pytest.mark.parametrize("reverse", [False, True])
async def test_daily_points_keep_complete_winner_and_distinct_scopes(open_client, postgres_dsn, clock, sample, reverse):
    client = await _open(open_client, postgres_dsn, clock)
    assert (await expect_database(client, "ok"))["history_storage"] == "postgresql"
    db = client.app[DATABASE]
    _, card, kyiv, lviv, _ = sample["archive_rows"]
    await _seed(db, card)
    seen = clock.now()
    live = Offer(card["chain"], kyiv["scope_id"], "store", card["product_id"], card["title"], Decimal("115.00"),
                 "https://example.invalid/milk", "in_stock", seen, old_price=Decimal("150.00"),
                 promotion_ends_at=seen.replace(day=25))
    await db.record_observation(live, seen)
    before, = await _current_offers(db, live.product_key)

    catalog, mcp, tie, conflict = (
        _price(sample["observations"][name]) for name in
        ("catalog", "watch_mcp", "watch_public_tie", "catalog_conflict")
    )
    for point in ((mcp, catalog) if reverse else (catalog, mcp)):
        assert await _write(db, clock, point) == WriteResult()
    assert await _write(db, clock, _price(lviv), catalog) == WriteResult()
    history = await _history(client, kyiv)
    assert [point["day"] for point in history] == [kyiv["day"], seen.date().isoformat()]
    assert history[0] == _expected(kyiv, unit_price=116.94)
    assert await _history(client, lviv) == [_expected(lviv, unit_price=119.44)]
    assert await _write(db, clock, conflict) == WriteResult(conflicts=(catalog.key,))
    assert await _history(client, kyiv) == history
    assert await _current_offers(db, live.product_key) == [before]

    # Той самий момент із часовим зсувом: усі поля публічного стеження перемагають.
    assert await _write(db, clock, tie, mcp, catalog) == WriteResult()
    assert await _history(client, kyiv) == [
        _expected(sample["observations"]["watch_public_tie"], unit_price=129.41, catalog_seen=True), history[1],
    ]
    assert await _current_offers(db, live.product_key) == [before]


async def test_concurrent_pages_merge_absent_keys_with_wholesale_quantity_terms(open_client, postgres_dsn, clock, sample):
    client = await _open(open_client, postgres_dsn, clock)
    await expect_database(client, "ok")
    db = client.app[DATABASE]
    _, card, kyiv, lviv, _ = sample["archive_rows"]
    await _seed(db, card)
    watch = _price(sample["observations"]["watch_public_tie"])
    catalog = _price(sample["observations"]["catalog"])
    other = _price(lviv)
    tiers = tuple(QuantityTier(**{
        key: Decimal(value) if value is not None and key not in ("unit", "mode") else value
        for key, value in term.items()
    }) for term in sample["quantity_terms"])
    catalog = replace(catalog, facts=replace(catalog.facts, price=tiers[0].price, quantity_terms=tiers))
    other = replace(other, facts=replace(other.facts, price=tiers[0].price, quantity_terms=tiers))

    # Обидві транзакції одночасно зачіпають два ще відсутні ключі в протилежному порядку.
    assert await asyncio.gather(_write(db, clock, catalog, other), _write(db, clock, other, watch)) == [
        WriteResult(), WriteResult(),
    ]
    assert await _history(client, kyiv) == [
        _expected(sample["observations"]["watch_public_tie"], unit_price=129.41, catalog_seen=True),
    ]
    assert await _history(client, lviv) == [
        _expected(lviv, price=95.00, unit_price=105.56, quantity_terms=sample["quantity_terms"]),
    ]


async def test_upgrade_exact_watch_schema_preserves_legacy_facts(open_client, postgres_dsn, clock, sample, tmp_path):
    for migration in MIGRATIONS.glob("*.sql"):
        if int(migration.name[:4]) <= 36:
            shutil.copy2(migration, tmp_path)
    replaced = await _open(open_client, postgres_dsn, clock, migrations=tmp_path)
    await expect_database(replaced, "ok", version=36)
    db = replaced.app[DATABASE]
    _, card, kyiv, lviv, _ = sample["archive_rows"]
    await _seed(db, card)
    legacy = """SELECT product_key, scope_id, day, price, old_price, seen_at, from_mcp, package
                FROM prices ORDER BY scope_id"""
    mcp = sample["observations"]["watch_mcp"]
    async with db.acquire() as connection:
        for scope, row in ((kyiv["scope_id"], kyiv), (lviv["scope_id"], mcp)):
            point = _price(row)
            facts = point.facts
            await connection.execute("""
                INSERT INTO prices (product_key, scope_id, day, price, old_price, seen_at, from_mcp, package)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            """, point.product_key, scope, point.day, facts.price, facts.old_price, facts.seen_at, facts.from_mcp,
                row["package"])
        before = [tuple(row) for row in await connection.fetch(legacy)]
    await replaced.close()

    client = await _open(open_client, postgres_dsn, clock)
    ready = await expect_database(client, "ok")
    assert ready["schema_version"] >= 37 and ready["history_storage"] == "postgresql"
    async with client.app[DATABASE].acquire() as connection:
        assert [tuple(row) for row in await connection.fetch(legacy)] == before
    assert await _history(client, kyiv) == [
        _expected(kyiv, unit_price=116.94, winner_source="watch", catalog_seen=False, conditional_offer=None,
                  unit_price_unit=None, public_quantity=None),
    ]
    assert await _history(client, lviv) == [_expected(mcp)]
