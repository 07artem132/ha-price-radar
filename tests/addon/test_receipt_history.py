import asyncio
import json
from datetime import timedelta
from decimal import Decimal

import pytest_asyncio

from price_radar.app.db import Database
from price_radar.app.providers.base import Offer
from price_radar.app.receipt_history import receipt_history
from price_radar.app.receipts import AccountItem, AccountReceipt, Receipt, ReceiptItem


@pytest_asyncio.fixture
async def database(postgres_dsn, schema, clock):
    database = Database(postgres_dsn, clock, schema=schema)
    task = asyncio.create_task(database.run())
    try:
        async with asyncio.timeout(8):
            await database.wait_ready()
        yield database
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def line(title, qty="1", price="12.50", *, total=None):
    qty, price = Decimal(qty), Decimal(price)
    return ReceiptItem(title, qty, price, qty * price if total is None else Decimal(total))


def sku(code, title, qty="1"):
    row = line(title, qty)
    return AccountItem(row.title, row.qty, row.price, row.total, code)


def text(day, number, *items):
    return Receipt(f"synthetic-id-{number}", f"synthetic-fiscal-{number}", f"synthetic-hash-{number}", day,
                   "синтетична адреса магазину", items, ("синтетичний нерозпізнаний рядок",))


def account(day, number, *items, chain="silpo"):
    return AccountReceipt(chain, f"synthetic-order-{number}", day, items, store_id="synthetic-store",
                          store_text="синтетична назва магазину", fiscal_key=f"synthetic-account-fiscal-{number}")


def card(clock, chain, code, title, native_category):
    return Offer(chain, "synthetic-store", "chain", code, title, Decimal("12.50"),
                 "https://example.invalid/synthetic-card", "in_stock", clock.now(), category=native_category)


async def test_receipt_window_page_and_public_fields(database, clock):
    today = clock.today()
    assert await receipt_history(database, today) == {
        "days": 90, "count": 0, "receipts": [], "products": [], "categories": [], "next_offset": None,
    }
    purchase = sku("synthetic-sku", "Крупа 1 кг", "1.5")
    refund = sku("synthetic-refund-sku", "Повернення", "-1")
    newest = account(today, "newest", purchase, refund)
    for day in range(1, 11):
        await database.import_receipt(text(today - timedelta(days=day), day, line(f"Позиція {day}")))
    await database.import_receipt(text(today, "same-day", line("Ще один чек за сьогодні")))
    clock.advance(timedelta(minutes=1))
    await database.import_account_receipt(newest)
    await database.import_account_receipt(newest)
    for day in (-1, 90):
        await database.import_account_receipt(account(today - timedelta(days=day), day, purchase))
    oldest = text(today - timedelta(days=89), "edge", line("Позиція на межі"))
    await database.import_receipt(oldest, source="checkbox",
                                  receipt_url="https://check.checkbox.ua/00000000-0000-0000-0000-000000000001")

    first = await receipt_history(database, today)
    second = await receipt_history(database, today, offset=first["next_offset"])
    assert first["days"] == second["days"] == 90
    assert first["count"] == second["count"] == 13
    assert first["next_offset"] == 10
    assert second["next_offset"] is None
    assert [r["day"] for r in first["receipts"] + second["receipts"]] == [
        (today - timedelta(days=day)).isoformat() for day in (0, 0, *range(1, 11), 89)
    ]
    assert first["receipts"][0] == {
        "day": today.isoformat(), "source": "account:silpo", "total": 6.25,
        "items": [{"title": "Крупа 1 кг", "qty": 1.5, "price": 12.50, "total": 18.75},
                  {"title": "Повернення", "qty": -1, "price": 12.50, "total": -12.50}],
    }
    assert first["receipts"][1]["source"] == "text"
    assert second["receipts"][-1]["source"] == "checkbox"
    assert first["products"] == second["products"] == []
    assert await receipt_history(database, today, offset=13) == {**second, "receipts": []}
    for page in (first, second):
        assert page.keys() == {"days", "count", "receipts", "products", "categories", "next_offset"}
        for receipt in page["receipts"]:
            assert receipt.keys() == {"day", "source", "items", "total"}
            assert all(item.keys() == {"title", "qty", "price", "total"} for item in receipt["items"])
        serialized = json.dumps(page, ensure_ascii=False).casefold()
        assert "synthetic" not in serialized and "синтетичн" not in serialized


