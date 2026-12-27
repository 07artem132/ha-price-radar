"""Run with pytest -s to print a forecast from recorded public counters, not a nightly run."""

from dataclasses import asdict, replace
from datetime import timedelta
import json

import pytest

from price_radar.app.catalog.capacity import (
    HostLimit, Root, Target, configure_storage, measure_storage, plan_window, storage_gate,
)
from price_radar.app.catalog.worker import _ROUTES
from price_radar.app.online.selection import source_status
from price_radar.app.providers.zakaz import ZAKAZ_CHAINS

from test_catalog_capacity import capacity_db  # noqa: F401
from test_price_collection import fixture as zakaz_fixture


# docs/research/catalog.md: these are sums of recorded per-root count_available,
# before deduplication. Missing roots and full-store counters are NOT zero.
_ZAKAZ_LOWER_BOUNDS = {
    'alcohub': ('482779001', 7472, 81), 'auchan': ('48246401', 27227, 288),
    'biotus': ('482918001', 1537, 20), 'cosmos': ('48225531', 14198, 158),
    'ekomarket': ('482800030', 7825, 92), 'epicentr': ('482374001', 24710, 263),
    'masterzoo': ('482917587', 6466, 68), 'megamarket': ('482676003', 24919, 263),
    'metro': ('48215610', 26843, 284), 'novus': ('482010105', 19532, 212),
    'okwine': ('482659678', 2244, 31), 'ultramarket': ('482776003', 24963, 262),
    'winetime': ('482550001', 10073, 113), 'zaraz': ('482778001', 32593, 340),
}


def _report(plan):
    result = {}
    for key, forecast in plan.targets.items():
        row = asdict(forecast)
        if forecast.expected_attempts is None:
            row.update(deficit_attempts=None, deficit_seconds=None)
        result[key] = row
    return result


