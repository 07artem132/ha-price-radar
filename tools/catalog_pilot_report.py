"""Звіт для ручного приймання, а не запуск або схвалення пілоту."""

import argparse
import asyncio
import json
import math
import os
import re
from collections import Counter, defaultdict
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import asyncpg

from price_radar.app.catalog.calendar import coverage, measured_volumes
from price_radar.app.catalog.capacity import HostLimit, Root, ScheduleWindow, Target, forecast_window, storage_reserve
from price_radar.app.clock import KYIV
from price_radar.app.db import postgres_version_error, read_active_host_pauses
from price_radar.app.online.selection import parse_targets, source_status
from price_radar.app.online.service import selection_diagnostics
from price_radar.app.providers.zakaz import ZAKAZ_CHAINS

_DAY = timedelta(days=1)
_STAGES = ('3.8', '3.9', '4.5', '5.2', '5.4', 'O.4')
_CHAINS = {**ZAKAZ_CHAINS, 'silpo': 'Сільпо', 'varus': 'VARUS', 'atb': 'АТБ', 'avrora': 'Аврора',
           'eva': 'EVA', 'zakaz': 'ZAKAZ'}
_PAUSES = {'host_paused', 'pause', 'paused', 'http_403', 'http_429', 'http_503'}
_ATTEMPT_DENIALS = {'host_budget_exhausted', 'chain_budget_exhausted', 'attempt_budget'}
_TIME_DENIALS = {'outside_window', 'night_changed', 'deadline', 'time_budget'}
_ONLINE_REVISIONS = ('selection_revision', 'policy_revision', 'classification_version', 'registry_revision')
_ONLINE_COUNTS = ('requests', 'inspected', 'accepted', 'excluded', 'unselected', 'unclassified', 'unresolved')
_ONLINE_FRESHNESS = {'fresh': 'свіжі', 'stale': 'застарілі', 'unavailable': 'недоступні', 'closed': 'закриті'}
_ONLINE_FINISHED = {'observed': {None}, 'not_seen': {'not_in_selected_slice', 'http_404'},
                    'closed': {'listing_gone', 'http_410'}}
_CHECKS = {
    'p0': 'закриті передумови 0.1–0.3, 1.1–1.9, 2.1–2.12, 3.1–3.7 та 3.12–3.14',
    'recovery': 'перевірено відновлення з резервної копії',
    'rollback': 'перевірено відкат',
    'pilot_authorized': 'автор вручну дозволив 3.8: один Сільпо, amd64, три вікна',
    'pilot_accepted': 'автор вручну прийняв 3.9',
    'varus_accepted': 'автор вручну прийняв розширення VARUS',
    'control_night': 'відбулася окрема контрольна ніч',
    'unavailable_prices': 'недоступні SKU звірено з валідними цінами',
    'storage_restore': 'виміряний диск і відновлення в цільовому середовищі',
}
_SPACE = re.compile(r'\s*')
_CHECKS_BY_STAGE = {
    '3.8': ('p0', 'recovery', 'rollback'), '3.9': ('pilot_authorized',),
    '4.5': ('pilot_accepted', 'control_night', 'unavailable_prices', 'storage_restore'),
    '5.2': ('storage_restore',), '5.4': ('control_night', 'storage_restore'), 'O.4': (),
}

_HELP = '''
Локальні джерела (можна поєднувати):
  --coverage: JSON відповіді /products/catalog/coverage за 7 і/або 30 днів.
  --diagnostics: JSON /health чи /products/catalog/online/selection, або JSONL
    tools.collect_archive. Звичайна відповідь API показує лише зведення.
    Для O.4 використовуйте --database або його локальний знімок діагностики
    з proof_scope, active_targets і windows. Replay не доводить живу ніч.
  --storage-peak: JSON або потік JSON від tools/catalog-storage-peak.sh.
    Синтетичні контрольні заміри не доводять квоту зовнішнього диска.
  --database: тільки локальна вже мігрована БД PostgreSQL 17+ через PRICE_RADAR_PILOT_DSN.
    Використовуйте роль читання й копію БД. Працює лише на поточний момент.
    На етапах 4.5, 5.2, 5.4 використовує фактичні сторінки останнього
    вікна до відсіву й об’єднання. Поля roots, overhead_attempts і retry_attempts
    у файлі можна пропустити. Сума двох лімітів службових і повторних спроб
    не знижує виміряного навантаження. Суперечність ручних і фактичних обсягів
    не дає прийняти результат. Незавершена філія не отримує вчорашніх цифр.
    Ім’я localhost не приймається:
    лише 127.0.0.1, ::1 або абсолютний каталог Unix-сокета (?host=/…).
  --measurements: об'єкт JSON version=1 з вимірами того самого середовища.
    checks: об'єкт явних підтверджень автора (true/false): p0, recovery,
      rollback, pilot_authorized, pilot_accepted, varus_accepted, control_night,
      unavailable_prices, storage_restore. Невідоме поле пропустіть.
    arch: "amd64". benchmark: {pairs, extra_rss_bytes, warm_search_p95_ms}
      для теплого локального пошуку при 60000 парах.
    nights: повні обходи за датою початку вікна (Київ, YYYY-MM-DD);
    для 3.9, 4.5, 5.4 та O.4 кожна ніч: {window_start, scope_revision, duration_seconds,
      attempts, attempt_limit, pause_count, wal_bytes, disk_peak_bytes,
      disk_quota_bytes, scan_delay_seconds, host_interval_seconds}; для 3.9
      додайте {extra_rss_bytes, warm_search_p95_ms, settings_applied, removals:
      {received, accepted, excluded, unselected, unclassified, invalid, missing,
      duplicate_count}} — зафіксований відсів, нулі лише для виміряних нулів.
    online_nights: для O.4 такі самі поля, але виміри окремо для онлайн-вибірки,
      з online_scope (поля selection_revision, policy_revision,
      classification_version, registry_revision із proof_scope цього знімка).
    capacity: {window_start, window_end, attempt_limit, disk: {database_bytes,
      quota_bytes, reserve_bytes, doubled_reserve_bytes, peak_growth_bytes,
      backup_bytes}, hosts: {псевдонім:
      {seconds_per_attempt, attempt_limit, scan_seconds, scan_blocks,
      paused_until}}, shared_attempts: {псевдонім: ліміт}, targets:
      [{target_id, target_revision, host, opens_at, deadline, supported, roots: [{count, page_size}],
      overhead_attempts, retry_attempts, attempt_limit, budget_key}]}.
      target_id має дорівнювати значенню з локального звіту охоплення.
      Він використовується для звірки вибору, але не друкується.
      Фактичні count до дедуплікації; scan_blocks — пари меж з часовою зоною;
      явний null означає відсутню паузу або відсутній окремий спільний ліміт.
      До першого пілоту (3.8) на цільовій БД виміряйте peak_growth_bytes
      (пік приросту без копії, з WAL і відновленням) і backup_bytes (зайняті
      копією байти). Потрібен reserve_bytes ≥ 2 × peak_growth_bytes + backup_bytes.
      Синтетичний --storage-peak не замінює вимірів середовища.
      Для ×2 множаться тільки count; резерв диска ×2 має бути виміряним,
      а накладні спроби, паузи та ліміти лишаються тими самими.
Вихід: 0 — автоматизовані технічні умови підтверджені (не дозвіл);
       1 — неповні дані або перевищення; 2 — помилка вводу/читання.
'''


