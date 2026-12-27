from datetime import UTC, datetime, time, timedelta
from decimal import Decimal

import pytest

from price_radar.app.normalize import gtin13, normalize
from price_radar.app.scheduler import next_run


@pytest.mark.parametrize(("title", "options", "expected"), [
    ("Молоко Галичина 2,5% 950г", {}, (950, "g", "82.09", "kg")),
    ("Вода 6х1,5л", {"price": Decimal("120.00")}, (9000, "ml", "13.33", "l")),
    ("Крупа 1,5 кг", {}, (1500, "g", "51.99", "kg")),
    ("Сік 500 мл", {}, (500, "ml", "155.98", "l")),
    ("Серветки 5 шт.", {}, (5, "pcs", "15.60", "pcs")),
    ("Молоко 2,5% 900 г", {"size_value": 950, "size_unit": "g"}, (950, "g", "82.09", "kg")),
    ("Молоко 2,5%", {}, (None, None, None, None)),
    ("Сир ваговий", {"weighted": True}, (None, None, "77.99", "kg")),
    ("Сир ваговий", {"price": Decimal("42.90"), "old_price": Decimal("47.00"),
                      "weighted": True, "price_weight_g": 100}, (None, None, "429.00", "kg")),
])
def test_normalizes_size_and_price(title, options, expected):
    options = {"price": Decimal("77.99"), **options}
    item = normalize(title, **options)
    value, unit, price, price_unit = expected
    assert (item.size_value, item.size_unit, item.unit_price, item.unit_price_unit) == (
        value, unit, Decimal(price) if price else None, price_unit,
    )
    if options.get("price_weight_g"):
        assert (item.price, item.old_price) == (Decimal("429.00"), Decimal("470.00"))


@pytest.mark.parametrize(("value", "expected"), [
    ("04820086630382", "4820086630382"),
    (" 0123456789012 ", "0123456789012"),
    (" 036000291452 ", "0036000291452"),
    ("036000291453", None),
    ("000000000000", None),
    ("０36000291452", None),
    ("24820086630382", None),
    ("482008663038X", None),
])
def test_normalizes_gtin(value, expected):
    assert gtin13(value) == expected


@pytest.mark.parametrize(("now", "times", "expected"), [
    ("2025-01-20T05:59:00", None, "2025-01-20T06:00:00"),
    ("2025-01-20T06:00:00", None, "2025-01-20T16:00:00"),
    ("2025-03-29T17:00:00", None, "2025-03-30T05:00:00"),
    ("2025-07-01T04:00:00", (time(13, 30), time(7, 30)), "2025-07-01T04:30:00"),
    ("2025-01-20T21:59:59", (time(),), "2025-01-20T22:00:00"),
    ("2025-01-20T22:00:00", (time(),), "2025-01-21T22:00:00"),
    ("2025-03-30T00:55:00", (time(3, 30), time(4, 30)), "2025-03-30T01:30:00"),
    ("2025-10-26T00:40:00", (time(3, 30),), "2025-10-27T01:30:00"),
])
def test_next_run_in_kyiv(now, times, expected):
    current = datetime.fromisoformat(now).replace(tzinfo=UTC)
    result = next_run(current, times) if times is not None else next_run(current)
    assert result == datetime.fromisoformat(expected).replace(tzinfo=UTC)
    assert result - current > timedelta()
