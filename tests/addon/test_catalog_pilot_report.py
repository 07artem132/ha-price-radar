import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from tools.catalog_pilot_report import InputError, main, measured_capacity, read_database
from test_storage import expect_database


PRIVATE = 'приватна мітка вибраного магазину'
STORE = f'silpo:{PRIVATE}'
NOW = '2025-01-23T08:00:00+02:00'


def save(directory, name, value):
    path = directory / name
    path.write_text(json.dumps(value, ensure_ascii=False), encoding='utf-8')
    return str(path)


def catalog_window(day, revision=17, **target_changes):
    start = f'2025-01-{day}T01:00:00+02:00'
    target = dict(target_id=STORE, target_revision=31, mode='full', supported=True,
                  status='complete', expected_attempts=5, attempts=5, deficit_attempts=0, deficit_seconds=0,
                  reason=PRIVATE)
    target.update(target_changes)
    return dict(window_start=start, window_end=f'2025-01-{day}T05:00:00+02:00', schedule_revision=revision,
                targets_known=True, scheduler_missed=False, targets=[target])


def coverage_snapshot(windows, days=7):
    return dict(days=days, windows=windows, scheduler_missed_windows=0, unknown_target_windows=0,
                unknown_schedule_days=[], storage=dict(database_bytes=90, quota_bytes=100, reserve_bytes=20,
                                                      growth_bytes_30d=-20, days_until_quota=None))


def night(w):
    return dict(window_start=w['window_start'], scope_revision=w['schedule_revision'], duration_seconds=211,
                attempts=5, attempt_limit=10, pause_count=1, wal_bytes=4096, disk_peak_bytes=9000,
                disk_quota_bytes=10000, scan_delay_seconds=2, host_interval_seconds=3,
                extra_rss_bytes=64 * 1024**2, warm_search_p95_ms=299, settings_applied=True,
                removals=dict(received=100, accepted=90, excluded=4, unselected=2, unclassified=1, invalid=2,
                              missing=0, duplicate_count=1))


def test_local_replay_probe_and_scope_change_never_count_as_three_nights(tmp_path, capsys):
    windows = [catalog_window(21), catalog_window(22), catalog_window(23, revision=18)]
    coverage = save(tmp_path, 'coverage.json', coverage_snapshot(windows))
    replay = [dict(mode='replay', host_pauses={'private.example': '2025-01-22T02:00:00+02:00'},
                   targets={'silpo': dict(scope={'id': STORE}, received=9, accepted=7, unselected=2)})]
    diagnostics = tmp_path / 'replay.jsonl'
    diagnostics.write_text('\n'.join(map(json.dumps, replay * 2)), encoding='utf-8')
    probe = dict(trial='control', sku=101, stages=dict(second=dict(wal_written=63)), observed_disk_peak=1000,
                 reserve_above_baseline=123, restore_seconds=3.4,
                 forecast=dict(fixture=dict(deficit_attempts=0, deficit_seconds=0), disk=dict(deficit=0)))
    stream = tmp_path / 'storage.json-stream'
    stream.write_text(json.dumps(probe, indent=2) + json.dumps(dict(probe, trial='doubled', sku=202), indent=2),
                      encoding='utf-8')
    measurements = save(tmp_path, 'measurements.json', dict(version=1, nights={
        w['window_start'][:10]: night(w) for w in windows}))
    result = main(['--stage', '3.9', '--at', NOW, '--coverage', coverage, '--diagnostics', str(diagnostics),
                   '--storage-peak', str(stream), '--measurements', measurements])
    out = capsys.readouterr().out
    assert result == 1
    assert '1 з потрібних 3' in out
    assert 'зміна обсягу' in out and 'Дефіцит диска: 10 Б' in out and 'зміна за 30 діб, Б: -20' in out
    assert 'Replay, не живий доказ: паузи хостів 1' in out and 'Синтетичний замір (×2)' in out and 'WAL 63 Б' in out
    assert PRIVATE not in out and 'private.example' not in out