class InputError(ValueError):
    pass


class Parser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, 'Некоректні аргументи. Див. --help.\n')


def objects(path):
    """Зчитує об'єкт, масив об'єктів, JSONL або потік форматованих JSON."""
    text = Path(path).read_text(encoding='utf-8-sig')
    decoder = json.JSONDecoder()
    pos = 0
    while (pos := _SPACE.match(text, pos).end()) < len(text):
        value, pos = decoder.raw_decode(text, pos)
        for row in value if isinstance(value, list) else (value,):
            yield mapping(row)


def mapping(value):
    if not isinstance(value, dict):
        raise InputError
    return value


def rows(value):
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise InputError
    return value


def moment(value):
    stamp = datetime.fromisoformat(value) if isinstance(value, str) else value
    if not isinstance(stamp, datetime) or stamp.utcoffset() is None:
        raise InputError
    return stamp


def reading(value, *, integer=False):
    if type(value) is int and value >= 0:
        return value
    if not integer and type(value) is float and math.isfinite(value) and value >= 0:
        return value
    return None


def count(value):
    n = reading(value, integer=True)
    if n is None:
        raise InputError
    return n


def positive(value):
    n = reading(value)
    if n is None or n == 0:
        raise InputError
    return n


def print_value(value):
    return 'невідомо' if value is None else f'{value:g}' if isinstance(value, float) else str(value)


def ratio(row, first, second):
    a, b = (reading(row.get(k)) for k in (first, second))
    return f'{print_value(a)} / {print_value(b)}', a is not None and b is not None and b > 0 and a <= b


def local_connection(dsn, schema):
    url = urlsplit(dsn)
    query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
    if (url.scheme not in {'postgres', 'postgresql'} or url.fragment or not url.path.startswith('/')
            or not re.fullmatch(r'[a-zA-Z0-9_-]+', unquote(url.path[1:]))
            or not re.fullmatch(r'[a-zA-Z_][a-zA-Z0-9_]{0,62}', schema) or query.keys() - {'host'}):
        raise InputError
    if 'host' in query:
        if len(query['host']) != 1 or url.hostname is not None or url.port is not None:
            raise InputError
        host, = query['host']
        if not host.startswith('/') or ',' in host or '\x00' in host:
            raise InputError
    else:
        host = url.hostname
        if host not in {'127.0.0.1', '::1'}:
            raise InputError
    return dict(host=host, port=url.port or 5432, database=unquote(url.path[1:]),
                user=unquote(url.username) if url.username else None,
                password=unquote(url.password) if url.password is not None else None,
                ssl=False, timeout=5, command_timeout=15,
                server_settings={'search_path': f'"{schema}"', 'timezone': 'UTC', 'default_transaction_read_only': 'on'})


class ReadConnection:
    def __init__(self, conn):
        self.conn = conn

    @asynccontextmanager
    async def acquire(self):
        yield self.conn


async def read_database(dsn, schema, now, *, include_volumes=False):
    conn = await asyncpg.connect(**local_connection(dsn, schema))
    try:
        if error := postgres_version_error(conn):
            raise InputError(error)
        await conn.set_type_codec('jsonb', schema='pg_catalog', encoder=json.dumps, decoder=json.loads)
        async with conn.transaction(isolation='repeatable_read', readonly=True):
            database = ReadConnection(conn)
            reports = [await coverage(database, now, days) for days in (7, 30)]
            volumes = None
            if include_volumes:
                windows = reports[-1]['windows']
                volumes = await measured_volumes(conn, windows[-1], now) if windows else {}
            # Явне глобальне вимкнення в БД забороняє новий збір, навіть якщо старі записи лишилися.
            enabled = await conn.fetchval("SELECT value FROM settings WHERE key = 'policy.catalog_enabled'")
            online = await selection_diagnostics(conn, now=now, today=now.astimezone(KYIV).date(),
                                                 enabled=enabled is not False, include_windows=True)
            pauses = await read_active_host_pauses(conn, now)
        return reports, online, len(pauses), volumes
    finally:
        await conn.close()


