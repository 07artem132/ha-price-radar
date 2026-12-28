import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit

import asyncpg
import pytest

from price_radar.app.online.selection import parse_targets, source_status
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
    assert 'Rozetka: вибірка підтримується; повний обхід не підтверджено' in out
    assert 'OLX: вибірка не підтримується; повний обхід не підтверджено' in out
    assert '7 діб, вибірка: записів 7, успішних 7' in out and 'застарілі 3' in out
    assert '0 з потрібних 7' in out and PRIVATE not in out


def test_first_pilot_requires_twice_the_peak_growth_and_the_backup(tmp_path, capsys):
    start, end = '2025-01-23T01:00:00+02:00', '2025-01-23T01:01:00+02:00'
    disk = dict(database_bytes=100, quota_bytes=125, reserve_bytes=25, peak_growth_bytes=10, backup_bytes=5)
    cap = dict(window_start=start, window_end=end, attempt_limit=10, disk=disk, shared_attempts={},
               hosts={'test': dict(seconds_per_attempt=1, attempt_limit=10, scan_seconds=0,
                                   scan_blocks=[], paused_until=None)},
               targets=[dict(target_id=STORE, target_revision=31, host='test', opens_at=start, deadline=end,
                             supported=True, roots=[dict(count=100, page_size=100)], overhead_attempts=0,
                             retry_attempts=1, attempt_limit=10, budget_key=None)])
    data = dict(version=1, capacity=cap, checks=dict(p0=True, recovery=True, rollback=True), arch='amd64',
                benchmark=dict(pairs=60_000, extra_rss_bytes=64 * 1024**2, warm_search_p95_ms=300))

    def assess(**changes):
        cap['disk'] = {**disk, **changes}
        document = save(tmp_path, 'measurement.json', data)
        code = main(['--stage', '3.8', '--at', NOW, '--measurements', document])
        return code, capsys.readouterr().out

    assert assess()[0] == 0
    assert assess(reserve_bytes=24)[0] == 1
    assert assess(quota_bytes=124)[0] == 1
    assert assess(peak_growth_bytes=11)[0] == 1
    assert assess(backup_bytes=6)[0] == 1
    assert assess(peak_growth_bytes=None)[0] == 1
    assert assess(backup_bytes=None, reserve_bytes=1)[0] == 1
    assert assess(peak_growth_bytes=0)[0] == 1
    assert assess(backup_bytes=True)[0] == 1
    assert assess(reserve_bytes=26)[0] == 1
    assert assess(reserve_bytes=26, quota_bytes=126)[0] == 0
    code, text = assess(reserve_bytes=1, quota_bytes=110)
    assert code == 1 and 'дефіцит диска 15 Б' in text and 'мінімум 25 Б' in text
    assert STORE not in text and PRIVATE not in text


