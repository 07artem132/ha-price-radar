import asyncio
from datetime import UTC, date, datetime, timedelta

import pytest

from price_radar.app.catalog.windows import CatalogAttemptDenied, CatalogWindows, window_bounds
from price_radar.app.clock import ManualClock
from price_radar.app.http import HttpResponse, ReplayTransport, catalog_attempt_budget
from price_radar.app.server import DATABASE, DISCOVERY, HTTP

from test_price_collection import request
from test_storage import expect_database

HOST = "stores-api.zakaz.ua"
URL = f"https://{HOST}/stores/"
OTHER_URL = "https://api.silpo.ua/api/test"


class _PaceClock(ManualClock):
    def __init__(self):
        super().__init__(datetime(2025, 1, 20, 6, tzinfo=UTC))
        self.waiting_for_four_seconds = asyncio.Event()

    async def sleep(self, seconds):
        if seconds == 4:
            self.waiting_for_four_seconds.set()
        await super().sleep(seconds)


@pytest.fixture
def clock():
    return _PaceClock()


@pytest.mark.parametrize(("day", "global_hours", "chain_hours", "utc_bounds"), [
    ("2025-01-20", ("23:00", "02:00"), ("00:00", "01:30"),
     ("2025-01-20T22:00:00+00:00", "2025-01-20T23:30:00+00:00")),
    ("2025-03-30", ("01:00", "06:00"), None,
     ("2025-03-29T23:00:00+00:00", "2025-03-30T03:00:00+00:00")),
    ("2025-10-26", ("01:00", "06:00"), None,
     ("2025-10-25T22:00:00+00:00", "2025-10-26T04:00:00+00:00")),
    ("2025-03-29", ("23:00", "06:00"), ("03:30", "04:15"),
     ("2025-03-30T01:00:00+00:00", "2025-03-30T01:15:00+00:00")),
    ("2025-10-25", ("23:00", "06:00"), ("03:30", "03:45"),
     ("2025-10-26T00:30:00+00:00", "2025-10-26T01:45:00+00:00")),
])
def test_window_bounds_follow_kyiv_calendar_but_use_absolute_half_open_intervals(
    day, global_hours, chain_hours, utc_bounds,
):
    day = date.fromisoformat(day)
    start, end = map(datetime.fromisoformat, utc_bounds)
    window = window_bounds(day, global_hours, chain_hours)
    assert (window.window_day, window.starts_at, window.ends_at) == (day, start, end)
    assert not window.contains(start - timedelta(microseconds=1))
    assert window.contains(start)
    assert window.contains(end - timedelta(microseconds=1))
    assert not window.contains(end)


async def _set_policy(client, **values):
    policy = (await request(client, "GET", "/api/settings"))["policy"]
    await request(client, "POST", "/api/settings", json={"policy": {
        "schema_version": policy["schema_version"], "revision": policy["revision"], "values": values,
    }})


def _windows(client, clock):
    db = client.app[DATABASE]
    registry = client.app[DISCOVERY].policy

    async def read_policy(conn):
        discovery, policy = await db._settings_state(conn)
        return registry.response(policy, discovery)

    return CatalogWindows(clock, db, read_policy)


async def _send(client, windows, chain, day, url=URL):
    with catalog_attempt_budget(windows.charge_for(chain, day)):
        await client.app[HTTP].request("GET", url)


def _replay():
    ok = HttpResponse(200, b"[]", {"Content-Type": "application/json"})
    return ReplayTransport({("GET", URL): ok, ("GET", OTHER_URL): ok})


def _move(clock, hour, minute=0, *, day=20):
    clock.advance(datetime(2025, 1, day, hour, minute, tzinfo=UTC) - clock.now())


async def test_midnight_policy_change_and_restart_leave_one_of_3600_sends(open_client, postgres_dsn, clock):
    replay = _replay()
    _move(clock, 21)  # 23:00 Kyiv
    client = await open_client(postgres_dsn, transport=replay)
    await expect_database(client, "ok")
    await _set_policy(client, catalog_enabled=True, catalog_window=["23:00", "02:00"])
    windows = _windows(client, clock)
    planned = await windows.acquire("metro", HOST)
    assert (planned.window_day, planned.remaining) == (date(2025, 1, 20), 3600)
    for _ in range(3599):
        await _send(client, windows, "metro", planned.window_day)
        clock.advance(timedelta(seconds=1))

    _move(clock, 22, 1)  # 00:01 Kyiv, already a different day of observation
    await _set_policy(client, catalog_window=["00:00", "02:00"])
    await client.close()
    client = await open_client(postgres_dsn, transport=replay)
    await expect_database(client, "ok")
    windows = _windows(client, clock)
    resumed = await windows.acquire("megamarket", HOST)
    assert clock.today() == date(2025, 1, 21)
    assert (resumed.window_day, resumed.remaining, resumed.starts_at) == (
        planned.window_day, 1, datetime(2025, 1, 20, 22, tzinfo=UTC),
    )
    await _send(client, windows, "megamarket", resumed.window_day)
    clock.advance(timedelta(seconds=1))
    with pytest.raises(CatalogAttemptDenied) as denied:
        await _send(client, windows, "metro", planned.window_day)
    assert denied.value.state.reason == "host_budget_exhausted"
    assert len(replay.requests) == 3600

    await _set_policy(client, catalog_window=["00:00", "03:00"], catalog_zakaz_host_budget=5000)
    _move(clock, 0, 30, day=21)  # 02:30 Kyiv, after the originally saved night
    overlap = await windows.acquire("metro", HOST)
    assert overlap.reason == "outside_window"
    assert overlap.next_at == datetime(2025, 1, 21, 22, tzinfo=UTC)
    _move(clock, 22, day=21)
    fresh = await windows.acquire("metro", HOST)
    assert (fresh.window_day, fresh.remaining, fresh.reason) == (date(2025, 1, 22), 5000, None)