def coverage_report(inputs, now):
    today = now.astimezone(KYIV).date()
    reports = {}
    for data in inputs:
        days = data.get('days')
        if days not in (7, 30) or days in reports or 'windows' not in data:
            raise InputError
        reports[days] = data
    latest = {}
    for days in (7, 30):
        data = reports.get(days)
        if data is None:
            print(f'Охоплення каталогів за {days} діб: немає звіту.')
            continue
        totals = Counter()
        windows = defaultdict(list)
        oldest = today - (days - 1) * _DAY
        for w in rows(data['windows']):
            start, end = moment(w.get('window_start')), moment(w.get('window_end'))
            day = start.astimezone(KYIV).date()
            if end <= start or start > now or day < oldest:
                raise InputError
            targets = rows(w.get('targets'))
            windows[day].append(w)
            for target in targets:
                chain = chain_key(target)
                mode = {'full': 'повний', 'sample': 'вибірка'}.get(target.get('mode'), 'невідомий режим')
                status = {'complete': 'повні', 'missed': 'пропущені', 'unsupported': 'непокриті'}.get(
                    target.get('status'), 'без результату')
                totals[_CHAINS.get(chain, 'Інші мережі'), mode, status] += 1
        print(f'Охоплення каталогів за {days} діб (цілі × вікна):')
        for (chain, mode, status), amount in sorted(totals.items()):
            print(f'  {chain}, {mode}, {status}: {amount}')
        for key, label in (('scheduler_missed_windows', 'пропуски планувальника'),
                           ('unknown_target_windows', 'вікна з невідомими цілями')):
            print(f'  {label}: {print_value(reading(data.get(key), integer=True))}')
        missing = data.get('unknown_schedule_days')
        if missing is not None and not isinstance(missing, list):
            raise InputError
        print(f'  дні без відомого розкладу: {len(missing) if missing is not None else "невідомо"}')
        if missing:
            missing_days = sorted(d if type(d) is date else date.fromisoformat(d) for d in missing)
            print('  Без розкладу: ' + ', '.join(map(str, missing_days)) + '.')
        latest = windows
    return reports, latest


def chain_key(target):
    key = target.get('target_id')
    return key.partition(':')[0] if isinstance(key, str) else None


def scope(w):
    return (w.get('schedule_revision'), frozenset((t.get('target_id'), t.get('target_revision'), t.get('mode'),
             t.get('supported')) for t in rows(w.get('targets'))))


def full_window(w, stage, expansion):
    if (w.get('targets_known') is not True or w.get('scheduler_missed') is not False
            or type(w.get('schedule_revision')) is not int):
        return False
    targets = rows(w.get('targets'))
    if not targets or any(type(t.get('supported')) is not bool or type(t.get('target_revision')) is not int
                          or not isinstance(t.get('target_id'), str) for t in targets):
        return False
    if len({t['target_id'] for t in targets}) != len(targets):
        return False
    relevant = [t for t in targets if t['supported']]
    chains = {chain_key(t) for t in relevant}
    if stage == '3.9' and (len(targets) != 1 or chains != {'silpo'}):
        return False
    if stage == '4.5' and (any(t.get('supported') is False for t in targets)
                           or expansion == 'varus' and ('varus' not in chains or chains - {'silpo', 'varus'})
                           or expansion == 'zakaz' and not chains.intersection(ZAKAZ_CHAINS.keys() | {'zakaz'})):
        return False
    return bool(relevant) and all(t.get('mode') == 'full' and t.get('status') == 'complete'
                                 for t in relevant)


def last_due_day(windows, now):
    """Ніч належить даті початку, навіть коли її дедлайн — вже наступного дня."""
    today = now.astimezone(KYIV).date()
    day = today if today in windows else today - _DAY
    entries = windows.get(day, ())
    if len(entries) != 1:
        return None
    current, = entries
    if moment(current['window_end']) <= now:
        return day
    previous = windows.get(day - _DAY, ())
    if (len(previous) != 1 or moment(previous[0]['window_end']) > moment(current['window_start'])
            or current.get('targets_known') is not True or scope(current) != scope(previous[0])
            or len(current['targets']) != len(previous[0]['targets'])):
        return None
    return day - _DAY


def catalog_streak(windows, stage, expansion, now):
    closed = {}
    for day, entries in sorted(windows.items()):
        entries = [w for w in entries if moment(w['window_end']) <= now]
        if not entries:
            continue
        if len(entries) != 1:
            print(f'  {day}: неоднозначні вікна, не зараховано.')
            continue
        w, = entries
        closed[day] = w
    previous = None
    streak = {}
    for day, w in closed.items():
        current = scope(w) if w.get('targets_known') is True else None
        if previous is not None and current is not None and current != previous:
            print(f'  {day}: зміна обсягу або редакції цілей.')
        targets = rows(w.get('targets'))
        estimates = [(reading(t.get('deficit_attempts'), integer=True), reading(t.get('deficit_seconds')))
                     for t in targets if t.get('supported') is True and
                     reading(t.get('expected_attempts'), integer=True) is not None]
        supported = sum(t.get('supported') is True for t in targets)
        unknown = supported - sum(a is not None and b is not None for a, b in estimates)
        pressure = sum(a for a, _ in estimates if a is not None)
        seconds = sum(b for _, b in estimates if b is not None)
        pauses = sum(t.get('attempt_status') == 'paused' or
                     isinstance(t.get('reason'), str) and t['reason'] in _PAUSES for t in targets)
        print(f'  {day}: цілей {len(targets)}, непокритих {sum(t.get("supported") is False for t in targets)}, '
              f'паузи в останньому стані {pauses}; відомий дефіцит спроб {pressure}, часу {seconds:g} с, '
              f'без прогнозу {unknown}.')
        if current is None or current != previous or day - _DAY not in streak:
            streak.clear()
        if current is not None and full_window(w, stage, expansion):
            streak[day] = w
        else:
            streak.clear()
        previous = current
    if last_due_day(windows, now) not in streak:
        return {}, 0
    return streak, len(streak)