@pytest.mark.asyncio
async def test_offline_observed_provider_capacity(capacity_db, clock):
    now = clock.now()
    end = now + timedelta(hours=5)
    # Production page widths; the counters are recorded observations, not replay completions.
    known = {
        'silpo:1998': ('silpo', (17772,), 0, 'full'),
        'varus:130723': ('varus', (76484,), 0, 'full'),
        'atb:selected:milk,japanese_food': ('atb', (291, 3), 3, 'sample'),
    }
    online = {source['source']: source for source in source_status()}
    unavailable = {
        'atb:full': (_ROUTES['atb'][0], 'full_store_inventory_unverified'),
        'avrora:2771': ('avrora.ua', 'branch_availability_requires_product_requests'),
        'eva:eva-329': ('eva.ua', 'search_is_bounded_and_branch_inventory_unavailable'),
        **{source: (f'{source}.ua', capability['reason']) for source, capability in online.items()
           if not capability['supported']},
    }
    # Independently stress time and attempts. These are deterministic assumptions,
    # not an estimate of production HA latency or measured overnight windows.
    host_limits = {host: HostLimit(1, remaining_attempts=3600 if route == 'zakaz' else 900)
                   for route, (host, _) in _ROUTES.items()}
    short_window_limits = {**host_limits, _ROUTES['varus'][0]: HostLimit(1, remaining_attempts=200)}
    fixture = zakaz_fixture('catalog-pages')
    exact_zakaz_roots = {
        'metro': fixture['metro']['first']['count'],
        'biotus': fixture['biotus']['first_and_last']['count'],
    }
    assert exact_zakaz_roots == {'metro': 687, 'biotus': 40}
    result = {
        'source': 'docs/research/catalog.md and ZAKAZ catalog-pages.json; no provider traffic',
        'baseline_counts_by_full_or_selected_root': {key: v[1] for key, v in known.items()},
        'zakaz_recorded_partial_counts_and_pages': _ZAKAZ_LOWER_BOUNDS,
        'zakaz_recorded_root_counts_only': exact_zakaz_roots,
        'unsupported_reasons': {key: v[1] for key, v in unavailable.items()},
        'time_assumptions': {'window_seconds': 18000, 'seconds_per_attempt': 1, 'measured_ha_latency_seconds': None},
        'attempt_assumptions': {'zakaz_host': 3600, 'each_other_host_and_target': 900, 'retries_added': 0},
        'stress_overrides': {'silpo_deadline_seconds': 300, 'varus_host_attempts': 200},
        'scenarios': {},
    }
    async with capacity_db.acquire() as conn:
        for growth in (1, 2):
            revision = growth * 3
            targets = []
            for key, (route, counts, overhead, mode) in known.items():
                host, width = _ROUTES[route]
                targets.append(Target(key, host, now, end, revision,
                                      tuple(Root(count * growth, width) for count in counts),
                                      mode=mode, overhead_attempts=overhead, attempt_limit=900))
            for key, (host, _) in unavailable.items():
                targets.append(Target(key, host, now, end, revision, None, supported=False))
            host, width = _ROUTES['zakaz']
            bounded = []
            for chain in ZAKAZ_CHAINS:
                recorded = _ZAKAZ_LOWER_BOUNDS.get(chain)
                key = f'{chain}:{recorded[0] if recorded else "unmeasured"}'
                root_count = exact_zakaz_roots.get(chain)
                partial = (Root(root_count * growth, width),) if root_count is not None else None
                unknown = Target(key, host, now, end, revision, partial, overhead_attempts=1,
                                 attempt_limit=900, roots_complete=False)
                targets.append(unknown)
                if recorded:
                    # Packing all recorded records into one root is deliberately optimistic:
                    # actual remaining roots and their rounding can only add requests.
                    bounded.append(replace(unknown, roots=(Root(recorded[1] * growth, width),), roots_complete=True))
            kwargs = dict(window_start=now, window_end=end, now=now,
                          remaining_attempts=sum(limit.remaining_attempts for limit in host_limits.values()))
            full = await plan_window(conn, **kwargs, host_limits=host_limits, schedule_revision=revision, targets=targets)
            floor = await plan_window(conn, **kwargs, host_limits=host_limits, schedule_revision=revision + 1,
                                      targets=bounded)
            # Separate controlled shortages; they must not be reported as the default forecast.
            short = [replace(target, deadline=now + timedelta(seconds=300)) if target.target_id == 'silpo:1998'
                     else target for target in targets]
            stress = await plan_window(conn, **kwargs, host_limits=short_window_limits, schedule_revision=revision + 2,
                                       targets=short)
            online_selection = {
                source: {'selection_max_attempts_per_target': capability['max_requests_per_target'],
                         # A fixed selection is not a survey of product counts; even a doubled
                         # remote catalogue does not lift the explicit request bound.
                         'full_store_items': None, 'full_traversal_attempts': None}
                for source, capability in online.items() if capability['supported']
            }
            result['scenarios'][growth] = {'full_or_selected': _report(full), 'zakaz_optimistic_floor_only': _report(floor),
                                           'online_selection': online_selection, 'stress': _report(stress),
                                           'peak_database_and_wal_bytes': None}
            assert all(full.targets[key].reason == 'unsupported' and key not in full.queue for key in unavailable)
            assert len(full.targets) == len(ZAKAZ_CHAINS) + len(known) + len(unavailable)
            metro = full.targets['metro:48215610']
            assert (metro.expected_pages, metro.expected_attempts, metro.reason) == (None, None, 'count_unknown')
            assert metro.reserved_attempts == (8 if growth == 1 else 15)
            assert floor.targets['metro:48215610'].expected_pages == (269 if growth == 1 else 537)
            assert full.targets['atb:selected:milk,japanese_food'].expected_attempts == (13 if growth == 1 else 21)
            assert any(item.deficit_attempts > 0 for item in floor.targets.values()) == (growth == 2)
            assert all(full.targets[key].reason is None for key in known)
            silpo = stress.targets['silpo:1998']
            assert silpo.expected_pages == (178 if growth == 1 else 356)
            assert silpo.deficit_attempts == 0
            assert (silpo.deficit_seconds > 0) == (growth == 2)
            varus = stress.targets['varus:130723']
            assert varus.expected_pages == (153 if growth == 1 else 306)
            assert varus.deficit_attempts == (0 if growth == 1 else 106)
            assert varus.deficit_seconds == 0

        size = await measure_storage(conn, now=now)
        assert size is not None and size > 0
        unknown_disk = await storage_gate(conn)
        assert unknown_disk == 'storage_unknown'
        await configure_storage(conn, quota_bytes=1, reserve_bytes=1)
        insufficient_disk = await storage_gate(conn)
        assert insufficient_disk == 'storage_insufficient'
        result['storage'] = {'actual_scratch_database_bytes': size, 'available_ha_disk_bytes': None,
                             'installed_ha_growth_bytes': None, 'unconfigured_guard': unknown_disk,
                             'guard_with_one_byte_quota': insufficient_disk}
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
