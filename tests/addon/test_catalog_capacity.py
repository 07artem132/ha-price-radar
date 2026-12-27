from dataclasses import replace
from datetime import date, timedelta

import pytest
import pytest_asyncio

from price_radar.app.catalog.capacity import (
    HostLimit, Root, ScheduleWindow, Target, configure_storage, load_queue, measure_storage, plan_window,
    record_schedule, record_target, report, storage_gate,
)
from price_radar.app.catalog.windows import window_bounds
from price_radar.app.server import DATABASE

from test_storage import expect_database


@pytest_asyncio.fixture
async def capacity_db(open_client, postgres_dsn):
    client = await open_client(postgres_dsn)
    await expect_database(client, 'ok')
    return client.server.app[DATABASE]


@pytest.mark.asyncio
async def test_budget_deficit_and_missed_scheduler_with_historical_selection(capacity_db, clock):
    now = clock.now()
    end = now + timedelta(hours=2)
    # Два корені рахуються до дедуплікації; решта — службові виклики й повтори.
    large = Target('large', 'shared', now, end, 1, (Root(199_900, 100), Root(199_701, 100)),
                   overhead_attempts=2, retry_attempts=1)
    small = Target('small', 'shared', now, end, 1, (Root(100, 100),))
    unknown = replace(small, target_id='unknown-size', roots=(Root(None, 100),))
    unsupported = replace(small, target_id='unsupported', supported=False)
    async with capacity_db.acquire() as conn:
        plan = await plan_window(conn, now=now, window_start=now, window_end=end, schedule_revision=5,
                                 targets=(large, small, unknown, unsupported), remaining_attempts=3600,
                                 host_limits={'shared': HostLimit(1, remaining_attempts=3600)})
        assert plan.queue == ('small', 'unknown-size')
        assert plan.targets['large'].expected_pages == 3997
        assert plan.targets['large'].expected_attempts == 4000
        assert plan.targets['large'].deficit_attempts == 400
        assert plan.targets['large'].reserved_attempts == 0
        assert plan.targets['unknown-size'].expected_pages is None
        assert plan.targets['unknown-size'].reserved_attempts == 1
        assert await record_target(conn, now, 'small', attempts=1, pages=1, status='complete', fresh=10, now=now)
        await record_schedule(conn, window_start=now + timedelta(days=1), window_end=end + timedelta(days=1),
                              schedule_revision=6, targets=(replace(small, target_id='changed-selection',
                              opens_at=now + timedelta(days=1), deadline=end + timedelta(days=1)),))
    # Інше з’єднання читає журнал; планувальник не виконав друге й третє вікна.
    async with capacity_db.acquire() as conn:
        assert await load_queue(conn, now) == ('small', 'unknown-size')
        reconstructed = ScheduleWindow(now + timedelta(days=2), end + timedelta(days=2), 7, None)
        for days in (7, 30):
            result = await report(conn, now=now + timedelta(days=3), days=days, schedule=(reconstructed,))
            first, missed, unknown_window = result['windows']
            assert {t['target_id']: t['reason'] for t in first['targets']} == {
                'large': 'attempt_budget', 'small': None, 'unknown-size': 'count_unknown', 'unsupported': 'unsupported',
            }
            assert missed['scheduler_missed'] and not unknown_window['targets_known']
            assert missed['targets'][0]['target_id'] == 'changed-selection'
            assert result['scheduler_missed_windows'] == 2
            assert result['unknown_target_windows'] == 1
            assert result['modes']['full'] == dict(complete=1, missed=3, unsupported=1, unknown=1,
                                                   attempts=1, fresh=10, stale=0)
            assert result['storage']['growth_bytes_30d'] is None


@pytest.mark.asyncio
async def test_coverage_keeps_snapshot_when_worker_finishes_after_report_started(capacity_db, clock):
    now = clock.now()
    end = now + timedelta(hours=1)
    target = Target('shop', 'shared', now, end, 7, (Root(10, 10),))
    schedule = (ScheduleWindow(now, end, 4, (target,)),)
    async with capacity_db.acquire() as reader, capacity_db.acquire() as worker:
        await record_schedule(worker, window_start=now, window_end=end, schedule_revision=4, targets=(target,))
        async with reader.transaction(isolation='repeatable_read'):
            # Знімок зафіксовано до завершення запису. Звіт має бачити попередній стан без спроб UPSERT.
            assert await reader.fetchval('SELECT status FROM catalog_capacity_targets') == 'pending'
            assert await record_target(worker, now, 'shop', attempts=1, pages=1, status='complete', fresh=10, now=now)
            frozen = await report(reader, now=now, days=7, schedule=schedule)
            before, = frozen['windows'][0]['targets']
            assert (before['status'], before['attempts'], before['fresh']) == ('pending', 0, 0)
        async with reader.transaction(isolation='repeatable_read', readonly=True):
            current = await report(reader, now=now, days=7, schedule=schedule)
            after, = current['windows'][0]['targets']
            assert (after['status'], after['attempts'], after['fresh']) == ('complete', 1, 10)


