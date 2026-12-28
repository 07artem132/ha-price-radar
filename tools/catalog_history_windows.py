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


def logical_read_blocks(plans, statements):
    """Сумарні звернення до блоків від виконавця, без повторного підрахунку дочірніх вузлів."""
    fields = ('Shared Hit Blocks', 'Shared Read Blocks', 'Local Hit Blocks', 'Local Read Blocks')
    if not statements or len(plans) != statements:
        return None
    total = 0
    for plan in plans:
        for field in fields:
            blocks = plan.get(field)
            if blocks is None:
                return None
            total += blocks
    return total


def d4_evidence(pairs_with_history, base_bytes, weekly_bytes, exact_ms, weekly_ms,
                exact_reads, weekly_reads, *, parity):
    thresholds = {'min_pairs_with_history': 60_000, 'min_gain_pct': 20, 'max_extra_storage_pct': 15}

    def gain(base, measured):
        return 100 * (base - measured) / base if parity and base and measured is not None else None

    time_gain = gain(exact_ms, weekly_ms)
    read_gain = gain(exact_reads, weekly_reads)
    extra = 100 * weekly_bytes / base_bytes
    gains = (time_gain, read_gain)
    status = 'not_evaluated'
    if parity and pairs_with_history >= thresholds['min_pairs_with_history']:
        if extra > thresholds['max_extra_storage_pct']:
            status = 'fail'
        elif any(value is not None and value >= thresholds['min_gain_pct'] for value in gains):
            status = 'pass'
        elif all(value is not None for value in gains):
            status = 'fail'
    return {'status': status, 'thresholds': thresholds, 'parity': parity, 'extra_storage_pct': extra,
            'time_gain_pct': time_gain, 'read_gain_pct': read_gain}