def storage_report(probes, reports):
    data = reports.get(30, reports.get(7, {})).get('storage')
    if data is None:
        print('Сховище БД: немає звіту.')
    else:
        data = mapping(data)
        growth = data.get('growth_bytes_30d')
        print('Сховище БД: ' + '; '.join(f'{label}: {print_value(value)}'
              for label, value in (('розмір, Б', reading(data.get('database_bytes'))),
                                   ('квота, Б', reading(data.get('quota_bytes'))),
                                   ('резерв, Б', reading(data.get('reserve_bytes'))),
                                   ('зміна за 30 діб, Б', growth if type(growth) is int else None),
                                   ('діб до квоти', reading(data.get('days_until_quota'))))))
        numbers = [reading(data.get(k), integer=True) for k in ('database_bytes', 'reserve_bytes', 'quota_bytes')]
        if None not in numbers:
            used, reserve, quota = numbers
            print(f'  Дефіцит диска: {max(0, used + reserve - quota)} Б.')
    for probe in probes:
        trial = {'control': 'контроль', 'doubled': '×2', 'no-package': 'без фасування'}.get(probe.get('trial'))
        if not trial or 'observed_disk_peak' not in probe:
            raise InputError
        second = mapping(mapping(probe.get('stages', {})).get('second', {}))
        forecast = mapping(probe.get('forecast', {}))
        fixture = mapping(forecast.get('fixture', {}))
        disk = mapping(forecast.get('disk', {}))
        print(f'  Синтетичний замір ({trial}), не доказ зовнішньої квоти: '
              f'SKU {print_value(reading(probe.get("sku")))}, '
              f'пік {print_value(reading(probe.get("observed_disk_peak")))} Б, '
              f'WAL {print_value(reading(second.get("wal_written")))} Б, '
              f'резерв {print_value(reading(probe.get("reserve_above_baseline")))} Б, '
              f'відновлення {print_value(reading(probe.get("restore_seconds")))} с; '
              f'дефіцит спроб {print_value(reading(fixture.get("deficit_attempts")))}, '
              f'часу {print_value(reading(fixture.get("deficit_seconds")))} с, '
              f'диска {print_value(reading(disk.get("deficit")))} Б.')


_REMOVAL_LABELS = {
    'received': 'отримано', 'accepted': 'прийнято', 'excluded': 'виключено', 'unselected': 'поза вибором',
    'unclassified': 'некласифіковано', 'invalid': 'невалідні', 'missing': 'відсутні', 'duplicate_count': 'дублі',
}


def removal_counts(value):
    return {key: reading(value.get(key), integer=True) for key in _REMOVAL_LABELS}


def removal_text(counts):
    return ', '.join(f'{_REMOVAL_LABELS[k]} {print_value(n)}' for k, n in counts.items())


def diagnostic_report(inputs):
    online = None
    seen = False
    for data in inputs:
        replay = data.get('mode') == 'replay'
        if not replay and 'sources' in data and 'freshness' in data and 'coverage' in data:
            if online is not None:
                raise InputError
            online = data
            continue
        if not replay and 'catalog' not in data:
            raise InputError
        seen = True
        catalog = data if replay else mapping(data.get('catalog') or {})
        pauses = catalog.get('host_pauses', data.get('host_pauses'))
        print(f'  {"Replay, не живий доказ" if replay else "Знімок діагностики"}: '
              f'паузи хостів {"невідомо" if pauses is None else len(mapping(pauses))}.')
        for chain, value in mapping(catalog.get('targets', catalog.get('chains', {}))).items():
            print(f'    {_CHAINS.get(chain, "Інша мережа")}: {removal_text(removal_counts(mapping(value)))}.')
    if not seen:
        print('Діагностика збору: немає локального знімка пауз та відсіву.')
    return online


def sum_counts(values):
    total = 0
    for n in values:
        if n is None:
            return None
        total += n
    return total


