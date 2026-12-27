"""Датований розклад: відсутність запуску не має знищувати знаменник охоплення."""

from datetime import datetime, time, timedelta
from hashlib import sha256
from itertools import groupby

from ..clock import KYIV
from ..providers.zakaz import ZAKAZ_CHAINS
from .capacity import PAGE_ROUTES, ScheduleWindow, Target, record_schedule, report
from .runs import FORMAT_VERSION
from .windows import window_bounds

_DAY = timedelta(days=1)


def target_revision(scope_hash: str, selection_revision: int) -> int:
    return int(sha256(f'{scope_hash}:{selection_revision}'.encode()).hexdigest()[:15], 16)


def _window(day, revision, schedule, booked=()):
    hours = schedule['hours']
    night = window_bounds(day, hours)
    # Зміна годин посеред ночі не відкриває другого ліміту й не створює другу публікацію.
    frozen = next((r for r in booked if r['window_day'] == day or (
        r['starts_at'] < night.ends_at and night.starts_at < r['ends_at']
    )), None)
    targets = []
    for row in schedule['targets'] or ():
        slot = window_bounds(day, hours, row['hours'])
        opens, deadline = slot.starts_at, slot.ends_at
        if frozen:
            opens = max(opens, frozen['allowed_from'])
            deadline = min(deadline, frozen['allowed_until'])
        targets.append(Target(row['id'], row['host'], opens, deadline, row['revision'], None,
                              mode=row['mode'], supported=row['supported']))
    return ScheduleWindow(frozen['starts_at'] if frozen else night.starts_at,
                          frozen['ends_at'] if frozen else night.ends_at, revision,
                          targets if schedule['targets'] is not None else None)


class Calendar:
    """У пам'яті лише активна версія. Після рестарту тотожна версія не перекриває вчорашню."""

    def __init__(self):
        self.revision = None
        self._schedule = None
        self._active = None
        self._versions = {}

    def invalidate(self):
        self._schedule = None

    def version(self, key):
        return self._versions[key]

    async def observe(self, conn, now, selection, stores, routes):
        if self._schedule is None:
            schedule = {}
            if selection and not selection.scope.empty:
                selected = {f"{r['chain']}:{r['store_id']}": r['catalog_revision'] for r in await conn.fetch(
                    'SELECT chain, store_id, catalog_revision FROM store_selection'
                )}
                items = []
                for store in stores:
                    chain = store.chain
                    if not selection.value('catalog_enabled', chain):
                        continue
                    key = f'{chain}:{store.store_id}'
                    if key not in selected:
                        # Вибір змінився між читанням магазину та початком транзакції.
                        return False
                    host = routes.get(chain)
                    items.append({'id': key, 'hours': list(selection.value('catalog_window', chain)),
                                  'host': host or '', 'supported': host is not None,
                                  'mode': 'sample' if selection.scope.restricted else 'full',
                                  'revision': target_revision(selection.scope_hash, selected[key])})
                if items or not stores:
                    schedule = {'policy': selection.policy['revision'], 'hours': list(selection.value('catalog_window')),
                                'targets': sorted(items, key=lambda t: t['id']) if items else None}
            async with conn.transaction():
                await conn.execute('LOCK TABLE catalog_schedule_history IN SHARE ROW EXCLUSIVE MODE')
                last = await conn.fetchrow('SELECT * FROM catalog_schedule_history ORDER BY revision DESC LIMIT 1')
                if last is not None and last['schedule'] == schedule:
                    version = last['revision']
                elif schedule or last is not None:
                    version = await conn.fetchval('''
                        INSERT INTO catalog_schedule_history (valid_from, schedule) VALUES ($1, $2) RETURNING revision
                    ''', now, schedule)
                else:
                    version = None
            self._schedule = schedule
            self.revision = version
            self._versions = {t['id']: t['revision'] for t in schedule.get('targets') or ()}
            self._active = None
        if not self._schedule:
            return True
        if self._active and self._active.window_start <= now < self._active.window_end:
            return True
        today = now.astimezone(KYIV).date()
        for day in (today, today - _DAY):
            window = _window(day, self.revision, self._schedule)
            if not window.window_start <= now < window.window_end:
                continue
            booked = await conn.fetch('''
                SELECT window_day, starts_at, ends_at, allowed_from, allowed_until FROM catalog_windows
                WHERE starts_at <= $1 AND ends_at > $1
            ''', now)
            if booked:
                window = _window(day, self.revision, self._schedule, booked)
            async with conn.transaction():
                await record_schedule(conn, window_start=window.window_start, window_end=window.window_end,
                                      schedule_revision=self.revision, targets=window.targets)
                await conn.execute('''
                    UPDATE catalog_capacity_windows SET planned_at = $3
                    WHERE window_start = $1 AND schedule_revision = $2 AND planned_at IS NULL
                ''', window.window_start, self.revision, now)
            self._active = window
            break
        return True

    async def blocked(self, conn, reason):
        if self._active:
            await conn.execute('''
                UPDATE catalog_capacity_targets SET status = 'paused', reason = $3
                WHERE window_start = $1 AND schedule_revision = $2 AND supported
                  AND status NOT IN ('complete', 'missed') AND reason IS DISTINCT FROM $3
            ''', self._active.window_start, self.revision, reason)


