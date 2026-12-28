"""Контрольний корпус для локального пошуку. Запуск: tools/catalog-storage-peak.sh search."""

import json
import os
import platform
from math import ceil
from pathlib import Path
from time import perf_counter_ns

from price_radar.app.server import DATABASE
from catalog_storage_peak_probe import PAGE_SIZE, replies_for
from test_catalog_publication import current
from test_catalog_query_endpoints import API, offers
from test_catalog_worker import enable, setup, until
from test_silpo import LOCAL
from test_store_discovery import body


# Кількість збігів на кожні 100 синтетичних товарів. Корпус включає також
# опубліковану сторінку з replay, яка не збігається з жодним із цих запитів.
_QUERIES = {'молоко': 2, 'греч': 1, 'кава': 4, 'кава зерно': 2, 'сир': 3, 'квас': 0}


def memory_bytes(field):
    for line in Path('/proc/self/status').read_text().splitlines():
        if line.startswith(field + ':'):
            _, amount, unit = line.split()
            assert unit == 'kB'
            return int(amount) * 1024
    raise RuntimeError(f'Немає {field} у /proc/self/status')


async def expand_projection(conn, run_id, pairs, at):
    """Масштабуємо лише читання, без сотень псевдозапитів чи запису тестових днів."""
    await conn.execute("""
        INSERT INTO products (chain, product_id, title, title_norm, norm_version, url, last_seen)
        SELECT 'silpo', i::text, name, lower(name), 1, 'https://example.invalid/' || i, $3
        FROM generate_series($1::integer, $2::integer) i
        CROSS JOIN LATERAL (SELECT (CASE
            WHEN i % 100 < 2 THEN 'Молоко пастеризоване'
            WHEN i % 100 = 2 THEN 'Крупа гречана'
            WHEN i % 100 < 5 THEN 'Кава зернова'
            WHEN i % 100 < 7 THEN 'Кава мелена'
            WHEN i % 100 < 10 THEN 'Сир твердий'
            ELSE 'Зразок асортименту' END) || ' ' || i AS name) n
        """, PAGE_SIZE + 1, pairs, at)
    await conn.execute("""
        INSERT INTO catalog_snapshot (run_id, product_key, card_hash, scope_id, category_keys,
                                      price, stock, unit_price, unit_price_unit, observed_at, fact_hash)
        SELECT $1, p.product_key, remember_catalog_card(p.product_key, title, NULL, NULL,
                 500, 'g', url, NULL, NULL, 'packaged', 1, false, true, 1),
               $2, '{}', 40 + product_id::int % 30, 'in_stock', 2 * (40 + product_id::int % 30),
               'kg', $3, sha256(convert_to(p.product_key, 'UTF8'))
        FROM generate_series($4::integer, $5::integer) i
        JOIN products p ON (p.chain, p.product_id) = ('silpo', i::text)
        """, run_id, LOCAL, at, PAGE_SIZE + 1, pairs)
    await conn.execute("""
        INSERT INTO catalog_display_keys(product_key, card_hash, unit, group_key)
        SELECT product_key, card_hash, 'kg', 'sku:' || product_key FROM catalog_snapshot
        WHERE run_id = $1 AND unit_price_unit = 'kg'
        ON CONFLICT DO NOTHING
        """, run_id)
    assert await conn.fetchval('SELECT count(*) FROM catalog_snapshot WHERE run_id = $1', run_id) == pairs
    for table in ('products', 'catalog_cards', 'catalog_display_keys', 'catalog_snapshot'):
        await conn.execute('ANALYZE ' + table)


async def test_search_preflight(open_client, postgres_dsn, clock):
    directory = Path(os.environ['CATALOG_PEAK_RUN'])
    assert Path(os.environ['PGDATA']).parent == directory and directory.parent.parent == Path('/tmp')
    assert os.environ['PGHOST'] == '127.0.0.1' and os.environ['PGPORT'] == '55450'
    pairs = {'search-small': 6100, 'search': 60_000}[os.environ['CATALOG_PEAK_TRIAL']]
    api, transport, _ = await setup(open_client, postgres_dsn, clock, directory / 'addon', replies_for(PAGE_SIZE, 1))
    baseline = memory_bytes('VmRSS')
    start = perf_counter_ns()
    await enable(api)
    await until(api, clock, lambda state: state['state'] == 'complete')
    first_page_ms = ceil((perf_counter_ns() - start) / 1_000_000)
    publication = await current(api)
    async with api.app[DATABASE].acquire() as conn, conn.transaction():
        await expand_projection(conn, publication['run_id'], pairs, clock.now())
    requests = len(transport.requests)

    async def latency(text):
        request = {'version': 1, 'mode': 'search', 'text': text, 'include_archive': True, 'page_size': 24}
        started = perf_counter_ns()
        result = await body(api, 'POST', API, json=request)
        ms = ceil((perf_counter_ns() - started) / 1_000_000)
        expected = (pairs - PAGE_SIZE) // 100 * _QUERIES[text]
        assert result['total'] == result['offer_total'] == expected
        assert len(result['items']) == min(24, expected)
        assert bool(result['next_cursor']) == (expected > 24)
        for key, offer in offers(result).items():
            expected_price = 40 + int(key.partition(':')[2]) % 30
            assert (offer['source'], offer['status'], offer['price']) == ('catalog', 'live', expected_price)
        return ms

    cold = await latency('молоко')
    for text in _QUERIES:
        await latency(text)
    warm = [await latency(text) for _ in range(1 if pairs < 60_000 else 5) for text in _QUERIES]
    peak = memory_bytes('VmHWM')
    assert len(transport.requests) == requests
    p95 = sorted(warm)[ceil(0.95 * len(warm)) - 1]
    arch = platform.machine().lower()
    report = {'version': 1, 'arch': 'amd64' if arch in ('x86_64', 'amd64') else arch,
              'benchmark': {'pairs': pairs, 'extra_rss_bytes': peak - baseline, 'warm_search_p95_ms': p95},
              'probe': {'samples': len(warm), 'first_search_ms': cold, 'first_page_ms': first_page_ms,
                        'baseline_rss_bytes': baseline, 'peak_rss_bytes': peak, 'synthetic': True}}
    (directory / 'report.json').write_text(json.dumps(report, ensure_ascii=False) + '\n')
