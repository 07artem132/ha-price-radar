from datetime import date
from decimal import Decimal
from hashlib import sha256

import pytest

from price_radar.app.receipts import checkbox_receipt_url, parse_receipt


@pytest.mark.parametrize(
    ("text", "title", "qty", "price", "total"),
    [
        ("Напій Тестовий 2,5% 950г\n2.000 x 77.99 = 155.98 А",
         "Напій Тестовий 2,5% 950г", "2", "77.99", "155.98"),
        ("Груші Вигадані\n0,375 × 80,00 = 30,00 A",
         "Груші Вигадані", "0.375", "80.00", "30.00"),
        ("Хліб Тестовий 600г 34.50 А", "Хліб Тестовий 600г", "1", "34.50", "34.50"),
        ("Сир Тестовий 50,25", "Сир Тестовий", "1", "50.25", "50.25"),
        ("Напій Тестовий 0.50\n1 x 90.00 = 90.00", "Напій Тестовий 0.50", "1", "90.00", "90.00"),
    ],
)
def test_receipt_item_formats(text, title, qty, price, total):
    receipt = parse_receipt(text)
    item, = receipt.items
    assert (item.title, item.qty, item.price, item.total) == (
        title, Decimal(qty), Decimal(price), Decimal(total),
    )
    assert not receipt.unparsed


def test_service_lines_are_not_items_and_unknown_lines_are_returned():
    receipt = parse_receipt("""\
Сир Тестовий 50.25 Б
Картка подарункова 25.00 А
СУМА 75.25 А
ПДВ А 20% 5.00
Картка 75.25
Готівка 100.00
Решта 24.75
ЗН 0000000000
ПН 0000000000
Невідомий формат
-----------
1 x 77.99 = 77.99 А
2 x 42.00 = 84.00 А
""")
    assert [item.title for item in receipt.items] == ["Сир Тестовий", "Картка подарункова"]
    assert list(receipt.unparsed) == ["Невідомий формат", "1 x 77.99 = 77.99 А", "2 x 42.00 = 84.00 А"]


def test_receipt_extracts_metadata_and_uses_both_fiscal_numbers_for_identity():
    text = """\
Магазин: Вигадана крамниця
Сир Тестовий 50.25
ФН ПРРО: 0000000001
ФІСКАЛЬНИЙ ЧЕК № 00002
Дата: 15.11.2026 17:00:01
"""
    first = parse_receipt(text)
    second = parse_receipt(text.replace("ФІСКАЛЬНИЙ ЧЕК № 00002", "Фіскальний номер чека: 00002")
                           .replace("50.25", "44.00"))
    assert first.fiscal_key is not None
    assert first.fiscal_key == second.fiscal_key
    assert first.id == second.id == f"fiscal:{first.fiscal_key}"
    assert first.hash != second.hash
    assert first.id != parse_receipt(text.replace("00002", "00003")).id
    assert first.id != parse_receipt(text.replace("0000000001", "0000000002")).id
    assert (first.day, first.store_text) == (date(2026, 11, 15), "Вигадана крамниця")
    assert not first.unparsed and not second.unparsed


def test_missing_or_invalid_metadata_does_not_replace_text_identity():
    text = "ТОВ «Вигадана крамниця»\nСир Тестовий 50.25\nФН 0000000001\nДата: 31.02.2026"
    receipt = parse_receipt(text)
    assert receipt.fiscal_key is None
    assert receipt.id == f"sha256:{receipt.hash}"
    assert receipt.day is None
    assert receipt.store_text == "ТОВ «Вигадана крамниця»"
    assert list(receipt.unparsed) == ["Дата: 31.02.2026"]


def test_hash_ignores_unicode_and_whitespace_formatting_but_not_values():
    text = "Нессі їсть сир 50.25\nХліб Тестовий 34.50 А"
    first = parse_receipt(text)
    formatted = parse_receipt("\ufeff\r\n Нессі\u00a0  і\u0308сть сир 50.25  \r\n\r\nХліб\tТестовий 34.50 А\r\n")
    assert first.hash == formatted.hash == sha256(text.encode()).hexdigest()
    assert first.id == formatted.id == f"sha256:{first.hash}"
    assert first.items == formatted.items
    assert first.id != parse_receipt(text.replace("34.50", "35.50")).id


def test_checkbox_url_maps_only_the_uuid_to_the_text_endpoint():
    assert checkbox_receipt_url("https://check.checkbox.ua/ABCDEF01-2345-4678-ABCD-0123456789EF") == (
        "https://api.checkbox.ua/api/v1/receipts/abcdef01-2345-4678-abcd-0123456789ef/text"
    )


@pytest.mark.parametrize("url", [
    "https://check.checkbox.ua.evil.invalid/{uuid}",
    "https://check.checkbox.ua@evil.invalid/{uuid}",
    "https://user@check.checkbox.ua/{uuid}",
    "https://check.checkbox.ua:443/{uuid}",
    "https://check.checkbox.ua./{uuid}",
    "http://check.checkbox.ua/{uuid}",
    "https://api.checkbox.ua/{uuid}",
    "https://cabinet.tax.gov.ua/cashregs/check?receipt={uuid}",
    "https://check.checkbox.ua/{uuid}/",
    "https://check.checkbox.ua/{uuid}?",
    "https://check.checkbox.ua/{uuid}#",
    "https://check.checkbox.ua/{uuid}%2f",
    "https://check.checkbox.ua//{uuid}",
    "https://check.checkbox.ua/../{uuid}",
    "https://check.checkbox.ua\\@evil.invalid/{uuid}",
    "https://check.checkbox.ua/{uuid}\n",
    " https://check.checkbox.ua/{uuid}",
    "https://check.checkbox.ua/fake",
    "https://check.checkbox.ua/abcdef0123454678abcd0123456789ef",
    "https://check.checkbox.ua/{{{uuid}}}",
])
def test_checkbox_url_rejects_every_other_shape(url):
    with pytest.raises(ValueError):
        checkbox_receipt_url(url.format(uuid="abcdef01-2345-4678-abcd-0123456789ef"))