def test_consecutive_nights_need_bound_measurements_and_never_authorize(tmp_path, capsys):
    windows = [catalog_window(day) for day in (21, 22, 23)]
    coverage = save(tmp_path, 'coverage.json', coverage_snapshot(windows))
    nights = {w['window_start'][:10]: night(w) for w in windows}
    data = dict(version=1, nights=nights, checks=dict(pilot_authorized=True))
    args = ['--stage', '3.9', '--at', NOW, '--coverage', coverage, '--measurements',
            save(tmp_path, 'measurements.json', data)]
    assert main(args) == 0
    out = capsys.readouterr().out
    assert '3 з потрібних 3' in out and 'Рішення й приймання — лише вручну' in out
    assert PRIVATE not in out
    nights['2025-01-22']['scope_revision'] = 16
    nights['2025-01-23']['scan_delay_seconds'] = 4
    save(tmp_path, 'measurements.json', data)
    assert main(args) == 1
    out = capsys.readouterr().out
    assert '2025-01-22: немає прив’язаних вимірів' in out
    assert 'затримка скану/інтервал 4 / 3 с' in out


def _overnight(day, **changes):
    return dict(catalog_window(day, **changes), window_start=f'2025-01-{day}T23:00:00+02:00',
                window_end=f'2025-01-{day + 1}T02:00:00+02:00')


def _recent_nights(directory):
    complete = [_overnight(day) for day in (19, 20, 21)]
    measurements = save(directory, 'nights.json', dict(version=1, checks=dict(pilot_authorized=True),
                        nights={w['window_start'][:10]: night(w) for w in complete}))
    return complete, measurements


def test_previous_three_nights_hold_through_midnight_until_the_open_window_is_due(tmp_path, capsys):
    complete, measurements = _recent_nights(tmp_path)
    active = _overnight(22, status='running')
    args = ['--stage', '3.9', '--measurements', measurements, '--coverage',
            save(tmp_path, 'coverage.json', coverage_snapshot([*complete, active])), '--at']
    for instant in ('2025-01-22T23:15:00+02:00', '2025-01-22T22:01:00Z', '2025-01-23T01:59:59+02:00'):
        assert main([*args, instant]) == 0
        assert '3 з потрібних 3' in capsys.readouterr().out
    assert main([*args, '2025-01-23T02:00:00+02:00']) == 1
    assert '0 з потрібних 3' in capsys.readouterr().out


@pytest.mark.parametrize('missing', [True, False], ids=['missing', 'ambiguous'])
def test_unproven_night_does_not_extend_a_complete_series(tmp_path, capsys, missing):
    complete, measurements = _recent_nights(tmp_path)
    later = [] if missing else [_overnight(22), _overnight(22, revision=18)]
    coverage = save(tmp_path, 'coverage.json', coverage_snapshot([*complete, *later]))
    assert main(['--stage', '3.9', '--coverage', coverage, '--measurements', measurements,
                 '--at', '2025-01-23T00:01:00+02:00']) == 1
    assert '0 з потрібних 3' in capsys.readouterr().out


@pytest.mark.parametrize('changed', [dict(revision=18), dict(target_revision=32), dict(target_id='silpo:other')])
def test_open_window_cannot_inherit_three_nights_for_a_different_selection(tmp_path, capsys, changed):
    complete, measurements = _recent_nights(tmp_path)
    now = '2025-01-22T23:15:00+02:00'
    active = _overnight(22, status='running', **changed)
    coverage = save(tmp_path, 'coverage.json', coverage_snapshot([*complete, active]))
    assert main(['--stage', '3.9', '--coverage', coverage, '--measurements', measurements, '--at', now]) == 1
    out = capsys.readouterr().out
    assert '0 з потрібних 3' in out and PRIVATE not in out and 'silpo:other' not in out