def online_report(data):
    coverage_rows = rows(data.get('coverage', [])) if data is not None else ()
    freshness = rows(data.get('freshness', [])) if data is not None else ()
    revision = online_revision(data.get('proof_scope')) if data is not None else None
    if revision is not None:
        coverage_rows = [row for row in coverage_rows
                         if row.get('mode') != 'selection' or online_revision(row) == revision]
        freshness = [row for row in freshness if row.get('mode') != 'selection' or online_revision(row) == revision]
    reports = defaultdict(list)
    for row in coverage_rows:
        reports[row.get('source'), row.get('days')].append(row)
    print('Онлайн-джерела (можливість ≠ вимір):')
    for info in source_status():
        source = info['source']
        print(f'  {info["title"]}: вибірка {"підтримується" if info["supported"] else "не підтримується"}; '
              f'повний обхід {"підтримується" if info["full_supported"] else "не підтверджено"}.')
        for days in (7, 30):
            matched = [row for row in reports[source, days] if row.get('mode') == 'selection']
            if not matched:
                print(f'    {days} діб, вибірка: немає виміру.')
                continue
            values = [reading(row.get('completed_runs'), integer=True) for row in matched]
            pairs = tuple(zip(matched, values, strict=True))
            good = sum_counts(n for row, n in pairs if online_finished(row))
            denied = [sum_counts(n for row, n in pairs if isinstance(row.get('reason'), str) and row['reason'] in codes)
                      for codes in (_ATTEMPT_DENIALS, _TIME_DENIALS, _PAUSES)]
            print(f'    {days} діб, вибірка: записів {print_value(sum_counts(values))}, '
                  f'успішних {print_value(good)}; відмови через спроби {print_value(denied[0])}, '
                  f'вікно {print_value(denied[1])}, паузу {print_value(denied[2])}.')
        for row in freshness:
            if row.get('source') == source and row.get('mode') == 'selection':
                print('    вибірка: ' + ', '.join(f'{label} {print_value(reading(row.get(k), integer=True))}'
                      for k, label in _ONLINE_FRESHNESS.items()))
    return reports, freshness


def resolve_volumes(measured_targets, volumes):
    """Підставляємо докази з локальної БД; вручну можна збільшити лише запас спроб."""
    confirmed = True
    planned = []
    for raw in measured_targets:
        if not raw['supported'] or volumes is None:
            planned.append(raw)
            continue
        name = _CHAINS.get(chain_key(raw), 'Інша мережа')
        observed = volumes.get(raw['target_id'])
        if observed is None:
            print(f'  {name}: немає повного набору сторінок для чинного вибору.')
            planned.append(dict(raw, roots=None, overhead_attempts=0, retry_attempts=0))
            confirmed = False
            continue
        actual = observed['roots']
        extra = observed['extra_attempts']
        print(f"  {name}: коренів {len(actual)}, до об’єднання {sum(r['count'] for r in actual)} позицій, "
              f'службових і повторних спроб {extra}.')
        if raw.get('roots') is not None:
            def counts(roots):
                return Counter((count(r['count']), count(r['page_size'])) for r in rows(roots))
            if counts(raw['roots']) != counts(actual):
                print('    Задані вручну обсяги відрізняються від нічного обходу. Розрахунок за БД.')
                confirmed = False
        extras = count(raw.get('overhead_attempts', 0)) + count(raw.get('retry_attempts', 0))
        planned.append(dict(raw, roots=actual, overhead_attempts=max(extra, extras), retry_attempts=0))
    return planned, confirmed


def measured_capacity(data, stage, catalog, *, volumes=None):
    if data is None:
        print('Прогноз: немає фактичних обсягів до дедуплікації, затримок, бюджетів і квоти.')
        return False
    data = mapping(data)
    start, end = moment(data['window_start']), moment(data['window_end'])
    if end <= start:
        raise InputError
    hosts = {}
    for name, raw in mapping(data['hosts']).items():
        raw = mapping(raw)
        blocks = tuple((moment(a), moment(b)) for a, b in raw['scan_blocks'])
        if any(not start <= a < b <= end for a, b in blocks):
            raise InputError
        scan_seconds = reading(raw['scan_seconds'])
        if scan_seconds is None:
            raise InputError
        hosts[name] = HostLimit(positive(raw['seconds_per_attempt']),
                                moment(raw['paused_until']) if raw['paused_until'] is not None else None,
                                scan_seconds, count(raw['attempt_limit']), blocks)
    shared = {key: count(value) for key, value in mapping(data['shared_attempts']).items()}
    raw_targets = rows(data['targets'])
    measured_targets = {raw.get('target_id'): (raw.get('supported'), raw.get('target_revision')) for raw in raw_targets}
    if (len(raw_targets) != len(measured_targets) or not all(isinstance(key, str) for key in measured_targets)
            or not all(type(supported) is bool and type(revision) is int
                       for supported, revision in measured_targets.values())):
        raise InputError
    latest = catalog[max(catalog)] if catalog else []
    expected = rows(latest[0]['targets']) if len(latest) == 1 and latest[0].get('targets_known') is True else ()
    current_targets = {t.get('target_id'): (t.get('supported'), t.get('target_revision')) for t in expected}
    disk = mapping(data.get('disk', {}))
    used, quota = (reading(disk.get(k), integer=True) for k in ('database_bytes', 'quota_bytes'))
    raw_targets, complete = resolve_volumes(raw_targets, volumes)
    valid = complete and bool(raw_targets) and quota is not None and quota > 0
    if stage != '3.8' and (not expected or len(expected) != len(current_targets) or current_targets != measured_targets):
        print('  Фактичні розміри не охоплюють увесь чинний вибір у локальному звіті.')
        valid = False
    for scale, reserve_key in ((1, 'reserve_bytes'), (2, 'doubled_reserve_bytes')):
        if stage == '3.8' and scale == 2:
            continue
        targets = []
        for i, raw in enumerate(raw_targets):
            supported = raw['supported']
            if type(supported) is not bool:
                raise InputError
            if not supported:
                continue
            host, budget = raw['host'], raw['budget_key']
            opens, deadline = moment(raw['opens_at']), moment(raw['deadline'])
            if host not in hosts or budget is not None and budget not in shared or not start <= opens < deadline <= end:
                raise InputError
            roots = []
            for root in rows(raw.get('roots') or []):
                size = count(root['page_size'])
                if not size:
                    raise InputError
                observed = reading(root.get('count'), integer=True)
                roots.append(Root(scale * observed if observed is not None else None, size))
            targets.append(Target(str(i), host, opens, deadline, 0, roots or None,
                                  overhead_attempts=count(raw['overhead_attempts']),
                                  retry_attempts=count(raw['retry_attempts']), attempt_limit=count(raw['attempt_limit']),
                                  budget_key=budget))
        plan = forecast_window(ScheduleWindow(start, end, 0, targets), remaining_attempts=count(data['attempt_limit']),
                               host_limits=hosts, shared_attempts=shared)
        reserve = reading(disk.get(reserve_key), integer=True)
        if stage == '3.8':
            growth = reading(disk.get('peak_growth_bytes'), integer=True)
            backup = reading(disk.get('backup_bytes'), integer=True)
            minimum = storage_reserve(growth, backup) if growth and backup else None
            print(f'  Резерв до пілоту: пік понад старт без копії {print_value(growth)} Б, '
                  f'копія {print_value(backup)} Б, мінімум {print_value(minimum)} Б, '
                  f'налаштовано {print_value(reserve)} Б.')
            if minimum is None or reserve is None:
                reserve = None
            elif reserve < minimum:
                print(f'  Налаштований резерв замалий на {minimum - reserve} Б.')
                valid = False
                reserve = minimum
        deficit = max(0, used + reserve - quota) if None not in (used, reserve, quota) else None
        print(f'  Прогноз ×{scale}: підтримуваних цілей {len(targets)}, непокритих {len(raw_targets) - len(targets)}, '
              f'дефіцит диска {print_value(deficit)} Б.')
        valid &= bool(targets) and reserve is not None and reserve > 0 and deficit == 0
        if stage == '3.8':
            valid &= len(raw_targets) == 1 and chain_key(raw_targets[0]) == 'silpo'
        for target in targets:
            result = plan.targets[target.target_id]
            chain = chain_key(raw_targets[int(target.target_id)])
            known = result.expected_attempts is not None
            print(f'    {_CHAINS.get(chain, "Інша мережа")}: сторінок {print_value(result.expected_pages)}, '
                  f'спроб {print_value(result.expected_attempts)}, '
                  f'дефіцит спроб {print_value(result.deficit_attempts if known else None)}, '
                  f'часу {print_value(result.deficit_seconds if known else None)} с.')
            valid &= (result.expected_attempts is not None and result.deficit_attempts == result.deficit_seconds == 0
                      and result.reserved_attempts >= result.expected_attempts)
    return valid