def online_pilot():
    targets = [
        dict(source='maudau', zone='pilot-private', kind='category', key='tualetnyi-papir'),
        dict(source='maudau', zone='pilot-private', kind='product', key='private-item', category='tualetnyi-papir'),
        dict(source='epicentr_online', zone='pilot-private', kind='category', key='tualetnaya-bumaga'),
        dict(source='prom', zone='pilot-private', kind='listing',
             key='https://prom.ua/ua/p1357829570-kontsentrirovannyj-fruktovyj-chaj.html'),
    ]
    selected = parse_targets(targets)
    revisions = dict(selection_revision=4, policy_revision=8, classification_version=1, registry_revision=2)
    diagnostics = dict(enabled=True, revision=4, proof_scope=revisions, sources=source_status(),
                       active_targets=[t.id for t in selected[:3]], targets=[
                           dict(target, scope_reason=None if i < 3 else 'missing_category')
                           for i, target in enumerate(targets)
                       ], windows=[], coverage=[], freshness=[
                           dict(revisions, source='maudau', mode='selection', fresh=3, stale=2, unavailable=0, closed=0),
                           dict(revisions, source='epicentr_online', mode='selection',
                                fresh=0, stale=0, unavailable=0, closed=0),
                       ])
    catalog = [catalog_window(day) for day in range(17, 24)]
    nights = {w['window_start'][:10]: night(w) for w in catalog}
    online_nights = {day: dict(value, attempts=2, attempt_limit=3, scan_delay_seconds=1, online_scope=revisions)
                     for day, value in nights.items()}
    measurements = dict(version=1, nights=nights, online_nights=online_nights)
    for day in nights:
        for target, requests, accepted in zip(selected[:3], (1, 0, 1), (3, 1, 0), strict=True):
            diagnostics['windows'].append(dict(
                revisions, window_day=day, target_id=target.id, source=target.source, mode='selection',
                finished_at=f'{day}T02:00:00+02:00', status='observed' if accepted else 'not_seen',
                reason=None if accepted else 'not_in_selected_slice', requests=requests, inspected=accepted,
                accepted=accepted, excluded=0, unselected=0, unclassified=0, unresolved=0))
    for days in (7, 30):
        diagnostics['coverage'].extend([
            dict(revisions, source='maudau', days=days, mode='selection', status='observed', reason=None,
                 completed_runs=14, requests=7, inspected=28, accepted=28,
                 excluded=0, unselected=0, unclassified=0, unresolved=0),
            dict(revisions, source='epicentr_online', days=days, mode='selection', status='not_seen',
                 reason='not_in_selected_slice',
                 completed_runs=7, requests=7, inspected=0, accepted=0,
                 excluded=0, unselected=0, unclassified=0, unresolved=0),
        ])
    return catalog, diagnostics, measurements


def run_online_pilot(tmp_path, catalog, diagnostics, measurements, *, at=NOW):
    return main(['--stage', 'O.4', '--at', at,
                 '--coverage', save(tmp_path, 'coverage.json', coverage_snapshot(catalog, days=30)),
                 '--diagnostics', save(tmp_path, 'diagnostic.json', diagnostics),
                 '--measurements', save(tmp_path, 'measurements.json', measurements)])


def test_online_pilot_keeps_seven_closed_nights_but_counts_coverage_by_calendar(tmp_path, capsys):
    _, diagnostics, measurements = online_pilot()
    catalog = [_overnight(day) for day in range(17, 24)]
    for window in catalog:
        for records in ('nights', 'online_nights'):
            measurements[records][window['window_start'][:10]]['window_start'] = window['window_start']
    for row in diagnostics['windows']:
        row['finished_at'] = f"{row['window_day']}T23:30:00+02:00"
    catalog.append(_overnight(24, status='running'))
    # О 00:01 25-го останні 7 календарних діб включають лише 5 закритих ночей (19–23).
    diagnostics['coverage'][0].update(completed_runs=10, requests=5, inspected=20, accepted=20)
    diagnostics['coverage'][1].update(completed_runs=5, requests=5)
    assert run_online_pilot(tmp_path, catalog, diagnostics, measurements, at='2025-01-25T00:01:00+02:00') == 0
    out = capsys.readouterr().out
    assert '7 з потрібних 7' in out and 'Повні вікна магазинів окремо від онлайн-вибірки: 7' in out
    assert '7 діб, вибірка: записів 10' in out and '30 діб, вибірка: записів 14' in out
    assert run_online_pilot(tmp_path, catalog, diagnostics, measurements, at='2025-01-25T02:00:00+02:00') == 1
    assert '0 з потрібних 7' in capsys.readouterr().out