async def test_repeats_in_distinct_receipts_keep_the_full_name(database, clock):
    today = clock.today()
    milk = line("Молоко 2,5% 950 г")
    zero = line("Йогурт 200 г")
    refund = line("Сир 200 г")
    await database.import_receipt(text(today, 1, milk, milk, zero, refund, line("Молоко 2,5% 450 г")))
    await database.import_receipt(text(
        today, 2, line("молоко\t 2,5%  950 г "), line("Молоко 1,5% 950 г"), line("Молоко 2.5% 450 г"),
        line(zero.title, "0", total="12.50"), line(zero.title, total="0"), line(refund.title, "-1"),
        line(refund.title, total="-12.50"),
    ))
    await database.import_receipt(text(today, 3, milk))

    history = await receipt_history(database, today)
    assert history["products"] == [{"title": milk.title, "count": 3}]
    assert history["categories"] == []


async def test_sku_is_exact_across_renames_and_categories_require_catalog_cards(database, clock):
    today = clock.today()
    original = sku("001", "Крупа А")
    unverified = sku("unknown", "Мед без категорії")
    await database.import_account_receipt(account(
        today, 1, original, original, sku("10", "Апельсини"), sku("20", "Сир А"), sku("21", "Сир Б"), unverified,
    ))
    await database.import_account_receipt(account(
        today, 2, sku("001", "Крупа В"), sku("11", "Мандарини"), sku("20", "Сир А", "-1"), unverified,
        sku("1", "Крупа А"),
    ))
    await database.import_account_receipt(account(today, 3, original, chain="atb"))
    before_catalog = await receipt_history(database, today)
    assert before_catalog["products"] == [{"title": original.title, "count": 2}, {"title": unverified.title, "count": 2}]
    assert before_catalog["categories"] == []

    await database.remember_products([
        card(clock, "silpo", "001", "Картка крупи А", "grechka-4872"),
        card(clock, "silpo", "10", "Картка апельсинів", "tsytrusovi-4804"),
        card(clock, "silpo", "11", "Картка мандаринів", "tsytrusovi-4804"),
        card(clock, "silpo", "20", "Картка сиру А", "vytrymani-parmezan-gauda-chedder-inshi-5011"),
        card(clock, "silpo", "21", "Картка сиру Б", "vytrymani-parmezan-gauda-chedder-inshi-5011"),
        card(clock, "silpo", "unknown", "Мед без категорії", "непідтверджена-категорія"),
    ])
    after_catalog = await receipt_history(database, today)
    assert after_catalog["products"] == before_catalog["products"]
    assert after_catalog["categories"] == [
        {"key": "buckwheat", "title": "Гречка", "count": 2}, {"key": "citrus", "title": "Цитрусові", "count": 2},
    ]


async def test_exact_local_key_is_used_but_cannot_override_receipt_sku(database, clock):
    today = clock.today()
    first_title = "Молоко А 950 г"
    second_title = "Молоко Б 950 г"
    await database.remember_products([card(clock, "atb", "milk", first_title, "Молоко")])
    await database.add_product_watch("atb:milk", clock.now())
    await database.import_receipt(text(today, 1, line(first_title)))
    await database.remember_products([card(clock, "atb", "milk", second_title, "Молоко")])
    await database.import_receipt(text(today, 2, line(second_title)))
    await database.import_account_receipt(account(today, 3, sku("unmatched", second_title)))

    result = await receipt_history(database, today)
    assert result["products"] == [{"title": first_title, "count": 2}]
    assert result["categories"] == [{"key": "milk", "title": "Молоко", "count": 2}]


async def test_product_top_is_bounded_and_not_limited_to_receipt_page(database, clock):
    today = clock.today()
    purchases = [line(f"Товар {number:02}") for number in range(12)]
    await database.import_receipt(text(today, "new", *reversed(purchases)))
    for age in range(1, 10):
        await database.import_receipt(text(today - timedelta(days=age), age, line(f"Разова позиція {age}")))
    await database.import_receipt(text(today - timedelta(days=89), "old", *purchases))
    await database.import_receipt(text(today - timedelta(days=88), "older", purchases[-1]))

    first = await receipt_history(database, today)
    second = await receipt_history(database, today, offset=10)
    assert first["products"] == second["products"] == [
        {"title": purchases[-1].title, "count": 3},
        *({"title": item.title, "count": 2} for item in purchases[:9]),
    ]