def night_proof(windows, measurements, stage, *, online_scope=None):
    online = online_scope is not None
    measured = mapping(measurements.get('online_nights' if online else 'nights', {}))
    label = ('Онлайн-вибірка, ' if online else 'Повний обхід, ') if stage == 'O.4' else ''
    all_ok = True
    for day, w in windows.items():
        night = mapping(measured.get(str(day), {}))
        if (night.get('window_start') is None or moment(night['window_start']) != moment(w['window_start'])
                or type(night.get('scope_revision')) is not int or night['scope_revision'] != w.get('schedule_revision')
                or online and online_revision(night.get('online_scope')) != online_scope):
            print(f'  {label}{day}: немає прив’язаних вимірів цієї редакції вікна.')
            all_ok = False
            continue
        attempts, a_ok = ratio(night, 'attempts', 'attempt_limit')
        space, s_ok = ratio(night, 'disk_peak_bytes', 'disk_quota_bytes')
        delay, d_ok = ratio(night, 'scan_delay_seconds', 'host_interval_seconds')
        duration = reading(night.get('duration_seconds'))
        pauses, wal = (reading(night.get(k), integer=True) for k in ('pause_count', 'wal_bytes'))
        limit = (moment(w['window_end']) - moment(w['window_start'])).total_seconds()
        print(f'  {label}{day}: час {print_value(duration)} / {limit:g} с, спроби {attempts}, паузи {print_value(pauses)}, '
              f'WAL {print_value(wal)} Б, пік/квота {space} Б, затримка скану/інтервал {delay} с.')
        all_ok &= (a_ok and s_ok and d_ok and wal is not None and pauses is not None
                   and duration is not None and 0 < duration <= limit)
        recorded = ([w['online_attempts']] if online else
                    [reading(t.get('attempts'), integer=True) for t in rows(w['targets']) if t.get('supported') is True])
        attempts_number = reading(night.get('attempts'), integer=True)
        if online:
            budget = reading(night.get('attempt_limit'), integer=True)
            deficit = max(0, attempts_number - budget) if None not in (budget, attempts_number) else None
            print(f'    Онлайн-вибірка: у звіті спроб {w["online_attempts"]}, дефіцит спроб {print_value(deficit)}.')
            all_ok &= budget is not None
        all_ok &= (None not in recorded and bool(recorded) and attempts_number is not None
                   and attempts_number >= sum(recorded))
        if stage == '3.9':
            rss, p95 = (reading(night.get(k)) for k in ('extra_rss_bytes', 'warm_search_p95_ms'))
            settings = night.get('settings_applied')
            removals = removal_counts(mapping(night.get('removals', {})))
            print(f'    додатковий RSS {print_value(rss)} Б, p95 {print_value(p95)} мс, '
                  f'застосування налаштувань {confirmation(settings)}; {removal_text(removals)}.')
            all_ok &= (rss is not None and rss <= 64 * 1024**2 and p95 is not None and 0 < p95 <= 300
                       and None not in removals.values() and settings is True)
    return all_ok


