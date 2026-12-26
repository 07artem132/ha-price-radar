import asyncio
from datetime import timedelta
from decimal import Decimal

import asyncpg
import pytest

from price_radar.app.http import HttpResponse, ReplayTransport
from price_radar.app.server import DATABASE

from test_silpo_account_prices import wait_for_scan
from test_providers import replay_json
from test_receipt_import import PUBLIC, REMOTE, UUID, receipt
from test_silpo import LOCAL, catalog, catalog_ready, control, detail_route, fixture, search_route
from test_silpo_account import BONUSES, account, login, run, shop
from test_store_discovery import CENTER, body


@pytest.fixture
async def purchase_db(postgres_dsn, schema):
    connection = await asyncpg.connect(postgres_dsn, server_settings={"search_path": schema})
    try:
        yield connection
    finally:
        await connection.close()


def checkbox_text(text):
    return HttpResponse(200, text.encode(), {"Content-Type": "text/plain"})


async def open_replay(open_client, postgres_dsn, data_dir, responses):
    client = await open_client(postgres_dsn, data_dir=data_dir, transport=ReplayTransport(responses))
    async with asyncio.timeout(10):
        await client.app[DATABASE].wait_ready()
    return client


@pytest.mark.parametrize("paste_first", [False, True])
async def test_checkbox_uuid_survives_changed_receipt_text(
    open_client, postgres_dsn, purchase_db, tmp_path, clock, paste_first,
):
    original = receipt(clock.today(), "00abc-01", "Сир 200г 39.90 А")
    responses = {REMOTE: checkbox_text(original)}
    client = await open_replay(open_client, postgres_dsn, tmp_path, responses)
    if paste_first:
        await body(client, "POST", "/api/receipts", json={"text": original})
    first = await body(client, "POST", "/api/receipts", json={"url": PUBLIC})
    assert first["id"] == "fiscal:1234567890:00ABC-01"
    assert first["duplicate"] is paste_first

    clock.advance(timedelta(seconds=2))
    responses[REMOTE] = checkbox_text("Сир 200г 40.90 А\nСУМА")
    same = await body(client, "POST", "/api/receipts", json={"url": PUBLIC.replace(UUID, UUID.upper())})
    assert (same["id"], same["duplicate"], same["items"]) == (first["id"], True, first["items"])
    assert [tuple(row) for row in await purchase_db.fetch("""
        SELECT source, external_id, fiscal_key, price
        FROM receipts JOIN purchases ON purchases.receipt_id = receipts.id
        """)] == [("text" if paste_first else "checkbox", None if paste_first else UUID,
                   "1234567890:00ABC-01", Decimal("39.90"))]


def order(day, external_id, *products, **fields):
    return {
        "id": external_id, "createdAt": f"{day.isoformat()}T10:00:00+02:00",
        "filId": LOCAL, "filialName": "Тестовий магазин", "products": list(products), **fields,
    }


def item(sku, title, price):
    return {"lagerId": sku, "name": title, "quantity": 1, "price": price}


async def sync(client, clock):
    previous = (await account(client))["last_sync"]
    async with await client.post("/api/accounts/silpo/sync") as response:
        assert response.status == 202, await response.text()

    async def synced():
        while (await account(client))["last_sync"] == previous:
            await asyncio.sleep(0.01)

    await run(clock, synced())


@pytest.mark.parametrize(("match", "account_first"), [("fiscal", False), ("uuid", False), ("uuid", True)])
async def test_account_and_checkbox_receipt_are_one_purchase(
    open_client, postgres_dsn, purchase_db, shop, tmp_path, clock, match, account_first,
):
    client, fake, _ = shop
    original = receipt(clock.today(), "00abc-01", "Сир з Checkbox 39.90 А")
    checkbox = await open_replay(open_client, postgres_dsn, tmp_path / "checkbox", {
        REMOTE: checkbox_text(original),
    })
    if not account_first:
        imported = await body(checkbox, "POST", "/api/receipts", json={"url": PUBLIC})
        assert not imported["duplicate"]

    await login(client, clock)
    identity = ({"registerNumber": "1234567890", "fiscalNumber": "00abc-01"} if match == "fiscal"
                else {"receiptUrl": PUBLIC.replace(UUID, UUID.upper())})
    offline = order(clock.today(), "receipt-1", item(149, "Сир з акаунта 200г", 39.90), **identity)
    fake.orders = [offline]
    fake.cart_tools()
    await sync(client, clock)
    assert all(name != BONUSES for name, _ in fake.calls)
    if account_first:
        imported = await body(checkbox, "POST", "/api/receipts", json={"url": PUBLIC})
        assert imported["duplicate"]
        assert imported["items"][0]["title"] == "Сир з акаунта 200г"

    # Повторна відповідь без фіскальних полів і посилання зберігає тотожність джерела.
    clock.advance(timedelta(minutes=10, seconds=1))
    fake.orders = [order(clock.today(), "receipt-1", item(149, "Сир з акаунта 200г", 40.90))]
    await sync(client, clock)
    assert [tuple(row) for row in await purchase_db.fetch("""
        SELECT source, external_id, fiscal_key, price
        FROM receipts JOIN purchases ON purchases.receipt_id = receipts.id
        """)] == [
        ("account:silpo" if account_first else "checkbox", "receipt-1" if account_first else UUID,
         "1234567890:00ABC-01", Decimal("39.90")),
    ]


