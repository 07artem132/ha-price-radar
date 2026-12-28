"""S4: точні внутрішні тижні не підміняють спостереження чи краї."""

from datetime import date, timedelta
from decimal import Decimal

import pytest

from tools.catalog_history_windows import bounds, d4_evidence, logical_read_blocks, mixed_summary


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


def test_partial_weeks_cannot_supply_window_interior():
    monday = date(2025, 1, 6)
    start, end = monday + timedelta(days=6), monday + timedelta(days=8)
    points = [{'day': monday + timedelta(days=i), 'price': Decimal(price)}
              for i, price in ((5, '1.01'), (6, '20.20'), (7, '30.31'), (8, '99.99'))]
    assert mixed_summary(points, start, end, (None, None, 0)) == (Decimal('20.20'), Decimal('30.31'), 2)


def test_logical_reads_count_cache_hits_without_double_counting_plan_children():
    child = {'Shared Hit Blocks': 5, 'Shared Read Blocks': 3, 'Local Hit Blocks': 0, 'Local Read Blocks': 0}
    root = {**child, 'Shared Hit Blocks': 25, 'Local Read Blocks': 2, 'Temp Read Blocks': 10, 'Plans': [child]}
    assert logical_read_blocks([root, child], 2) == 38
    assert logical_read_blocks([root], 2) is None
    assert logical_read_blocks([{'Shared Read Blocks': 3}], 1) is None


@pytest.mark.parametrize(('pairs', 'weekly_bytes', 'weekly_ms', 'weekly_reads', 'parity', 'status'), (
    (60_000, 15, 80, None, True, 'pass'),
    (60_000, 15, 101, 800, True, 'pass'),
    (60_000, 15, 81, 801, True, 'fail'),
    (60_000, 15, 81, None, True, 'not_evaluated'),
    (60_000, 16, 10, 100, True, 'fail'),
    (59_999, 15, 10, 100, True, 'not_evaluated'),
    (60_000, 15, 10, 100, False, 'not_evaluated'),
))
def test_synthetic_d4_requires_parity_and_storage_but_only_one_gain(
    pairs, weekly_bytes, weekly_ms, weekly_reads, parity, status
):
    evidence = d4_evidence(pairs, 100, weekly_bytes, 100, weekly_ms, 1000, weekly_reads, parity=parity)
    assert evidence['status'] == status
    if not parity:
        assert evidence['time_gain_pct'] is None and evidence['read_gain_pct'] is None
    elif status == 'pass' and weekly_reads is not None:
        assert evidence['read_gain_pct'] == 20 and evidence['time_gain_pct'] == -1