def confirmation(value):
    return 'підтверджено' if value is True else 'не пройдено' if value is False else 'немає виміру'


def online_revision(row):
    if not isinstance(row, dict):
        return None
    values = tuple(reading(row.get(key), integer=True) for key in _ONLINE_REVISIONS)
    return values if None not in values else None


def online_finished(run):
    status, reason = run.get('status'), run.get('reason')
    return (isinstance(status, str) and (reason is None or isinstance(reason, str))
            and reason in _ONLINE_FINISHED.get(status, ()))


def active_online_targets(online):
    if online.get('enabled') is not True:
        return {}
    active = online.get('active_targets')
    if not isinstance(active, list) or not all(isinstance(key, str) for key in active):
        return {}
    targets = rows(online.get('targets', []))
    fields = ('source', 'zone', 'kind', 'key', 'category')
    selected = parse_targets([{key: target[key] for key in fields if key in target} for target in targets])
    result = {}
    for target, raw in zip(selected, targets, strict=True):
        if 'scope_reason' not in raw:
            return {}
        if raw['scope_reason'] is None:
            result[target.id] = target
        elif raw['scope_reason'] not in ('empty_scope', 'outside_scope', 'missing_category'):
            return {}
    return result if len(active) == len(result) and set(active) == result.keys() else {}


def online_runs(online, active, revision, now):
    today = now.astimezone(KYIV).date()
    by_day = defaultdict(dict)
    for run in rows(online.get('windows', [])):
        target_id = run.get('target_id')
        if target_id not in active:
            continue
        run_scope, mode = online_revision(run), run.get('mode')
        if mode == 'full' or run_scope is not None and run_scope != revision:
            continue
        day = run.get('window_day')
        day = date.fromisoformat(day) if isinstance(day, str) else day
        if (mode != 'selection' or run_scope is None or run.get('source') != active[target_id].source
                or type(day) is not date or not today - 29 * _DAY <= day <= today
                or run.get('finished_at') is None or moment(run['finished_at']) > now
                or not isinstance(run.get('status'), str) or 'reason' not in run
                or run['reason'] is not None and not isinstance(run['reason'], str)
                or any(reading(run.get(key), integer=True) is None for key in _ONLINE_COUNTS)
                or target_id in by_day[day]):
            return None
        by_day[day][target_id] = run
    return by_day


def online_summaries(runs, coverage, freshness, sources, today):
    fresh_sources = set()
    for row in freshness:
        source = row.get('source')
        if row.get('mode') != 'selection' or source not in sources:
            continue
        if source in fresh_sources or any(reading(row.get(key), integer=True) is None for key in _ONLINE_FRESHNESS):
            return False
        fresh_sources.add(source)
    if fresh_sources != sources:
        return False
    for days in (7, 30):
        expected = defaultdict(Counter)
        for day, window in runs.items():
            if day >= today - (days - 1) * _DAY:
                for run in window.values():
                    total = expected[run['source'], run['status'], run['reason']]
                    total['completed_runs'] += 1
                    for key in _ONLINE_COUNTS:
                        total[key] += run[key]
        for source in sources:
            for row in coverage[source, days]:
                if row.get('mode') != 'selection':
                    continue
                key = (source, row.get('status'), row.get('reason'))
                amounts = expected.pop(key, None)
                if amounts is None or any(reading(row.get(k), integer=True) != n for k, n in amounts.items()):
                    return False
        if expected:
            return False
    return True


def online_window_attempts(actual, active, start, end):
    # Спільна сторінка нараховує запит одній цілі; супутні записи мають той самий час завершення.
    paid, shared = set(), set()
    total = 0
    for target_id, run in actual.items():
        finished = moment(run['finished_at'])
        if (not start <= finished <= end or not online_finished(run)
                or any(run[key] for key in ('excluded', 'unselected', 'unclassified', 'unresolved'))):
            return None
        requests = run['requests']
        group = (active[target_id].page_key, finished)
        (paid if requests else shared).add(group)
        total += requests
    return total if shared <= paid else None


def online_windows(runs, active, catalog, now):
    day = last_due_day(catalog, now)
    streak = {}
    revision = None
    while len(entries := catalog.get(day, ())) == 1 and (actual := runs.get(day)) and actual.keys() == active.keys():
        w, = entries
        start, end = moment(w['window_start']), moment(w['window_end'])
        current = reading(w.get('schedule_revision'), integer=True)
        if (end > now or w.get('scheduler_missed') is not False or current is None
                or revision is not None and current != revision):
            break
        if (attempts := online_window_attempts(actual, active, start, end)) is None:
            break
        streak[day] = dict(w, online_attempts=attempts)
        revision = current
        day -= _DAY
    return dict(sorted(streak.items()))


def online_evidence(online, coverage, freshness, catalog, now):
    if online is None or (revision := online_revision(online.get('proof_scope'))) is None:
        return {}, None, False
    if reading(online.get('revision'), integer=True) != revision[0] or not (active := active_online_targets(online)):
        return {}, None, False
    if (runs := online_runs(online, active, revision, now)) is None:
        return {}, None, False
    today = now.astimezone(KYIV).date()
    sources = {target.source for target in active.values()}
    return (online_windows(runs, active, catalog, now), revision,
            online_summaries(runs, coverage, freshness, sources, today))


