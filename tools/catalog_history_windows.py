"""Чисті межі й точні підсумки експерименту D4."""

from datetime import timedelta


def bounds(start, end):
    """Напіввідкрите вікно: початок і кінець лише повних ISO-тижнів."""
    first = start + timedelta(days=-start.weekday() % 7)
    stop = end - timedelta(days=end.weekday())
    return (first, stop) if first < stop else (start, start)


def summary(prices):
    return min(prices, default=None), max(prices, default=None), len(prices)


def mixed_summary(points, start, end, interior):
    """Поєднати краї без підміни пропущених днів або підрахунку опор замість точок."""
    first, stop = bounds(start, end)
    edges = [p['price'] for p in points if start <= p['day'] < end and not first <= p['day'] < stop]
    low, high, count = summary(edges)
    a, b, n = interior
    if not n:
        return low, high, count
    if not count:
        return interior
    return min(a, low), max(b, high), count + n