def test_online_cli_accepts_shared_page_and_measured_empty_selection_without_permission(tmp_path, capsys):
    catalog, diagnostics, measurements = online_pilot()
    diagnostics['windows'].append(dict(diagnostics['windows'][0], window_day='2025-01-16',
                                      finished_at='2025-01-16T02:00:00+02:00'))
    diagnostics['coverage'][2].update(completed_runs=15, requests=8, inspected=31, accepted=31)
    assert run_online_pilot(tmp_path, catalog, diagnostics, measurements) == 0
    out = capsys.readouterr().out
    assert '7 з потрібних 7' in out
    assert 'Повні вікна магазинів окремо від онлайн-вибірки: 7' in out
    assert 'Повний обхід, 2025-01-23:' in out and 'спроби 5 / 10' in out
    assert 'Онлайн-вибірка, 2025-01-23:' in out and 'спроби 2 / 3' in out
    assert 'дефіцит спроб 0' in out and 'застарілі 2' in out
    assert '7 діб, вибірка: записів 14' in out and '30 діб, вибірка: записів 15' in out
    assert 'Рішення й приймання — лише вручну' in out
    assert PRIVATE not in out and 'pilot-private' not in out and 'private-item' not in out
    assert not any(ident in out for ident in diagnostics['active_targets'])


@pytest.mark.parametrize('damage', [
    'duplicate', 'ambiguous_day', 'incomplete_target', 'missing_target', 'changed_target', 'changed_revision',
    'wrong_run_mode',
    'wrong_source', 'wrong_coverage_mode', 'wrong_coverage_revision', 'duplicate_coverage', 'missing_total',
    'mismatched_total', 'wrong_freshness_mode', 'wrong_freshness_revision', 'missing_freshness_count', 'disabled',
    'missing_online_measurement', 'changed_measurement_revision', 'online_attempts', 'online_budget', 'scan_delay',
    'full_scan_delay', 'replay',
])
def test_online_cli_does_not_accept_unbound_or_incomplete_evidence(damage, tmp_path, capsys):
    catalog, diagnostics, measurements = online_pilot()
    diagnostics['targets'].pop()  # Приховану політикою ціль покриває окремий позитивний сценарій.
    runs = diagnostics['windows']
    for row in (*runs, *diagnostics['coverage']):
        if row['source'] == 'epicentr_online':
            row.update(status='observed', reason=None, inspected=row.get('completed_runs', 1),
                       accepted=row.get('completed_runs', 1))
    diagnostics['freshness'][-1]['fresh'] = 1
    latest = measurements['online_nights']['2025-01-23']
    last = runs[-1]
    if damage == 'duplicate':
        runs.insert(-1, dict(last, status='partial', reason='incomplete_source_evidence'))
    elif damage == 'ambiguous_day':
        catalog.append(dict(catalog[-1], window_start='2025-01-23T02:00:00+02:00'))
    elif damage == 'incomplete_target':
        for row in (*runs, *diagnostics['coverage']):
            if row['source'] == 'epicentr_online':
                row.update(status='partial', reason='incomplete_source_evidence', unresolved=1)
    elif damage == 'missing_target':
        runs.pop()
    elif damage == 'changed_target':
        diagnostics['targets'][0]['zone'] = 'another-private-zone'
    elif damage == 'changed_revision':
        last['policy_revision'] -= 1
    elif damage == 'wrong_run_mode':
        last['mode'] = 'full'
    elif damage == 'wrong_source':
        last['source'] = 'maudau'
    elif damage == 'wrong_coverage_mode':
        diagnostics['coverage'][-1]['mode'] = 'full'
    elif damage == 'wrong_coverage_revision':
        diagnostics['coverage'][-1]['selection_revision'] -= 1
    elif damage == 'duplicate_coverage':
        diagnostics['coverage'].append(diagnostics['coverage'][-1].copy())
    elif damage == 'missing_total':
        del diagnostics['coverage'][-1]['requests']
    elif damage == 'mismatched_total':
        diagnostics['coverage'][-1]['completed_runs'] += 1
    elif damage == 'wrong_freshness_mode':
        diagnostics['freshness'][-1]['mode'] = 'full'
    elif damage == 'wrong_freshness_revision':
        diagnostics['freshness'][-1]['registry_revision'] -= 1
    elif damage == 'missing_freshness_count':
        del diagnostics['freshness'][-1]['closed']
    elif damage == 'disabled':
        diagnostics['enabled'] = False
    elif damage == 'missing_online_measurement':
        del measurements['online_nights']
    elif damage == 'changed_measurement_revision':
        latest['online_scope'] = dict(latest['online_scope'], registry_revision=3)
    elif damage == 'online_attempts':
        latest['attempts'] = 1
    elif damage == 'online_budget':
        latest['attempt_limit'] = 1
    elif damage == 'scan_delay':
        latest['scan_delay_seconds'] = 4
    elif damage == 'full_scan_delay':
        measurements['nights']['2025-01-23']['scan_delay_seconds'] = 4
    elif damage == 'replay':
        diagnostics['mode'] = 'replay'
    assert run_online_pilot(tmp_path, catalog, diagnostics, measurements) == (2 if damage == 'replay' else 1)
    out = capsys.readouterr().out
    assert ('Результат не зараховано' if damage == 'replay' else 'Технічні умови не підтверджено') in out
    assert 'pilot-private' not in out and 'another-private-zone' not in out and 'private-item' not in out


