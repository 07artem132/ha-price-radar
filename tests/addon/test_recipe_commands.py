import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.http import ReplayTransport
from price_radar.app.panel import create_panel
from price_radar.app.recipe_commands import RecipeCommandError, RecipeCommandRow
from price_radar.app.server import (
    ACCOUNTS, CART, DATABASE, DISCOVERY, LOGIN_MANAGER, MATCHING, RECIPE_COMMANDS, RECIPE_PLANS,
    RECIPE_POLICIES, RECIPE_SEARCH,
)
from test_recipe_plans import basket_setup, save
from test_store_discovery import body

COMMANDS = "/api/recipes/commands"
ROWS = (
    RecipeCommandRow("egg", "яйце 2 шт", "Тестова кількість"),
    RecipeCommandRow("flour", "борошно 18 г", "Дві ложки"),
)


@pytest.fixture
async def start(open_client, postgres_dsn, tmp_path):
    async def open_(transport=None, **kwargs):
        api = await open_client(postgres_dsn, transport=transport or ReplayTransport({}), data_dir=tmp_path, **kwargs)
        async with asyncio.timeout(5):
            await api.app[DATABASE].wait_ready()
        return api

    return open_


def offer(session=None, *, pickup=None, **target):
    return {"session": session or str(uuid4()), "targets": {
        "shopping": {"revision": "r1", "name": "Покупки", "status": "ready"} | target,
        "pickup": {"revision": "r2", "name": "Самовивіз", "status": pickup or "unconfigured"},
    }}


async def claim(api, contact, *, status=200):
    return await body(api, "POST", f"{COMMANDS}/claim", json=contact, status=status)


async def report(api, command, contact, status, row=None, *, http=200):
    data = {"session": contact["session"], "status": status}
    if row is not None:
        data["row"] = row
    return await body(api, "POST", f"{COMMANDS}/{command['id']}/result", json=data, status=http)


async def wait_poll(clock):
    # Synchronize with the manual clock so an advance cannot race HTTP request dispatch.
    deadline = clock.now() + timedelta(seconds=5)
    async with asyncio.timeout(2):
        while deadline not in clock._waiters.values():
            await asyncio.sleep(0)


async def poll(api, clock, **target):
    contact = offer(**target)
    task = asyncio.create_task(claim(api, contact))
    try:
        await wait_poll(clock)
        clock.advance(timedelta(seconds=5))
        assert await task == {"command": None}
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    return contact