async def measured_volumes(conn, window, now):
    """Лише завершені обходи поточного вибору. Рахуємо сторінки до відсіву та дедуплікації."""
    targets = {t['target_id']: t for t in window['targets'] if t['supported'] and t['status'] == 'complete'}
    if not targets:
        return {}
    receipts = await conn.fetch('''
        SELECT r.id, r.chain, r.store_id, r.scope_hash, r.selection_revision, r.restricted,
               r.pages, r.received, p.root, count(*) AS root_pages, sum(p.received) AS root_items,
               max(p.received) AS largest_page, CASE WHEN p.root='' THEN r.total
                   WHEN bool_or(p.root_done) THEN min(p.root_total) END AS expected
        FROM catalog_windows w JOIN catalog_runs r USING (window_day)
        JOIN catalog_pages p ON p.run_id=r.id
        WHERE w.starts_at=$1 AND r.state='complete' AND r.finished_at <= $2 AND r.format_version=$3
        GROUP BY r.id, p.root ORDER BY r.id, min(p.page)
    ''', window['window_start'], now, FORMAT_VERSION)
    result = {}
    for _, group in groupby(receipts, key=lambda r: r['id']):
        roots = list(group)
        run = roots[0]
        chain = run['chain']
        key = f"{chain}:{run['store_id']}"
        target = targets.get(key)
        route = PAGE_ROUTES.get('zakaz' if chain in ZAKAZ_CHAINS else chain)
        if (not target or not route or target['mode'] != ('sample' if run['restricted'] else 'full')
                or target_revision(run['scope_hash'], run['selection_revision']) != target['target_revision']
                or target['pages'] != run['pages'] or target['attempts'] < run['pages']):
            continue
        width = route[1]
        if (sum(r['root_pages'] for r in roots) != run['pages'] or sum(r['root_items'] for r in roots) != run['received']
                or any(r['expected'] != r['root_items'] or r['largest_page'] > width
                       or r['root_pages'] != max(1, (r['root_items'] + width - 1) // width) for r in roots)):
            continue
        result[key] = {'roots': [{'count': r['root_items'], 'page_size': width} for r in roots],
                       'extra_attempts': target['attempts'] - run['pages']}
    return result


async def coverage(database, now, days):
    """Відтворюємо не більше 30 діб і ніколи не поширюємо першу відому редакцію в минуле."""
    first = now.astimezone(KYIV).date() - (days - 1) * _DAY
    async with database.acquire() as conn, conn.transaction(isolation='repeatable_read', readonly=True):
        changes = await conn.fetch('''
            WITH prior AS (
                SELECT * FROM catalog_schedule_history WHERE valid_from < $1 ORDER BY valid_from DESC, revision DESC LIMIT 1
            )
            SELECT * FROM prior UNION ALL
            SELECT * FROM catalog_schedule_history WHERE valid_from >= $1 AND valid_from <= $2
            ORDER BY valid_from, revision
        ''', datetime.combine(first, time.min, tzinfo=KYIV), now)
        booked = await conn.fetch('''
            SELECT window_day, starts_at, ends_at, allowed_from, allowed_until FROM catalog_windows
            WHERE window_day >= $1 AND starts_at <= $2 ORDER BY window_day DESC
        ''', first - _DAY, now)
        windows = {}
        known_days = set()
        for index, change in enumerate(changes):
            current = change['schedule']
            start = change['valid_from']
            end = changes[index + 1]['valid_from'] if index + 1 < len(changes) else now + timedelta(microseconds=1)
            if end <= start:
                continue
            day = max(first, start.astimezone(KYIV).date() - _DAY)
            while day <= end.astimezone(KYIV).date():
                if current:
                    window = _window(day, change['revision'], current)
                    if window.window_start < end and window.window_end > start:
                        canonical = _window(day, change['revision'], current, booked) if booked else window
                        windows[canonical.window_start] = canonical
                elif start <= datetime.combine(day, time.min, tzinfo=KYIV) < end:
                    known_days.add(day)
                day += _DAY
        result = await report(conn, now=now, days=days, schedule=tuple(windows.values()))
    result['unknown_schedule_days'] = [d for d in result['unknown_schedule_days'] if d not in known_days]
    return result