def test_forecast_separates_time_attempts_and_disk_and_binds_all_selected_targets(tmp_path, capsys):
    base = '2025-01-23T01:00:00+02:00'
    end = '2025-01-23T01:01:00+02:00'
    config = dict(window_start=base, window_end=end, attempt_limit=12,
                  disk=dict(database_bytes=100, quota_bytes=140, reserve_bytes=20, doubled_reserve_bytes=51),
                  hosts={'host-private': dict(seconds_per_attempt=5, attempt_limit=13, scan_seconds=1,
                                              scan_blocks=[], paused_until=None)}, shared_attempts={},
                  targets=[dict(target_id=STORE, target_revision=31, host='host-private', opens_at=base, deadline=end,
                                supported=True,
                                roots=[dict(count=50, page_size=10)], overhead_attempts=1, retry_attempts=2,
                                attempt_limit=10, budget_key=None)])
    measurements = save(tmp_path, 'measurements.json', dict(version=1, capacity=config,
                                                           checks=dict(storage_restore=True)))
    coverage = save(tmp_path, 'coverage.json', coverage_snapshot([catalog_window(23)]))
    assert main(['--stage', '5.2', '--at', NOW, '--coverage', coverage, '--measurements', measurements]) == 1
    out = capsys.readouterr().out
    assert 'сторінок 5, спроб 8, дефіцит спроб 0, часу 0 с' in out
    assert float(out.split('сторінок 10, спроб 13, дефіцит спроб 3, часу ', 1)[1].split()[0]) > 0
    assert 'Прогноз ×2:' in out and 'дефіцит диска 11 Б' in out
    assert 'host-private' not in out
    config['targets'][0]['target_id'] = 'silpo:інша адреса'
    config['disk']['doubled_reserve_bytes'] = 25
    config['attempt_limit'] = config['targets'][0]['attempt_limit'] = 15
    config['hosts']['host-private']['seconds_per_attempt'] = 1
    save(tmp_path, 'measurements.json', dict(version=1, capacity=config, checks=dict(storage_restore=True)))
    assert main(['--stage', '5.2', '--at', NOW, '--coverage', coverage, '--measurements', measurements]) == 1
    assert 'не охоплюють увесь чинний вибір' in capsys.readouterr().out
    config['targets'][0]['target_id'] = STORE
    config['targets'][0]['roots'][0]['count'] = None
    config['disk']['doubled_reserve_bytes'] = None
    save(tmp_path, 'measurements.json', dict(version=1, capacity=config, checks=dict(storage_restore=True)))
    assert main(['--stage', '5.2', '--at', NOW, '--coverage', coverage, '--measurements', measurements]) == 1
    out = capsys.readouterr().out
    assert 'дефіцит диска невідомо Б' in out and 'дефіцит спроб невідомо, часу невідомо с' in out


def test_online_aggregate_is_not_seven_bound_selection_windows(tmp_path, capsys):
    windows = [catalog_window(day) for day in range(17, 24)]
    catalog = save(tmp_path, 'coverage.json', coverage_snapshot(windows))
    online = save(tmp_path, 'online.json', dict(sources=[], targets=[{'source': 'prom', 'zone': PRIVATE}],
        coverage=[dict(source='prom', days=days, mode='selection', status='observed', completed_runs=7)
                  for days in (7, 30)], freshness=[dict(source='prom', mode='selection', fresh=1, stale=3)]))
    assert main(['--stage', 'O.4', '--at', NOW, '--coverage', catalog, '--diagnostics', online]) == 1
    out = capsys.readouterr().out
    assert 'Rozetka: вибірка не підтримується' in out and 'повний обхід не підтверджено' in out
    assert '7 діб, вибірка: записів 7, успішних 7' in out and 'застарілі 3' in out
    assert '0 з потрібних 7' in out and PRIVATE not in out


def test_cli_rejects_external_database_and_does_not_print_secret(capsys, monkeypatch):
    monkeypatch.setenv('PRICE_RADAR_PILOT_DSN', 'postgresql://user:secret@example.invalid/catalog')
    assert main(['--stage', '3.8', '--database']) == 2
    out = capsys.readouterr().out
    assert 'перевірте формат' in out and 'secret' not in out and 'example.invalid' not in out


@pytest.mark.asyncio
async def test_pilot_rejects_unsupported_postgresql_before_reading_evidence(old_postgres_dsn, schema):
    parts = urlsplit(old_postgres_dsn)
    dsn = urlunsplit(parts._replace(netloc=parts.netloc.replace('localhost', '127.0.0.1')))
    with pytest.raises(InputError, match='PostgreSQL 17'):
        await read_database(dsn, schema, datetime.now(UTC))


