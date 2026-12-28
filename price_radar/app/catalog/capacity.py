"""Прогноз місткості каталогу, журнал нічних цілей і квота PostgreSQL."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from itertools import groupby
from json import dumps

import asyncpg

from ..clock import KYIV

# Суцільні обходи та окрема вибіркова вітрина АТБ. Пошук працює незалежно.
PAGE_ROUTES = {'silpo': ('sf-ecom-api.silpo.ua', 100), 'varus': ('varus.ua', 500),
               'zakaz': ('stores-api.zakaz.ua', 100), 'atb': ('www.atbmarket.com', 36)}

_DAY = timedelta(days=1)
_ZERO = timedelta()
_OLDEST = datetime.min.replace(tzinfo=UTC)
_DATABASE_SIZE = """CASE WHEN has_database_privilege(current_database(), 'CONNECT')
    OR pg_has_role('pg_read_all_stats', 'USAGE') THEN pg_database_size(current_database()) END"""


def storage_reserve(peak_growth_bytes: int, backup_bytes: int) -> int:
    """Подвійний пік приросту без копії та місце для самої копії."""
    return 2 * peak_growth_bytes + backup_bytes


async def configure_storage(conn: asyncpg.Connection, *, quota_bytes: int | None, reserve_bytes: int | None) -> None:
    """Запас адміністратора включає пік наступного запису, WAL та резервну копію."""
    if quota_bytes is None or reserve_bytes is None:
        await conn.execute("DELETE FROM catalog_storage_policy")
    else:
        await conn.execute("""
            INSERT INTO catalog_storage_policy (quota_bytes, reserve_bytes) VALUES ($1, $2)
            ON CONFLICT (singleton) DO UPDATE SET quota_bytes = $1, reserve_bytes = $2
        """, quota_bytes, reserve_bytes)


async def storage_gate(conn: asyncpg.Connection) -> str | None:
    row = await conn.fetchrow(f"""
        SELECT quota_bytes, reserve_bytes, {_DATABASE_SIZE} AS used FROM catalog_storage_policy
    """)
    if row is None or row['used'] is None:
        return 'storage_unknown'
    if row['used'] + row['reserve_bytes'] > row['quota_bytes']:
        return 'storage_insufficient'
    return None


async def measure_storage(conn: asyncpg.Connection, *, now: datetime) -> int | None:
    """Один останній вимір розміру саме БД на місцеву дату, без оцінки диска HA."""
    return await conn.fetchval(f"""
        INSERT INTO catalog_storage_samples (sample_day, sampled_at, database_bytes)
        SELECT $1, $2, used FROM (SELECT {_DATABASE_SIZE} AS used) AS size WHERE used IS NOT NULL
        ON CONFLICT (sample_day) DO UPDATE SET sampled_at = $2, database_bytes = excluded.database_bytes
        WHERE catalog_storage_samples.sampled_at <= $2
        RETURNING database_bytes
    """, now.astimezone(KYIV).date(), now)


@dataclass(frozen=True, slots=True)
class Root:
    count: int | None
    page_size: int
    pages_done: int = 0
    done: bool = False
    estimated_count: int | None = None


@dataclass(frozen=True, slots=True)
class Target:
    target_id: str
    host: str
    opens_at: datetime
    deadline: datetime
    revision: int
    roots: Sequence[Root] | None
    last_complete: datetime | None = None
    mode: str = 'full'
    supported: bool = True
    overhead_attempts: int = 0
    retry_attempts: int = 0
    attempt_limit: int | None = None
    budget_key: str | None = None
    seconds_per_attempt: float | None = None
    roots_complete: bool = True


@dataclass(frozen=True, slots=True)
class HostLimit:
    seconds_per_attempt: float
    paused_until: datetime | None = None
    scan_seconds: float = 0
    remaining_attempts: int | None = None
    scan_blocks: Sequence[tuple[datetime, datetime]] = ()


@dataclass(frozen=True, slots=True)
class ScheduleWindow:
    window_start: datetime
    window_end: datetime
    schedule_revision: int
    targets: Sequence[Target] | None


@dataclass(frozen=True, slots=True)
class TargetForecast:
    expected_pages: int | None
    expected_attempts: int | None
    reserved_attempts: int = 0
    deficit_attempts: int = 0
    deficit_seconds: float = 0
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class CapacityPlan:
    queue: tuple[str, ...]
    targets: dict[str, TargetForecast]
    targets_known: bool
    next_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Job:
    target: Target
    opens: datetime
    deadline: datetime
    slot: timedelta
    attempts: int

    @property
    def priority(self) -> tuple[datetime, datetime, str]:
        return self.target.deadline, self.target.last_complete or _OLDEST, self.target.target_id


def _estimate(target: Target, *, known_subset: bool = False) -> TargetForecast:
    if not target.supported:
        return TargetForecast(None, None, reason='unsupported')
    if target.roots is None or (not target.roots_complete and not known_subset):
        return TargetForecast(None, None, reason='count_unknown')
    pages = 0
    estimated = False
    for root in target.roots:
        if root.done:
            continue
        count = root.count
        if count is None:
            count = root.estimated_count
            if count is None:
                return TargetForecast(None, None, reason='count_unknown')
            estimated = True
        # Відкрита гілка не завершена навіть після вичерпання базової оцінки.
        pages += max(1, (count + root.page_size - 1) // root.page_size - root.pages_done)
    return TargetForecast(pages, pages + target.overhead_attempts + target.retry_attempts,
                          reason='estimated_count' if estimated else None)


def _blocks(start: datetime, end: datetime, limits: Mapping[str, HostLimit]):
    # Інтервали скану глобальні: навіть робота іншого хоста має поступитися.
    reserve_scan = max((limit.scan_seconds for limit in limits.values()), default=0)
    spans = [(max(start, a), min(end, b)) for limit in limits.values() for a, b in limit.scan_blocks]
    if reserve_scan:
        spans.append((max(start, end - timedelta(seconds=reserve_scan)), end))
    merged: list[tuple[datetime, datetime]] = []
    for opens, closes in sorted(spans):
        if opens >= closes:
            continue
        if merged and opens <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], closes))
        else:
            merged.append((opens, closes))
    # Забираємо останні 20% саме вільного часу, без повторного нарахування після кожної сторінки.
    available = end - start - sum((b - a for a, b in merged), _ZERO)
    reserve = available / 5
    cutoff = end
    for a, b in reversed(merged):
        if cutoff - b >= reserve:
            break
        reserve -= cutoff - b
        cutoff = a
    return tuple(merged), cutoff - reserve


def _simulate(jobs: Sequence[_Job], now: datetime, blocks: Sequence[tuple[datetime, datetime]],
              *, first: _Job | None = None) -> tuple[float, datetime | None]:
    """Ділимо один виконавець на фізичні спроби; між ними можна змінювати магазин."""
    pending = [(job, job.attempts) for job in jobs]
    timestamp = now
    late = _ZERO
    starts = None
    blocked = iter(blocks)
    span = next(blocked, None)
    while pending:
        while span and timestamp >= span[1]:
            span = next(blocked, None)
        ready = [(i, job) for i, (job, _) in enumerate(pending) if job.opens <= timestamp]
        if not ready:
            timestamp = min(job.opens for job, _ in pending)
            continue
        first_slot = first is not None and starts is None
        if first_slot and not any(job is first for _, job in ready):
            return float('inf'), None
        if span:
            fits = [(i, job) for i, job in ready if timestamp + job.slot <= span[0]]
            if not fits:
                earlier = min((job.opens for job, _ in pending
                               if timestamp < job.opens and job.opens + job.slot <= span[0]), default=span[1])
                timestamp = earlier
                continue
            ready = fits
        if first_slot:
            chosen = next((item for item in ready if item[1] is first), None)
            if chosen is None:
                return float('inf'), None
            i, job = chosen
        else:
            next_job = min((job for job, _ in pending if job.opens > timestamp),
                           key=lambda job: (job.opens, job.priority), default=None)
            if next_job is not None:
                # Не починаємо довгу спробу, коли вона перекриє відкриття ближчого підвікна.
                spanning = [(i, job) for i, job in ready
                            if job.priority <= next_job.priority or timestamp + job.slot <= next_job.opens]
                if not spanning:
                    timestamp = next_job.opens
                    continue
                ready = spanning
            i, job = min(ready, key=lambda item: item[1].priority)
        if starts is None:
            starts = timestamp
        remaining = pending[i][1]
        # Пакет незмінних слотів до першої події (нове підвікно або скан).
        event = min((other.opens for other, _ in pending if other.opens > timestamp), default=None)
        if span and (event is None or span[0] < event):
            event = span[0]
        count = remaining if event is None else min(remaining, max(1, (event - timestamp) // job.slot))
        if first is not None:
            count = 1
            first = None
        timestamp += job.slot * count
        late = max(late, timestamp - job.deadline)
        if count == remaining:
            del pending[i]
        else:
            pending[i] = job, remaining - count
    return late.total_seconds(), starts


def _forecast(window: ScheduleWindow, now: datetime, targets: Sequence[Target], remaining_attempts: int,
              host_limits: Mapping[str, HostLimit], shared_attempts: Mapping[str, int],
              previous: Sequence[str]) -> CapacityPlan:
    now = max(now, window.window_start).astimezone(UTC)
    blocks, cutoff = _blocks(window.window_start.astimezone(UTC), window.window_end.astimezone(UTC), host_limits)
    estimates = {target.target_id: _estimate(target) for target in targets}
    host_left = {host: limit.remaining_attempts for host, limit in host_limits.items()}
    shared_left = dict(shared_attempts)
    jobs: list[_Job] = []
    probes: list[_Job] = []
    for target in targets:
        estimate = estimates[target.target_id]
        if not target.supported or estimate.expected_attempts == 0:
            continue
        limit = host_limits.get(target.host)
        if limit is None:
            estimates[target.target_id] = replace(estimate, reason=estimate.reason or 'host_unknown')
            continue
        opens = max(now, target.opens_at.astimezone(UTC), limit.paused_until or now)
        deadline = min(target.deadline.astimezone(UTC), cutoff)
        slot = timedelta(seconds=max(limit.seconds_per_attempt, target.seconds_per_attempt or 0))
        if slot <= _ZERO:
            raise ValueError('seconds_per_attempt має бути додатним')
        if estimate.expected_attempts is not None:
            jobs.append(_Job(target, opens, deadline, slot, estimate.expected_attempts))
        elif target.roots:
            if not target.roots_complete and (subset := _estimate(target, known_subset=True)).expected_attempts:
                # Резерв на відомий поточний корінь не є прогнозом завершення всієї цілі.
                probes.append(_Job(target, opens, deadline, slot, subset.expected_attempts))
            elif any(root.count is None and root.estimated_count is None and not root.done
                     and not root.pages_done for root in target.roots):
                probes.append(_Job(target, opens, deadline, slot, 1 + target.overhead_attempts + target.retry_attempts))

    reserved: list[_Job] = []
    probes_reserved: list[_Job] = []
    for job in (*sorted(jobs, key=lambda j: j.priority), *sorted(probes, key=lambda j: j.priority)):
        target = job.target
        key = target.target_id
        estimate = estimates[key]
        host_budget = host_left[target.host]
        shared_budget = shared_left.get(target.budget_key)
        available = min(budget for budget in (remaining_attempts, host_budget, shared_budget, target.attempt_limit)
                        if budget is not None)
        attempt_gap = max(0, job.attempts - available)
        # Окремо недосяжній цілі показуємо її власний дефіцит, а не тривалість чужої роботи.
        late, _ = _simulate((job,), now, blocks)
        if not late and (reserved or probes_reserved):
            late, _ = _simulate([*reserved, *probes_reserved, job], now, blocks)
        if attempt_gap or late:
            estimates[key] = replace(estimate, deficit_attempts=attempt_gap, deficit_seconds=late,
                                     reason=('count_unknown' if estimate.expected_attempts is None else
                                             'attempt_budget' if attempt_gap else 'time_budget'))
            continue
        estimates[key] = replace(estimate, reserved_attempts=job.attempts)
        remaining_attempts -= job.attempts
        if host_budget is not None:
            host_left[target.host] = host_budget - job.attempts
        if shared_budget is not None:
            shared_left[target.budget_key] = shared_budget - job.attempts
        (probes_reserved if estimate.expected_attempts is None else reserved).append(job)

    all_reserved = reserved + probes_reserved
    _, next_at = _simulate(all_reserved, now, blocks)
    # Після кожної сторінки обертаємо чергу, але лише якщо такий перший слот не руйнує резервів.
    # Попередній голова вважається обробленим лише якщо від нього дійсно є прогрес:
    # повтор того самого розрахунку до відправки не має міняти решту рішень.
    rotation = {key: index for index, key in enumerate(previous)}
    queue = []
    for candidates in (reserved, probes_reserved):
        for job in sorted(candidates, key=lambda j: (rotation.get(j.target.target_id, len(rotation)), j.priority)):
            if job.opens > now:
                continue
            late, starts = _simulate(all_reserved, now, blocks, first=job)
            if not late and starts == now:
                queue.append(job.target.target_id)
    return CapacityPlan(tuple(queue), estimates, window.targets is not None, next_at)


def forecast_window(window: ScheduleWindow, *, remaining_attempts: int, host_limits: Mapping[str, HostLimit],
                    shared_attempts: Mapping[str, int]) -> CapacityPlan:
    """Прогноз повного вікна без журналювання, оренди чи витрати спроб."""
    return _forecast(window, window.window_start, window.targets or (), remaining_attempts,
                     host_limits, shared_attempts, ())


async def _record_schedule(conn: asyncpg.Connection, window: ScheduleWindow) -> None:
    revision = window.schedule_revision
    start = window.window_start
    await conn.execute("""
        INSERT INTO catalog_capacity_windows (window_start, schedule_revision, window_end, targets_known)
        VALUES ($1, $2, $3, $4) ON CONFLICT (window_start, schedule_revision) DO UPDATE
        SET targets_known = catalog_capacity_windows.targets_known OR excluded.targets_known,
            window_end = least(catalog_capacity_windows.window_end, excluded.window_end)
        WHERE (excluded.targets_known AND NOT catalog_capacity_windows.targets_known)
           OR excluded.window_end < catalog_capacity_windows.window_end
    """, start, revision, window.window_end, window.targets is not None)
    rows = []
    for target in window.targets or ():
        estimate = _estimate(target)
        rows.append((start, revision, target.target_id, target.revision, target.host, target.mode, target.supported,
                     target.opens_at, target.deadline, target.last_complete, estimate.expected_pages,
                     estimate.expected_attempts, estimate.reason))
    if rows:
        await conn.executemany("""
            INSERT INTO catalog_capacity_targets
                (window_start, schedule_revision, target_id, target_revision, host, mode, supported, opens_at,
                 deadline, last_complete, initial_pages, initial_attempts, forecast_reason)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
            ON CONFLICT DO NOTHING
        """, rows)


async def record_schedule(conn: asyncpg.Connection, *, window_start: datetime, window_end: datetime,
                          schedule_revision: int, targets: Sequence[Target] | None) -> None:
    async with conn.transaction():
        await _record_schedule(conn, ScheduleWindow(window_start, window_end, schedule_revision, targets))


async def plan_window(conn: asyncpg.Connection, *, window_start: datetime, window_end: datetime, now: datetime,
                      schedule_revision: int, targets: Sequence[Target] | None, remaining_attempts: int,
                      host_limits: Mapping[str, HostLimit], shared_attempts: Mapping[str, int] | None = None) -> CapacityPlan:
    """Повертає придатні до негайного виконання сторінки після резервування повних цілей.

    schedule_revision ідентифікує знімок налаштувань, вибору та обсягу цілей.
    Перебіг сторінок/спроб не змінює ревізію; зміна складу цілей створює нову.
    """
    window = ScheduleWindow(window_start, window_end, schedule_revision, targets)
    async with conn.transaction():
        await _record_schedule(conn, window)
        saved = await conn.fetchrow("""
            SELECT w.window_end, w.queue, (t.attempts > w.queue_head_attempts) AS head_advanced
            FROM catalog_capacity_windows w LEFT JOIN catalog_capacity_targets t
                ON t.window_start = w.window_start AND t.schedule_revision = w.schedule_revision
                   AND t.target_id = w.queue[1]
            WHERE w.window_start = $1 AND w.schedule_revision = $2
        """, window_start, schedule_revision)
        terminal = await conn.fetch("""
            SELECT target_id, target_revision FROM catalog_capacity_targets
            WHERE window_start = $1 AND schedule_revision <= $2 AND status IN ('complete', 'missed')
        """, window_start, schedule_revision)
        finished = {(row['target_id'], row['target_revision']) for row in terminal}
        active = [target for target in targets or () if (target.target_id, target.revision) not in finished]
        previous = saved['queue']
        if saved['head_advanced']:
            previous = (*previous[1:], previous[0])
        plan = _forecast(replace(window, window_end=saved['window_end']), now, active, remaining_attempts,
                         host_limits, shared_attempts or {}, previous)
        if plan.targets:
            await conn.executemany("""
                UPDATE catalog_capacity_targets SET expected_pages = $4, expected_attempts = $5,
                    reserved_attempts = $6, deficit_attempts = $7, deficit_seconds = $8, forecast_reason = $9
                WHERE window_start = $1 AND schedule_revision = $2 AND target_id = $3
            """, [(window_start, schedule_revision, key, value.expected_pages, value.expected_attempts,
                   value.reserved_attempts, value.deficit_attempts, value.deficit_seconds, value.reason)
                  for key, value in plan.targets.items()])
        await conn.execute("""
            UPDATE catalog_capacity_windows SET planned_at = $3, queue = $4,
                queue_head_attempts = coalesce((
                    SELECT attempts FROM catalog_capacity_targets
                    WHERE window_start = $1 AND schedule_revision = $2 AND target_id = ($4::text[])[1]
                ), 0)
            WHERE window_start = $1 AND schedule_revision = $2
        """, window_start, schedule_revision, now, plan.queue)
    return plan


async def load_queue(conn: asyncpg.Connection, window_start: datetime) -> tuple[str, ...]:
    saved = await conn.fetchval("""
        SELECT queue FROM catalog_capacity_windows WHERE window_start = $1 ORDER BY schedule_revision DESC LIMIT 1
    """, window_start)
    return tuple(saved or ())


async def record_target(conn: asyncpg.Connection, window_start: datetime, target_id: str, *, attempts: int,
                        pages: int, status: str, reason: str | None = None, fresh: int = 0, stale: int = 0,
                        schedule_revision: int | None = None, now: datetime | None = None) -> bool:
    """Фактичні накопичувальні витрати; завершення підтверджує власник обходу після публікації."""
    if status == 'complete' and now is None:
        raise ValueError('Для завершення цілі потрібен час публікації')
    return await conn.fetchval("""
        UPDATE catalog_capacity_targets t SET attempts = $3, pages = $4,
            status = CASE WHEN $5 = 'complete' AND $10 > least(t.deadline, w.window_end) THEN 'missed' ELSE $5 END,
            reason = CASE WHEN $5 = 'complete' AND $10 > least(t.deadline, w.window_end)
                          THEN 'completion_after_deadline' ELSE $6 END,
            fresh = $7, stale = $8
        FROM catalog_capacity_windows w
        WHERE t.window_start = $1 AND t.target_id = $2 AND t.supported
          AND t.schedule_revision = coalesce($9, (SELECT max(schedule_revision) FROM catalog_capacity_windows
                                                WHERE window_start = $1))
          AND w.window_start = t.window_start AND w.schedule_revision = t.schedule_revision
          AND t.attempts <= $3 AND t.pages <= $4 AND t.status NOT IN ('complete', 'missed')
        RETURNING true
    """, window_start, target_id, attempts, pages, status, reason, fresh, stale, schedule_revision, now) is True


async def _storage_report(conn: asyncpg.Connection, today: date, now: datetime) -> dict:
    latest = await conn.fetchrow("""
        SELECT s.sampled_at, s.database_bytes, b.database_bytes AS baseline_bytes,
               b.sampled_at AS baseline_at
        FROM catalog_storage_samples s LEFT JOIN catalog_storage_samples b
            ON b.sample_day = s.sample_day - 30
        WHERE s.sample_day BETWEEN $1::date - 1 AND $1 AND s.sampled_at <= $2
        ORDER BY s.sample_day DESC LIMIT 1
    """, today, now)
    policy = await conn.fetchrow('SELECT quota_bytes, reserve_bytes FROM catalog_storage_policy')
    growth = (latest['database_bytes'] - latest['baseline_bytes']
              if latest is not None and latest['baseline_bytes'] is not None else None)
    days_left = None
    if growth is not None and growth > 0 and policy is not None:
        elapsed_days = (latest['sampled_at'] - latest['baseline_at']) / _DAY
        days_left = max(0, policy['quota_bytes'] - policy['reserve_bytes'] - latest['database_bytes']) * elapsed_days / growth
    return {'growth_bytes_30d': growth, 'days_until_quota': days_left,
            'database_bytes': latest['database_bytes'] if latest else None,
            'quota_bytes': policy['quota_bytes'] if policy else None,
            'reserve_bytes': policy['reserve_bytes'] if policy else None}


async def report(conn: asyncpg.Connection, *, now: datetime, days: int,
                 schedule: Sequence[ScheduleWindow] = ()) -> dict:
    """Очікувані вікна відновлюються з датованого розкладу, а не з поточного вибору."""
    if days not in (7, 30):
        raise ValueError('Звіт доступний за 7 або 30 днів')
    today = now.astimezone(KYIV).date()
    first_day = today - (days - 1) * _DAY
    scheduled = []
    for window in schedule:
        if not first_day <= window.window_start.astimezone(KYIV).date() or window.window_start > now:
            continue
        targets = []
        for target in window.targets or ():
            estimate = _estimate(target)
            targets.append(dict(target_id=target.target_id, target_revision=target.revision, mode=target.mode,
                                supported=target.supported, deadline=target.deadline.isoformat(),
                                initial_pages=estimate.expected_pages, initial_attempts=estimate.expected_attempts,
                                forecast_reason=estimate.reason))
        scheduled.append(dict(window_start=window.window_start.isoformat(), window_end=window.window_end.isoformat(),
                              schedule_revision=window.schedule_revision, targets_known=window.targets is not None,
                              targets=targets))
    async with conn.transaction():
        rows = await conn.fetch("""
            WITH scheduled AS (
                SELECT * FROM jsonb_to_recordset($3::text::jsonb) AS s(
                    window_start timestamptz, window_end timestamptz, schedule_revision bigint,
                    targets_known boolean, targets jsonb)
            ), saved AS (
                SELECT * FROM catalog_capacity_windows WHERE window_start BETWEEN $1 AND $2
            ), windows AS (
                SELECT DISTINCT ON (window_start) window_start, schedule_revision,
                    least(s.window_end, w.window_end) AS window_end,
                    coalesce(s.targets_known, false) OR coalesce(w.targets_known, false) AS targets_known,
                    s.targets
                FROM saved w FULL JOIN scheduled s USING (window_start, schedule_revision)
                ORDER BY window_start, schedule_revision DESC
            ), actual AS (
                SELECT DISTINCT ON (t.window_start, t.target_id, t.target_revision) t.*
                FROM catalog_capacity_targets t JOIN windows w USING (window_start)
                ORDER BY t.window_start, t.target_id, t.target_revision,
                    (t.status = 'complete') DESC, t.attempts DESC, t.pages DESC, t.schedule_revision DESC
            )
            SELECT w.window_start, w.window_end, w.schedule_revision, w.targets_known,
                   EXISTS (SELECT FROM catalog_capacity_windows p WHERE p.window_start = w.window_start
                           AND p.planned_at IS NOT NULL) AS started,
                   t.target_id, t.target_revision, t.mode, t.supported, t.deadline, t.initial_pages, t.initial_attempts,
                   t.expected_pages, t.expected_attempts, t.deficit_attempts, t.deficit_seconds, t.forecast_reason,
                   coalesce(a.attempts, 0) AS attempts, coalesce(a.pages, 0) AS pages,
                   coalesce(a.status, 'pending') AS status, a.reason,
                   coalesce(a.fresh, 0) AS fresh, coalesce(a.stale, 0) AS stale
            FROM windows w LEFT JOIN LATERAL (
                SELECT t.target_id, t.target_revision, t.mode, t.supported, t.deadline, t.initial_pages,
                       t.initial_attempts, t.expected_pages, t.expected_attempts, t.deficit_attempts, t.deficit_seconds,
                       t.forecast_reason
                FROM catalog_capacity_targets t
                WHERE (t.window_start, t.schedule_revision) = (w.window_start, w.schedule_revision)
                UNION ALL
                SELECT s.target_id, s.target_revision, s.mode, s.supported, s.deadline, s.initial_pages,
                       s.initial_attempts, NULL, NULL, 0, 0, s.forecast_reason
                FROM jsonb_to_recordset(w.targets) AS s(target_id text, target_revision bigint, mode text,
                    supported boolean, deadline timestamptz, initial_pages bigint, initial_attempts bigint,
                    forecast_reason text)
                WHERE NOT EXISTS (SELECT FROM catalog_capacity_targets t WHERE
                    (t.window_start, t.schedule_revision, t.target_id) =
                    (w.window_start, w.schedule_revision, s.target_id))
            ) t ON true
            LEFT JOIN actual a ON (a.window_start, a.target_id, a.target_revision) =
                                  (w.window_start, t.target_id, t.target_revision)
            ORDER BY w.window_start, t.target_id
        """, datetime.combine(first_day, datetime.min.time(), tzinfo=KYIV), now, dumps(scheduled))
        storage = await _storage_report(conn, today, now)
    modes = {mode: dict(complete=0, missed=0, unsupported=0, unknown=0, attempts=0, fresh=0, stale=0)
             for mode in ('full', 'sample')}
    windows = []
    seen = set()
    for start, group in groupby(rows, key=lambda row: row['window_start']):
        entries = list(group)
        header = entries[0]
        seen.add(start.astimezone(KYIV).date())
        missed_scheduler = not header['started'] and now >= header['window_end']
        window = {'window_start': start, 'window_end': header['window_end'],
                  'schedule_revision': header['schedule_revision'], 'targets_known': header['targets_known'],
                  'scheduler_missed': missed_scheduler, 'targets': []}
        for row in entries:
            if row['target_id'] is None:
                continue
            item = dict(row)
            item['attempt_status'] = item['status']
            mode = modes[item['mode']]
            if not item['supported']:
                item.update(status='unsupported', reason='unsupported')
            elif item['status'] != 'complete' and (now >= item['deadline'] or now >= header['window_end']):
                item.update(status='missed', reason=('scheduler_missed' if missed_scheduler else
                            item['reason'] or item['forecast_reason'] or 'deadline'))
            if item['status'] in ('complete', 'missed', 'unsupported'):
                mode[item['status']] += 1
            if item['status'] != 'complete' and item['forecast_reason'] == 'count_unknown':
                mode['unknown'] += 1
            for counter in ('attempts', 'fresh', 'stale'):
                mode[counter] += item[counter]
            item['deficit_minutes'] = item['deficit_seconds'] / 60
            window['targets'].append(item)
        windows.append(window)
    return {'days': days, 'windows': windows, 'modes': modes, 'storage': storage,
            'scheduler_missed_windows': sum(window['scheduler_missed'] for window in windows),
            'unknown_target_windows': sum(not window['targets_known'] for window in windows),
            'unknown_schedule_days': [day for n in range(days - 1) if (day := first_day + n * _DAY) not in seen]}