@pytest.mark.asyncio
async def test_near_deadline_then_oldest_and_no_unreachable_work(capacity_db, clock):
    now = clock.now()
    end = now + timedelta(minutes=4)
    near = Target('near', 'shared', now, now + timedelta(minutes=1), 1, (Root(60, 1),), now)
    old = replace(near, target_id='old', deadline=now + timedelta(minutes=3), last_complete=now - timedelta(days=9))
    impossible = replace(old, target_id='too-many', roots=(Root(61, 1),), last_complete=None,
                         deadline=now + timedelta(seconds=30))
    async with capacity_db.acquire() as conn:
        async def plan(at, targets, budget):
            return await plan_window(conn, now=at, window_start=now, window_end=end, schedule_revision=1,
                                     targets=targets, remaining_attempts=budget, host_limits={'shared': HostLimit(1)})

        first = await plan(now, (old, near, impossible), 120)
        assert first.queue == ('near',)
        assert first.targets['near'].reserved_attempts == first.targets['old'].reserved_attempts == 60
        assert first.targets['too-many'].deficit_seconds >= 31
        assert await record_target(conn, now, 'near', attempts=60, pages=60, status='complete',
                                   now=now + timedelta(minutes=1))
        renewed = await plan(now + timedelta(minutes=1), (near, old, impossible), 60)
        assert renewed.queue == ('old',)
        assert 'near' not in renewed.targets
        # Рівні дедлайни і лише один резерв: старіша ціль перемагає незалежно від порядку входу.
        newer = replace(old, target_id='newer', last_complete=now)
        tied = await plan(now + timedelta(minutes=1), (newer, old), 60)
        assert tied.queue == ('old',)
        assert tied.targets['newer'].deficit_attempts == 60


@pytest.mark.asyncio
async def test_queue_rotates_only_after_progress_without_sacrificing_shared_reservations(capacity_db, clock):
    now = clock.now()
    end = now + timedelta(minutes=1)
    first = Target('first', 'one', now, end, 1, (Root(5, 1),), budget_key='network')
    second = replace(first, target_id='second', host='two')
    sample = replace(first, target_id='sample', budget_key=None, roots=(Root(1, 1),), mode='sample')
    async with capacity_db.acquire() as conn:
        async def plan(current, remaining):
            return await plan_window(conn, window_start=now, window_end=end, now=now, schedule_revision=1,
                                     targets=current, remaining_attempts=30, shared_attempts={'network': remaining},
                                     host_limits={'one': HostLimit(1), 'two': HostLimit(1)})

        assert (await plan((first, second, sample), 10)).queue == ('first', 'sample', 'second')
        assert (await plan((first, second, sample), 10)).queue[0] == 'first'
        assert await record_target(conn, now, 'first', attempts=1, pages=1, status='running')
        first = replace(first, roots=(Root(5, 1, pages_done=1),))
        assert (await plan((first, second, sample), 9)).queue == ('sample', 'second', 'first')
        assert await record_target(conn, now, 'sample', attempts=1, pages=1, status='complete', now=now)
        result = await report(conn, now=now, days=7)
        assert result['modes']['full']['complete'] == 0 and result['modes']['sample']['complete'] == 1
        reduced = await plan((first, second, sample), 8)
        assert reduced.queue == ('first',)
        assert reduced.targets['second'].deficit_attempts == 1
        after_deadline = end + timedelta(seconds=1)
        assert await record_target(conn, now, 'first', attempts=5, pages=5, status='complete', now=after_deadline)
        late = await report(conn, now=after_deadline, days=7)
        first_result = late['windows'][0]['targets'][0]
        assert (first_result['status'], first_result['reason']) == ('missed', 'completion_after_deadline')