async def test_live_narrowing_between_plan_and_send_and_subwindow_after_midnight(open_client, postgres_dsn, clock):
    replay = _replay()
    _move(clock, 21, 55)
    client = await open_client(postgres_dsn, transport=replay)
    await expect_database(client, "ok")
    await _set_policy(client, catalog_enabled=True, catalog_window=["23:00", "02:00"],
                      catalog_window_overrides={"metro": ["00:00", "01:30"]}, catalog_zakaz_host_budget=4)
    windows = _windows(client, clock)
    waiting = await windows.acquire("metro", HOST)
    assert waiting.reason == "outside_window"
    assert waiting.next_at == datetime(2025, 1, 20, 22, tzinfo=UTC)
    _move(clock, 22)
    planned = await windows.acquire("metro", HOST)
    assert planned.window_day == date(2025, 1, 20)
    await _send(client, windows, "metro", planned.window_day)
    clock.advance(timedelta(seconds=1))

    await _set_policy(client, catalog_enabled_overrides={"metro": False})
    with pytest.raises(CatalogAttemptDenied) as denied:
        await _send(client, windows, "metro", planned.window_day)
    assert denied.value.state.reason == "disabled"
    await _set_policy(client, catalog_enabled_overrides={}, catalog_host_budget_overrides={"metro": 1})
    with pytest.raises(CatalogAttemptDenied) as denied:
        await _send(client, windows, "metro", planned.window_day)
    assert denied.value.state.reason == "chain_budget_exhausted"
    await _set_policy(client, catalog_host_budget_overrides={"metro": 3}, catalog_zakaz_host_budget=3,
                      catalog_window=["23:00", "01:00"], catalog_window_overrides={"metro": ["00:00", "01:00"]})
    state = await windows.state("metro", HOST)
    assert (state.host_remaining, state.chain_remaining) == (2, 0)
    await _send(client, windows, "megamarket", planned.window_day)
    await _set_policy(client, catalog_zakaz_host_budget=4, catalog_window=["23:00", "02:00"])
    _move(clock, 23, 1)
    with pytest.raises(CatalogAttemptDenied) as denied:
        await _send(client, windows, "megamarket", planned.window_day)
    assert denied.value.state.reason == "outside_window"
    assert replay.requests == [("GET", URL), ("GET", URL)]


async def test_final_host_attempt_is_atomic_and_separate_actual_host_keeps_budget(open_client, postgres_dsn, clock):
    replay = _replay()
    _move(clock, 21)
    client = await open_client(postgres_dsn, transport=replay)
    await expect_database(client, "ok")
    await _set_policy(client, catalog_enabled=True, catalog_window=["23:00", "02:00"],
                      catalog_zakaz_host_budget=1, catalog_host_budget=2)
    windows = _windows(client, clock)
    day = (await windows.acquire("metro", HOST)).window_day
    # Власні HttpClient у двох екземплярів не поділяють процесний lock хоста.
    other_client = await open_client(postgres_dsn, transport=replay)
    await expect_database(other_client, "ok")
    other_windows = _windows(other_client, clock)
    results = await asyncio.gather(
        _send(client, windows, "metro", day),
        _send(other_client, other_windows, "megamarket", day),
        return_exceptions=True,
    )
    denied, = (result for result in results if result is not None)
    assert isinstance(denied, CatalogAttemptDenied)
    assert denied.state.reason == "host_budget_exhausted"
    await _send(client, windows, "metro", day, OTHER_URL)
    assert (await windows.state("megamarket", "api.silpo.ua")).host_remaining == 1
    assert replay.requests == [("GET", URL), ("GET", OTHER_URL)]


async def test_interval_wait_does_not_charge_and_rechecks_live_policy(open_client, postgres_dsn, clock):
    replay = _replay()
    _move(clock, 21)
    client = await open_client(postgres_dsn, transport=replay)
    await expect_database(client, "ok")
    await _set_policy(client, catalog_enabled=True, catalog_window=["23:00", "02:00"],
                      catalog_zakaz_host_budget=2)
    windows = _windows(client, clock)
    day = (await windows.acquire("metro", HOST)).window_day
    await _send(client, windows, "metro", day)
    clock.advance(timedelta(seconds=1))
    await _set_policy(client, catalog_request_interval_seconds_overrides={"metro": 5})

    waiting = asyncio.create_task(_send(client, windows, "metro", day))
    try:
        async with asyncio.timeout(3):
            await clock.waiting_for_four_seconds.wait()
            state = await windows.state("metro", HOST)
            assert (state.reason, state.remaining, state.next_at) == (
                "interval", 1, clock.now() + timedelta(seconds=4),
            )
            await _set_policy(client, catalog_enabled=False)
            clock.advance(timedelta(seconds=4))
            with pytest.raises(CatalogAttemptDenied) as denied:
                await waiting
            assert denied.value.state.reason == "disabled"
    finally:
        if not waiting.done():
            waiting.cancel()
            await asyncio.gather(waiting, return_exceptions=True)
    assert replay.requests == [("GET", URL)]