async def test_claim_waits_five_seconds_then_has_fifteen_second_contact(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    with pytest.raises(RecipeCommandError) as exc:
        broker.preview("shopping", ROWS)
    assert exc.value.details["error"] == "recipient_unavailable"
    contact = offer()
    task = asyncio.create_task(claim(api, contact))
    try:
        await wait_poll(clock)
        clock.advance(timedelta(seconds=4, milliseconds=999))
        await asyncio.sleep(0)
        assert not task.done()
        clock.advance(timedelta(milliseconds=1))
        async with asyncio.timeout(2):
            assert await task == {"command": None}
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    clock.advance(timedelta(seconds=10))
    preview = broker.preview("shopping", ROWS)
    clock.advance(timedelta(milliseconds=1))
    with pytest.raises(RecipeCommandError) as exc:
        await broker.confirm(preview["preview_id"])
    assert exc.value.details["error"] == "recipient_unavailable"
    await poll(api, clock, session=contact["session"])
    with pytest.raises(RecipeCommandError) as exc:
        await broker.confirm(preview["preview_id"])
    assert exc.value.details["error"] == "target_changed"


async def test_two_claimers_get_one_immutable_confirmed_selection(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    preview = broker.preview("shopping", ROWS)
    confirm = await broker.confirm(preview["preview_id"], selected=["flour"])
    assert (await broker.confirm(preview["preview_id"], selected=["flour"]))["id"] == confirm["id"]
    assert confirm["status"] == "waiting"
    first = asyncio.create_task(claim(api, contact))
    second = asyncio.create_task(claim(api, contact))
    try:
        async with asyncio.timeout(2):
            done, _ = await asyncio.wait({first, second}, return_when=asyncio.FIRST_COMPLETED)
        command = next(iter(done)).result()["command"]
        assert command == {"id": confirm["id"], "kind": "shopping", "revision": "r1",
                           "expires_at": confirm["expires_at"], "rows": [preview["rows"][1]]}
        assert await report(api, command, offer(), "ready", "flour", http=409)
        assert await report(api, command, contact, "added", "flour", http=409)
        assert await report(api, command, contact, "ready", "flour") == {"ok": True}
        assert await report(api, command, contact, "ready", "flour", http=409)
        assert await report(api, command, contact, "added", "flour") == {"ok": True}
        assert await report(api, command, contact, "added", "flour") == {"ok": True}
        assert await report(api, command, contact, "present", "flour", http=409)
        assert broker.status(command["id"])["rows"] == [{"id": "flour", "status": "added"}]
        assert broker.status(command["id"])["status"] == "success"
        await wait_poll(clock)
        clock.advance(timedelta(seconds=5))
        async with asyncio.timeout(2):
            assert (await asyncio.gather(first, second)).count({"command": None}) == 1
    finally:
        for task in (first, second):
            if not task.done():
                task.cancel()
        await asyncio.gather(first, second, return_exceptions=True)


@pytest.mark.parametrize("change", ["revision", "features", "close", "replacement", "disabled"])
async def test_live_change_forbids_next_row(start, clock, change):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    preview = broker.preview("shopping", ROWS)
    await broker.confirm(preview["preview_id"])
    command = (await claim(api, contact))["command"]
    await report(api, command, contact, "ready", "egg")
    await report(api, command, contact, "added", "egg")
    if change == "revision":
        await poll(api, clock, session=contact["session"], revision="new")
    elif change == "features":
        await poll(api, clock, session=contact["session"], revision="new", status="unsupported_features")
        with pytest.raises(RecipeCommandError) as exc:
            broker.preview("shopping", ROWS)
        assert exc.value.details["destination"]["status"] == "unsupported_features"
    elif change == "close":
        assert await claim(api, contact | {"close": True}) == {"command": None}
        assert await claim(api, contact) == {"command": None}
    elif change == "replacement":
        await poll(api, clock, revision="new")
        assert await claim(api, contact) == {"command": None}
    else:
        revision = (await body(api, "GET", "/api/settings"))["policy"]["revision"]
        await body(api, "POST", "/api/settings", json={"policy": {"schema_version": 1, "revision": revision,
                                                                    "values": {"recipes_enabled": False}}})
    await report(api, command, contact, "ready", "flour", http=409)
    assert await report(api, command, contact, "added", "egg") == {"ok": True}
    assert broker.status(command["id"])["status"] == "partial"
    assert broker.status(command["id"])["rows"] == [{"id": "egg", "status": "added"},
                                                     {"id": "flour", "status": "cancelled"}]


async def test_fixed_deadline_between_rows_and_one_day_report_retention(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    preview = broker.preview("shopping", ROWS)
    await broker.confirm(preview["preview_id"])
    command = (await claim(api, contact))["command"]
    await report(api, command, contact, "ready", "egg")
    await report(api, command, contact, "added", "egg")
    # Keep the same session in contact; none of the polls or reports resets the command deadline.
    for _ in range(24):
        await poll(api, clock, session=contact["session"])
    await report(api, command, contact, "ready", "flour", http=409)
    assert broker.status(command["id"])["rows"] == [{"id": "egg", "status": "added"},
                                                     {"id": "flour", "status": "expired"}]
    followup = broker.preview("shopping", ROWS)
    with pytest.raises(RecipeCommandError) as exc:
        await broker.confirm(followup["preview_id"])
    assert exc.value.details["error"] == "reconciliation_required"
    clock.advance(timedelta(hours=24, microseconds=-1))
    assert await report(api, command, contact, "added", "egg") == {"ok": True}
    clock.advance(timedelta(microseconds=1))
    await report(api, command, contact, "added", "egg", http=404)
    with pytest.raises(RecipeCommandError) as exc:
        broker.status(command["id"])
    assert exc.value.status == 404


async def test_lost_claim_and_addon_restart_never_replay(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    preview = broker.preview("shopping", ROWS)
    await broker.confirm(preview["preview_id"])
    command = (await claim(api, contact))["command"]
    earlier = broker.preview("shopping", ROWS)
    new = await poll(api, clock, revision="new")
    assert broker.status(command["id"])["status"] == "uncertain"
    await report(api, command, new, "ready", "egg", http=409)
    with pytest.raises(RecipeCommandError):
        await broker.confirm(earlier["preview_id"], reconcile=True)
    fresh = broker.preview("shopping", ROWS)
    assert fresh["reconciliation_required"] is True
    with pytest.raises(RecipeCommandError) as exc:
        await broker.confirm(fresh["preview_id"])
    assert exc.value.details["error"] == "reconciliation_required"
    queued = await broker.confirm(fresh["preview_id"], reconcile=True)
    await api.close()
    restarted = await start()
    await poll(restarted, clock, session=new["session"], revision="new")
    assert restarted.app[RECIPE_COMMANDS].status(queued["id"])["status"] == "cancelled"
    assert restarted.app[RECIPE_COMMANDS].status(command["id"])["status"] == "uncertain"
    await report(restarted, queued, new, "ready", "egg", http=409)


async def test_addon_restart_retains_partial_report_and_reconciliation(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    preview = broker.preview("shopping", ROWS)
    await broker.confirm(preview["preview_id"])
    command = (await claim(api, contact))["command"]
    await report(api, command, contact, "ready", "egg")
    await report(api, command, contact, "added", "egg")
    await api.close()

    restarted = await start()
    broker = restarted.app[RECIPE_COMMANDS]
    await poll(restarted, clock, session=contact["session"])
    assert await report(restarted, command, contact, "added", "egg") == {"ok": True}
    await report(restarted, command, contact, "ready", "flour", http=409)
    result = broker.status(command["id"])
    assert result["status"] == "partial"
    assert result["rows"] == [{"id": "egg", "status": "added"}, {"id": "flour", "status": "cancelled"}]
    fresh = broker.preview("shopping", ROWS)
    assert fresh["reconciliation_required"] is True
    with pytest.raises(RecipeCommandError) as exc:
        await broker.confirm(fresh["preview_id"])
    assert exc.value.details["error"] == "reconciliation_required"


async def test_missing_result_late_report_does_not_reopen_command(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    preview = broker.preview("shopping", ROWS)
    await broker.confirm(preview["preview_id"])
    command = (await claim(api, contact))["command"]
    await report(api, command, contact, "ready", "egg")
    assert await claim(api, contact | {"close": True}) == {"command": None}
    assert broker.status(command["id"])["status"] == "uncertain"
    await report(api, command, contact, "ready", "flour", http=409)
    assert await report(api, command, contact, "added", "egg") == {"ok": True}
    assert await report(api, command, contact, "added", "egg") == {"ok": True}
    assert broker.status(command["id"])["status"] == "partial"


async def test_internal_contract_does_not_accept_entity_service_or_rows(start):
    api = await start()
    contact = offer()
    for data in (contact | {"entity_id": "todo.any"}, contact | {"service": "todo.add_item"},
                 contact | {"rows": []}, contact | {"session": "not-a-uuid"}):
        assert (await claim(api, data, status=400))["error"] == "invalid_command_request"
    assert (await api.get(f"{COMMANDS}/claim")).status == 405


async def test_confirm_checks_recipient_after_source_revalidation(start, clock):
    api = await start()
    broker = api.app[RECIPE_COMMANDS]
    contact = await poll(api, clock)
    ready, released = asyncio.Event(), asyncio.Event()

    async def source_check():
        ready.set()
        await released.wait()

    preview = broker.preview("shopping", ROWS, revalidate=source_check)
    task = asyncio.create_task(broker.confirm(preview["preview_id"]))
    try:
        async with asyncio.timeout(2):
            await ready.wait()
        await poll(api, clock, session=contact["session"], revision="new")
        released.set()
        with pytest.raises(RecipeCommandError) as exc:
            await task
        assert exc.value.details["error"] == "target_changed"
        await poll(api, clock, session=contact["session"], revision="new")
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_ingress_confirm_requires_same_destination_and_claims_only_saved_pickup_rows(start, clock):
    opened = []

    async def ingress(transport, *, settings):
        api = await start(transport, panel_port=0, recipe_settings=settings)
        app = api.app
        panel = TestClient(TestServer(create_panel(app[LOGIN_MANAGER], app[ACCOUNTS], app[DATABASE],
                                                  allowed_peer="127.0.0.1", recipe_search=app[RECIPE_SEARCH],
                                                  matching=app[MATCHING], clock=clock,
                                                  recipe_policies=app[RECIPE_POLICIES], discovery=app[DISCOVERY],
                                                  cart_api=app[CART], recipe_plans=app[RECIPE_PLANS],
                                                  recipe_commands=app[RECIPE_COMMANDS])))
        await panel.start_server()
        opened.append(panel)
        return api, panel, None

    try:
        api, panel, replay, _, _, request = await basket_setup(ingress, clock)
        plan = await save(panel, request)
        plan_id = plan["plan_id"]
        guarded = await body(api, "GET", f"/api/plan/{plan_id}?for_pickup=true")
        assert "_recipe_inputs" not in guarded and guarded["plan_id"] == plan_id
        path = "/recipes/commands"
        payload = {"kind": "pickup", "plan_id": plan_id}
        assert (await panel.post(f"{path}/preview", json=payload | {"entity_id": "todo.any"})).status == 400
        assert (await panel.post(f"{path}/preview", json=payload, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
        assert (await panel.post(COMMANDS + "/claim", json=offer())).status == 404
        assert (await api.post(f"{path}/preview", json=payload)).status == 404
        assert (await body(panel, "POST", f"{path}/preview", json=payload, status=503))["error"] == "recipient_unavailable"

        contact = await poll(api, clock, pickup="ready")
        preview = await body(panel, "POST", f"{path}/preview", json=payload)
        row, = preview["rows"]
        assert "× 8 " in row["summary"] and row["description"] == f"price_radar:plan:{plan_id}"
        submitted = {"preview_id": preview["preview_id"], "selected": [row["id"]]}
        # A new writer advertising exactly the same target cannot use a preview bound to the old writer.
        contact = await poll(api, clock, pickup="ready")
        assert (await body(panel, "POST", f"{path}/confirm", json=submitted, status=409))["error"] == "target_changed"

        preview = await body(panel, "POST", f"{path}/preview", json=payload)
        submitted["preview_id"] = preview["preview_id"]
        waiting = asyncio.create_task(claim(api, contact))
        try:
            await wait_poll(clock)
            confirmed = await body(panel, "POST", f"{path}/confirm", json=submitted, status=201)
            async with asyncio.timeout(2):
                command = (await waiting)["command"]
            assert command["rows"] == [row] and command["id"] == confirmed["id"]
            assert await report(api, command, contact, "present", row["id"]) == {"ok": True}
            final = await body(panel, "GET", f"{path}/{command['id']}")
            assert final["status"] == "success" and final["rows"] == [{"id": row["id"], "status": "present"}]
            assert not replay.calls
        finally:
            if not waiting.done():
                waiting.cancel()
                await asyncio.gather(waiting, return_exceptions=True)
    finally:
        await asyncio.gather(*(panel.close() for panel in opened))
