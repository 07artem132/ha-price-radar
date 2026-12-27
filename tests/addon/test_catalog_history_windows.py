"""S4: точні внутрішні тижні не підміняють спостереження чи краї."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from tools.catalog_history_windows import bounds, mixed_summary


@pytest.mark.parametrize('span', (30, 90))
@pytest.mark.parametrize('weekday', range(7))
def test_mixed_window_matches_sparse_daily_points_across_year(span, weekday):
    end = date(2025, 1, 6) + timedelta(days=weekday)
    start = end - timedelta(days=span)
    first, stop = bounds(start, end)
    # Не включати ні сьогодні, ні лівий день поза вікном. Обидва краї
    # мають екстремуми, всередині є повний тиждень без спостережень.
    points = [{'day': start - timedelta(days=1), 'price': Decimal('0.01')},
              {'day': end, 'price': Decimal('9999')}]
    points += [{'day': d, 'price': Decimal(price)} for d, price in (
        (start, '2.15'), (first + timedelta(days=2), '3.07'),
        (stop - timedelta(days=1), '300.01'), (end - timedelta(days=1), '400.04'))]
    # Одна фізична ціна на день, навіть якщо останній день — межа повного тижня.
    points = list({p['day']: p for p in points}.values())
    middle = [p['price'] for p in points if first <= p['day'] < stop]
    expected = [p['price'] for p in points if start <= p['day'] < end]
    assert mixed_summary(points, start, end, (min(middle), max(middle), len(middle))) == (
        Decimal('2.15'), Decimal('400.04'), len(expected))


def test_no_points_in_short_or_exactly_one_week_window():
    start = date(2024, 2, 26)
    leap = date(2024, 2, 29)
    points = [{'day': leap, 'price': Decimal('1.50')}]
    assert mixed_summary(points, start, leap, (None, None, 0)) == (None, None, 0)
    assert mixed_summary(points, leap, leap + timedelta(days=1), (None, None, 0)) == (
        Decimal('1.50'), Decimal('1.50'), 1)
    assert mixed_summary(points, start, start + timedelta(days=7), (Decimal('1.50'), Decimal('1.50'), 1)) == (
        Decimal('1.50'), Decimal('1.50'), 1)