def test_online_cli_does_not_merge_identical_targets_from_other_scopes_or_modes(tmp_path, capsys):
    catalog, diagnostics, measurements = online_pilot()
    last = diagnostics['windows'][-1]
    diagnostics['windows'].extend([
        dict(last, mode='full', status='unavailable'),
        dict(last, selection_revision=3, status='unavailable'),
    ])
    diagnostics['coverage'].extend([
        dict(diagnostics['coverage'][-1], mode='full', completed_runs=999),
        dict(diagnostics['coverage'][-1], selection_revision=3, completed_runs=999),
    ])
    diagnostics['freshness'].append(dict(diagnostics['freshness'][-1], selection_revision=3, fresh=999))
    assert run_online_pilot(tmp_path, catalog, diagnostics, measurements) == 0
    assert '7 з потрібних 7' in capsys.readouterr().out


@pytest.mark.asyncio
async def test_readonly_online_proof_uses_only_current_selection_and_counts_empty_source(
        open_client, postgres_dsn, clock, schema):
    from price_radar.app.server import DATABASE
    from test_online_service import MAU, MAU_URL, _budget, _online, _response, _target
    from test_product_panel import ready

    api = await open_client(postgres_dsn)
    await ready(api)
    service, _ = _online(api, clock, {('GET', MAU_URL): _response('maudau/product.html')})
    target = _target('maudau', MAU)
    for revision in (0, 1):
        # Однакова ціль і день, але дві окремі редакції вибору.
        await service.save_selection({'revision': revision, 'targets': [target]})
        job, = await service.jobs(clock.today())
        assert (await service.run(job, budget=_budget))['status'] == 'observed'
        clock.advance(timedelta(seconds=3))
    public = await service.selection()
    assert public['coverage'][0]['completed_runs'] == 2
    parts = urlsplit(postgres_dsn)
    dsn = urlunsplit(parts._replace(netloc=parts.netloc.replace('localhost', '127.0.0.1')))
    _, proof, _, _ = await read_database(dsn, schema, clock.now())
    item, = proof['windows']
    assert item['mode'] == 'selection' and item['selection_revision'] == proof['proof_scope']['selection_revision'] == 2
    assert [(row['days'], row['completed_runs'], row['requests']) for row in proof['coverage']] == [(7, 1, 1), (30, 1, 1)]

    # Нова ціль іще не давала пропозицій. Це виміряні нулі, а не підстава зарахувати старі ночі.
    await service.save_selection({'revision': 2, 'targets': [_target('maudau', 'empty-listing')]})
    async with api.app[DATABASE].acquire() as conn:
        await conn.execute("""
            INSERT INTO settings (key, value) VALUES ('policy.catalog_enabled', 'false')
            ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """)
    _, proof, _, _ = await read_database(dsn, schema, clock.now())
    assert proof['enabled'] is False and not proof['windows'] and not proof['coverage']
    assert proof['freshness'] == [dict(proof['proof_scope'], source='maudau', mode='selection',
                                      fresh=0, stale=0, unavailable=0, closed=0)]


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