async def test_account_offline_and_online_purchases_learn_without_changing_public_price(
    open_client, postgres_dsn, purchase_db, shop, tmp_path, clock,
):
    client, fake, _ = shop
    today = clock.today()
    product = {**fixture("product"), "price": 49.90}
    sku = product["externalProductId"]
    public = await open_replay(open_client, postgres_dsn, tmp_path / "public", {
        **catalog(), control(LOCAL): catalog_ready(LOCAL),
        search_route(LOCAL, "гречка", 20): replay_json(200, {"items": [product]}),
        detail_route(LOCAL, sku): replay_json(200, product),
    })
    await run(clock, body(public, "POST", "/api/settings", json={
        **CENTER, "chains": ["silpo"], "store_overrides": {"silpo": LOCAL},
    }))
    initial_scan = await run(clock, wait_for_scan(public))
    found = await run(clock, body(public, "GET", "/api/search",
                                  params={"q": "гречка", "chain": "silpo", "limit": 20}))
    offer, = found["offers"]
    key = offer["product_key"]
    await body(public, "POST", "/api/watchlist", json={"product_key": key})
    clock.advance(timedelta(seconds=1))
    assert await body(public, "POST", "/api/scan") == {"started": True}
    await run(clock, wait_for_scan(public, initial_scan))
    history_params = {"product_key": key, "store_id": LOCAL}
    points = (await body(public, "GET", "/api/history", params=history_params))["points"]
    point, = points
    assert (point["day"], point["price"], point["old_price"]) == (today.isoformat(), 49.90, None)
    assert (point["from_mcp"], point["winner_source"], point["watch_seen"], point["catalog_seen"]) == (
        False, "watch", True, False,
    )
    await public.close()

    kefir = "Кефір Яготинський 2,5% 900г"
    await purchase_db.execute("""
        INSERT INTO products (chain, product_id, title, title_norm, norm_version, url, last_seen)
        VALUES ('atb', '9876', $1, $1, 1, 'https://example.invalid/product', $2)
        """, kefir, clock.now())
    await login(client, clock)
    fake.orders = [order(today - timedelta(days=14), "order-1", item(9876, kefir, 70))]
    fake.online_orders = [order(today, "order-1", item(sku, "Акційна крупа", 39.90), item(9876, kefir, 82))]
    await sync(client, clock)

    online, offline = await body(client, "GET", "/api/receipts")
    assert (online["day"], online["source"], online["chain"], online["store_id"]) == (
        today.isoformat(), "account:silpo", "silpo", LOCAL,
    )
    assert [(row["product_key"], row["price"]) for row in online["items"]] == [(key, 39.90), (None, 82)]
    assert offline["day"] == (today - timedelta(days=14)).isoformat()
    assert (await run(clock, client.delete("/api/accounts/silpo"))).status == 200
    assert await body(client, "GET", "/api/receipts") == [online, offline]

    assert [tuple(row) for row in await purchase_db.fetch("""
        SELECT source, chain, store_id, store_text, external_id, day, chain_product_id, product_key, price, total
        FROM receipts JOIN purchases ON purchases.receipt_id = receipts.id
        ORDER BY day, line_no
        """)] == [
        ("account:silpo", "silpo", LOCAL, "Тестовий магазин", "order-1", today - timedelta(days=14),
         "9876", None, Decimal(70), Decimal(70)),
        ("account:silpo", "silpo", LOCAL, "Тестовий магазин", "online:order-1", today,
         str(sku), key, Decimal("39.90"), Decimal("39.90")),
        ("account:silpo", "silpo", LOCAL, "Тестовий магазин", "online:order-1", today,
         "9876", None, Decimal(82), Decimal(82)),
    ]
    watches = {row["kind"]: row for row in await body(client, "GET", "/api/watchlist")}
    assert watches["product"]["purchase"]["average_price"] == 39.90
    need = watches["need"]
    assert (need["title"], need["sources"], need["purchase"]) == (
        "Кефір Яготинський", ["receipt"],
        {"count": 2, "average_interval_days": 14, "days_since_last": 0, "average_price": 76},
    )
    assert (await body(client, "GET", "/api/history", params=history_params))["points"] == points