@pytest.mark.asyncio
async def test_long_page_waits_for_a_nearer_subwindow_that_has_not_opened(capacity_db, clock):
    now = clock.now()
    end = now + timedelta(seconds=14)
    near = Target('near', 'other', now + timedelta(seconds=1), now + timedelta(seconds=3), 1, (Root(1, 1),))
    long = Target('long', 'shared', now, now + timedelta(seconds=10), 1, (Root(None, 1, estimated_count=1),),
                  seconds_per_attempt=6)
    async with capacity_db.acquire() as conn:
        plan = await plan_window(conn, now=now, window_start=now, window_end=end, schedule_revision=1,
                                 targets=(long, near), remaining_attempts=2,
                                 host_limits={'shared': HostLimit(1), 'other': HostLimit(1)})
        assert plan.queue == () and plan.next_at == near.opens_at
        assert plan.targets['near'].reserved_attempts == plan.targets['long'].reserved_attempts == 1
        assert plan.targets['long'].reason == 'estimated_count'


@pytest.mark.parametrize('day, seconds', [(date(2025, 3, 30), 3600), (date(2025, 10, 26), 10800)])
@pytest.mark.asyncio
async def test_dst_subwindow_global_scan_pause_and_slow_pages(capacity_db, day, seconds):
    night = window_bounds(day, ('02:30', '04:30'))
    assert (night.ends_at - night.starts_at).total_seconds() == seconds
    subwindow = window_bounds(day, ('02:30', '04:30'), ('03:30', '04:00'))
    now = night.starts_at
    scan_end = now + timedelta(seconds=120)
    block = ((now, scan_end),)
    paused_until = now + timedelta(seconds=150)
    # Скорочений на 20% доступний час, повільні відповіді — 2 с, скан — 120 с, пауза — ще 30 с.
    cutoff = night.ends_at - timedelta(seconds=(seconds - 120) / 5)
    fit = int((cutoff - paused_until).total_seconds()) // 2
    slow = Target('slow', 'shared', now, night.ends_at, 1, (Root(fit + 1, 1),))
    admissible = replace(slow, target_id='fits', roots=(Root(fit, 1),))
    narrow = replace(slow, target_id='narrow', host='other', opens_at=subwindow.starts_at,
                     deadline=subwindow.ends_at, roots=(Root(seconds, 1),))
    limits = {'shared': HostLimit(2, paused_until), 'other': HostLimit(1, scan_blocks=block)}
    async with capacity_db.acquire() as conn:
        async def plan(at):
            return await plan_window(conn, now=at, window_start=now, window_end=night.ends_at,
                                     schedule_revision=1, targets=(narrow, slow, admissible),
                                     remaining_attempts=10_000, host_limits=limits)

        waiting = await plan(now)
        assert waiting.queue == () and waiting.next_at == paused_until
        assert waiting.targets['slow'].deficit_seconds == 2
        assert waiting.targets['narrow'].deficit_seconds > 0
        ready = await plan(paused_until)
        assert ready.queue == ('fits',)
        assert ready.targets['fits'].reserved_attempts == fit


@pytest.mark.asyncio
async def test_quota_rechecked_after_dispatch_before_next_page_and_resumes(capacity_db, clock):
    now = clock.now()
    async with capacity_db.acquire() as conn:
        assert await storage_gate(conn) == 'storage_unknown'
        before = await measure_storage(conn, now=now - timedelta(days=30))
        await configure_storage(conn, quota_bytes=before, reserve_bytes=None)
        assert await storage_gate(conn) == 'storage_unknown'
        # pg_database_size змінюється і під час VACUUM; не покладаємося на точність до байта.
        margin = 1024 * 1024
        await configure_storage(conn, quota_bytes=before, reserve_bytes=margin)
        assert await storage_gate(conn) == 'storage_insufficient'
        await configure_storage(conn, quota_bytes=before + 3 * margin, reserve_bytes=margin)
        assert await storage_gate(conn) is None
        # Відправка вже дозволена; інший запис у цій PostgreSQL БД займає місце.
        await conn.execute('CREATE TABLE capacity_other_writer AS SELECT generate_series(1, 250000) AS item')
        assert await storage_gate(conn) == 'storage_insufficient'
        latest = await measure_storage(conn, now=now)
        await configure_storage(conn, quota_bytes=latest + 4 * margin, reserve_bytes=margin)
        assert await storage_gate(conn) is None
        storage = (await report(conn, now=now, days=30))['storage']
        assert storage['database_bytes'] == latest
        assert storage['growth_bytes_30d'] == latest - before > 0
        assert storage['days_until_quota'] > 0