def main(argv=None):
    parser = Parser(description=__doc__, epilog=_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--stage', required=True, choices=_STAGES, help='контрольний етап')
    parser.add_argument('--expansion', choices=('varus', 'zakaz'), help='обов’язково для 4.5')
    parser.add_argument('--at', help='момент звіту ISO 8601 із часовою зоною; типово поточний час')
    for key in ('coverage', 'diagnostics', 'storage-peak'):
        parser.add_argument('--' + key, action='append', default=[], metavar='ФАЙЛ')
    parser.add_argument('--measurements', metavar='ФАЙЛ')
    parser.add_argument('--database', action='store_true')
    parser.add_argument('--schema', default='public')
    args = parser.parse_args(argv)
    if (args.stage == '4.5') != (args.expansion is not None) or args.database and (args.coverage or args.at):
        parser.error('несумісні аргументи')
    try:
        return run(args)
    except (InputError, TypeError, KeyError, ValueError, OSError, ArithmeticError, asyncpg.PostgresError,
            asyncpg.InterfaceError):
        print('Неможливо прочитати локальні докази: перевірте формат, схему, дозволи й параметри БД. '
              'Результат не зараховано.')
        return 2


def run(args):
    now = moment(args.at) if args.at else datetime.now(UTC)
    stage = args.stage
    measurements = {}
    if args.measurements:
        measurements, = objects(args.measurements)
        if type(measurements.get('version')) is not int or measurements['version'] != 1:
            raise InputError
    print(f'Офлайн-звіт етапу {stage}, станом на {now.astimezone(KYIV).isoformat(timespec="seconds")} (Київ).')
    online = diagnostic_report(data for path in args.diagnostics for data in objects(path))
    if args.database:
        inputs, online, pauses, volumes = asyncio.run(read_database(
            os.environ.get('PRICE_RADAR_PILOT_DSN', ''), args.schema, now,
            include_volumes=stage in ('4.5', '5.2', '5.4'),
        ))
        print(f'Поточні паузи за локальною БД: {pauses}.')
    else:
        volumes = None
        inputs = (data for path in args.coverage for data in objects(path))
    reports, catalog = coverage_report(inputs, now)
    storage_report((data for path in args.storage_peak for data in objects(path)), reports)
    online_coverage, freshness = online_report(online)
    failures = []
    if stage in ('3.8', '4.5', '5.2', '5.4') and not measured_capacity(
            measurements.get('capacity'), stage, catalog, volumes=volumes):
        failures.append('немає підтвердженого запасу часу, спроб і диска для цільового обсягу')
    checks = mapping(measurements.get('checks', {}))
    needed_checks = _CHECKS_BY_STAGE[stage] + (('varus_accepted',) if args.expansion == 'zakaz' else ())
    for key in needed_checks:
        if checks.get(key) is not True:
            failures.append(f'{_CHECKS[key]}: {confirmation(checks.get(key))}')
    if stage == '3.8':
        bench = mapping(measurements.get('benchmark', {}))
        rss, p95 = (reading(bench.get(k)) for k in ('extra_rss_bytes', 'warm_search_p95_ms'))
        print(f'  Навантаження: пар {print_value(reading(bench.get("pairs")))}, '
              f'додатковий RSS {print_value(rss)} Б, p95 {print_value(p95)} мс.')
        if (measurements.get('arch') != 'amd64' or bench.get('pairs') != 60_000 or rss is None or rss > 64 * 1024**2
                or p95 is None or not 0 < p95 <= 300):
            failures.append('немає заміру amd64 при 60 000 парах у межах RSS ≤64 МіБ і p95 ≤300 мс')
    elif stage in ('3.9', '4.5', '5.4', 'O.4'):
        required = 3 if stage == '3.9' else 7
        catalog_run, size = catalog_streak(catalog, stage, args.expansion, now)
        if stage == 'O.4':
            streak, online_scope, summaries_ok = online_evidence(online, online_coverage, freshness, catalog, now)
            size = len(streak)
            print(f'Повні вікна магазинів окремо від онлайн-вибірки: {len(catalog_run)}.')
            if len(catalog_run) < required or not night_proof(dict(list(catalog_run.items())[-required:]),
                                                               measurements, stage):
                failures.append('немає окремого підтвердження повних обходів каталогів і їхніх нічних вимірів')
            if not summaries_ok:
                failures.append('звіти 7/30 діб або свіжість онлайн-вибірки не підтверджені для чинних джерел')
        else:
            streak, online_scope = catalog_run, None
        if stage == '5.4' and catalog:
            latest = catalog[max(catalog)]
            unsupported = Counter(_CHAINS.get(chain_key(t), 'Інша мережа') for w in latest for t in rows(w['targets'])
                                  if t.get('supported') is False)
            if unsupported:
                print('Непокриті магазини останнього відомого вікна (знеособлено):')
                for name, total in sorted(unsupported.items()):
                    print(f'  {name}: {total}.')
        print(f'Послідовні підтверджені вікна: {size} з потрібних {required}.')
        if size < required:
            kind = 'вікон онлайн-вибірки' if stage == 'O.4' else 'повних вікон'
            failures.append(f'недостатньо послідовних {kind} ({size}/{required})')
        if not streak or not night_proof(dict(list(streak.items())[-required:]), measurements, stage,
                                         online_scope=online_scope):
            failures.append('нічні виміри відсутні, не відповідають вікнам або перевищують ліміти')
    if failures:
        print('Технічні умови не підтверджено:')
        for message in failures:
            print(f'  • {message}.')
    else:
        print('Автоматизовані технічні умови підтверджено за наданими доказами.')
    print('Звіт не є дозволом на запуск або розширення. Рішення й приймання — лише вручну.')
    return int(bool(failures))


if __name__ == '__main__':
    raise SystemExit(main())