@pytest.mark.asyncio
async def test_saved_receipts_set_the_forecast_before_scope_filtering_and_reject_wrong_counts(
        open_client, postgres_dsn, clock, schema, tmp_path, capsys):
    from test_catalog_worker import choose, enable, page, product, route, setup, until

    raw = page(*(product(i) for i in range(1, 52)), product(52, 'maslo-4980'))
    api, transport, _ = await setup(open_client, postgres_dsn, clock, tmp_path, {route(): raw})
    await choose(api, clock, tmp_path, ['pantry'])
    await enable(api)
    status = await until(api, clock, lambda row: row['state'] == 'complete')
    assert status['accepted'] == 51 and status['received'] == 52
    await api.close()
    before = list(transport.requests)
    parts = urlsplit(postgres_dsn)
    dsn = urlunsplit(parts._replace(netloc=parts.netloc.replace('localhost', '127.0.0.1')))
    reports, _, _, volumes = await read_database(dsn, schema, clock.now(), include_volumes=True)
    window = reports[-1]['windows'][-1]
    target, = window['targets']
    start, end = window['window_start'], window['window_end']
    catalog = {start.date(): [window]}
    selection = dict(target_id=target['target_id'], target_revision=target['target_revision'],
                     host='local', budget_key=None, opens_at=start, deadline=end, attempt_limit=100, supported=True)
    config = dict(window_start=start, window_end=end, targets=[selection], attempt_limit=100, shared_attempts={},
                  disk=dict(database_bytes=1, quota_bytes=100, reserve_bytes=2, doubled_reserve_bytes=4),
                  hosts={'local': dict(seconds_per_attempt=1, attempt_limit=100, scan_seconds=0,
                                       scan_blocks=[], paused_until=None)})
    assert measured_capacity(config, '5.2', catalog, volumes=volumes)
    output = capsys.readouterr().out
    assert 'до об’єднання 52 позицій' in output and 'сторінок 1,' in output and 'сторінок 2,' in output
    assert target['target_id'] not in output
    selection['roots'] = [dict(count=51, page_size=100)]
    assert not measured_capacity(config, '5.2', catalog, volumes=volumes)
    assert 'відрізняються від нічного обходу' in capsys.readouterr().out
    del selection['roots']
    assert not measured_capacity(config, '5.2', catalog, volumes={})
    assert 'дефіцит спроб невідомо' in capsys.readouterr().out
    assert transport.requests == before


@pytest.mark.asyncio
async def test_readonly_postgres_recovers_missed_schedule_without_materializing_it(open_client, postgres_dsn, schema):
    api = await open_client(postgres_dsn)
    await expect_database(api, 'ok')
    await api.close()
    started = datetime(2025, 1, 21, 0, tzinfo=UTC)
    now = started + timedelta(days=2, hours=5)
    conn = await asyncpg.connect(postgres_dsn, server_settings={'search_path': schema})
    try:
        await conn.execute('INSERT INTO catalog_schedule_history (valid_from, schedule) VALUES ($1, $2::jsonb)',
                           started, json.dumps(dict(hours=['01:00', '05:00'], targets=[
                               dict(id=STORE, host='private.invalid', hours=['01:00', '05:00'], revision=31,
                                    mode='full', supported=True)])))
        await conn.execute('INSERT INTO host_pauses (host, until, step) VALUES ($1, $2, 0)',
                           'private.invalid', now + timedelta(hours=1))
        before = await conn.fetchval('SELECT count(*) FROM catalog_capacity_windows')
        parts = urlsplit(postgres_dsn)
        dsn = urlunsplit(parts._replace(netloc=parts.netloc.replace('localhost', '127.0.0.1')))
        reports, _, pauses, volumes = await read_database(dsn, schema, now, include_volumes=True)
        assert volumes == {}
        report7, report30 = reports
        assert report7['scheduler_missed_windows'] == report30['scheduler_missed_windows'] == 3
        assert report7['modes']['full']['missed'] == 3 and report7['modes']['full']['complete'] == 0
        assert [w['targets'][0]['reason'] for w in report7['windows']] == ['scheduler_missed'] * 3
        assert pauses == 1
        assert await conn.fetchval('SELECT count(*) FROM catalog_capacity_windows') == before == 0
        assert await conn.fetchval('SELECT count(*) FROM catalog_capacity_targets') == 0
    finally:
        await conn.close()
