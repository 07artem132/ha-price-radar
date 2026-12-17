import asyncio
from datetime import datetime, time, timedelta
from shutil import copyfile
from uuid import uuid4

from price_radar.app.clock import KYIV
from price_radar.app.db import MIGRATIONS
from price_radar.app.http import ReplayTransport
from price_radar.app.recipe_pantry import RecipePantry
from price_radar.app.server import DATABASE

from test_local_cart import cart, mutation
from test_recipe_search import recipe_panel
from test_recipe_settings import PREFERENCES, ingress, patch

PANTRY = "/recipes/pantry"
PREVIEW = f"{PANTRY}/preview"
CONFIRM = f"{PANTRY}/confirm"
CALCULATE = "/recipes/calculate"


async def call(panel, method, path, *, status=200, **kwargs):
    async with panel.request(method, path, **kwargs) as response:
        assert response.status == status, await response.text()
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json()


async def configure(panel, **values):
    current = await call(panel, "GET", PREFERENCES)
    return await call(panel, "POST", PREFERENCES, json=patch(current["revision"], values))


def line(*, product="часник", query="часник", unit="clove", acquired="0", used="0", cost=None, **correction):
    return {"product": product, "query": query, "unit": unit, "acquired": acquired, "used": used,
            "acquired_cost_cents": cost, **correction}


def change(revision, *lines):
    return {"confirmation_id": str(uuid4()), "revision": revision, "lines": list(lines)}


def lot(*, lot_id=None, label_date=None, date_kind=None, opened="unknown", **movement):
    return line(lot_id=lot_id, label_date=label_date, date_kind=date_kind, opened=opened, **movement)


def lot_change(state, *lines):
    return change(state["revision"], *lines) | {"policy_revision": state["policy_revision"]}


async def test_pantry_receipt_calculation_consumption_and_replay(recipe_panel):
    transport = ReplayTransport({})
    api, panel, _ = await recipe_panel(transport)
    await configure(panel, recipe_pantry_enabled=True)
    before = await call(panel, "GET", PANTRY)
    assert before["entries"] == []
    receipt = change(before["revision"], line(acquired="10", used="1", cost=100))

    preview = await call(panel, "POST", PREVIEW, json=receipt)
    movement, = preview["lines"]
    assert [movement[field] for field in ("before", "acquired", "used", "after")] == ["0", "10", "1", "9"]
    assert movement["cost_cents"] == 90
    assert await call(panel, "GET", PANTRY) == before

    saved, retransmitted = await asyncio.gather(*(call(panel, "POST", CONFIRM, json=receipt) for _ in range(2)))
    assert saved == retransmitted
    stocked = await call(panel, "GET", PANTRY)
    assert stocked["revision"] != before["revision"]
    garlic, = stocked["entries"]
    assert garlic["quantity"] == "9" and garlic["cost_cents"] == 90

    draft = await cart(panel, mutation(0, "add", kind="need", query="часник", quantity="4", unit="clove"))
    garlic_need, = draft["lines"]
    with_oil = await cart(panel, mutation(draft["cart_revision"], "add", kind="need", query="олія",
                                         quantity="100", unit="ml"))
    oil_need = with_oil["lines"][1]
    edited = await cart(panel, mutation(with_oil["cart_revision"], "update", line_id=garlic_need["id"], quantity="3"))
    assert await call(panel, "GET", PANTRY) == stocked
    await cart(panel, mutation(edited["cart_revision"], "remove", line_id=oil_need["id"]))
    assert await call(panel, "GET", PANTRY) == stocked

    need = {"include_cart": True}
    calculated = await call(panel, "POST", CALCULATE, json=need)
    result = calculated["combined"]
    assert result["checkout_cents"] == 0 and result["used_cents"] == 30
    assert result["basket"]["items"][0]["pantry"] == "3"
    assert await call(panel, "GET", PANTRY) == stocked

    consume = change(stocked["revision"], line(used="3"))
    stale = change(stocked["revision"], line(used="2"))
    used = await call(panel, "POST", CONFIRM, json=consume)
    assert used["lines"][0]["after"] == "6"
    assert used["lines"][0]["cost_cents"] == 60
    assert await call(panel, "POST", CONFIRM, json=receipt) == saved
    assert await call(panel, "POST", CONFIRM, json=consume) == used
    conflict = await call(panel, "POST", CONFIRM, status=409, json=stale)
    assert conflict["current"]["entries"][0]["quantity"] == "6"
    await call(panel, "POST", CALCULATE, status=409, json=need | {"version": calculated["version"]})
    assert not transport.requests
    assert (await api.get(PANTRY)).status == 404
    assert (await api.post(CONFIRM, json=receipt)).status == 404


async def test_calculation_rejects_snapshot_that_expires_during_pantry_revision(recipe_panel, clock, monkeypatch):
    _, panel, _ = await recipe_panel(ReplayTransport({}))
    await configure(panel, recipe_pantry_enabled=True)
    before = await call(panel, "GET", PANTRY)
    await call(panel, "POST", CONFIRM, json=change(before["revision"], line(acquired="3", cost=30)))

    read_revision = RecipePantry.revision

    async def revision(pantry):
        clock.advance(timedelta(hours=24))
        return await read_revision(pantry)

    monkeypatch.setattr(RecipePantry, "revision", revision)
    await cart(panel, mutation(0, "add", kind="need", query="часник", quantity="3", unit="clove"))
    need = {"include_cart": True}
    await call(panel, "POST", CALCULATE, status=409, json=need)


async def test_pantry_concurrent_edits_rollback_and_preserve_unknown_cost(recipe_panel):
    _, panel, _ = await recipe_panel(ReplayTransport({}))
    await configure(panel, recipe_pantry_enabled=True)
    initial = await call(panel, "GET", PANTRY)
    receipt = change(initial["revision"], line(acquired="9"))
    revision = (await call(panel, "POST", CONFIRM, json=receipt))["revision"]
    another = change(revision, line(acquired="1", cost=10))
    one = change(revision, line(used="2"))
    responses = await asyncio.gather(panel.post(CONFIRM, json=another), panel.post(CONFIRM, json=one))
    try:
        assert sorted(response.status for response in responses) == [200, 409]
        winner, loser = sorted(responses, key=lambda response: response.status)
        applied, rejected = await asyncio.gather(winner.json(), loser.json())
    finally:
        for response in responses:
            response.release()
    current = await call(panel, "GET", PANTRY)
    assert rejected["current"] == current
    row, = current["entries"]
    assert row["quantity"] == applied["lines"][0]["after"]
    assert row["cost_cents"] is None

    invalid = change(current["revision"], line(product="цукор", query="цукор", unit="g", acquired="10", cost=1),
                     line(used="99"))
    await call(panel, "POST", CONFIRM, status=400, json=invalid)
    assert await call(panel, "GET", PANTRY) == current
    collision = receipt | {"lines": [line(acquired="50")]}
    await call(panel, "POST", CONFIRM, status=409, json=collision)
    assert await call(panel, "GET", PANTRY) == current

    correction = change(current["revision"], line(used="1/2", corrected_cost_cents=42))
    confirmed = await call(panel, "POST", CONFIRM, json=correction)
    assert confirmed["lines"][0]["after"] == ("19/2" if row["quantity"] == "10" else "13/2")
    assert confirmed["lines"][0]["cost_cents"] == 42


async def test_pantry_weighted_cost_remains_exact_after_restart(recipe_panel):
    api, panel, _ = await recipe_panel(ReplayTransport({}))
    await configure(panel, recipe_pantry_enabled=True)
    before = await call(panel, "GET", PANTRY)
    # 3 г за 1 коп. − 2 г лишає 1 г за 1/3 коп., а не безоплатний запас.
    receipt = change(before["revision"], line(product="Борошно", query="  Борошно ", unit="kg",
                                               acquired="0.003", used="0.002", cost=1))
    received = await call(panel, "POST", CONFIRM, json=receipt)
    stock = await call(panel, "GET", PANTRY)
    row, = stock["entries"]
    assert (row["product"], row["query"], row["unit"], row["quantity"]) == ("борошно", "борошно", "g", "1")
    await panel.close()
    await api.close()

    _, restarted, _ = await recipe_panel(ReplayTransport({}))
    assert await call(restarted, "GET", PANTRY) == stock
    assert await call(restarted, "POST", CONFIRM, json=receipt) == received
    # 1 г за 1/3 коп. + 2 г за 2 коп. − 1 г = 2 г за 14/9 коп. (2, не 1).
    follow_up = change(stock["revision"], line(product="борошно", query="борошно", unit="g", acquired="2", used="1", cost=2))
    await call(restarted, "POST", CONFIRM, json=follow_up)
    remainder, = (await call(restarted, "GET", PANTRY))["entries"]
    assert remainder["id"] == row["id"]
    assert (remainder["quantity"], remainder["cost_cents"]) == ("2", 2)


async def test_pantry_ingress_and_live_switches(recipe_panel):
    api, panel, _ = await recipe_panel(ReplayTransport({}), settings=None)
    await call(panel, "GET", PANTRY, status=403)
    await configure(panel, recipe_pantry_enabled=True)
    current = await call(panel, "GET", PANTRY, headers={"X-Ingress-Path": "/ha/ingress/radar"})
    receipt = change(current["revision"], line(acquired="1"))
    async with panel.post(CONFIRM, json=receipt, headers={"Sec-Fetch-Site": "cross-site"}) as cross_site:
        assert cross_site.status == 403 and cross_site.headers["Cache-Control"] == "no-store"
    assert (await panel.post(CONFIRM, data="text")).status == 415
    async with ingress(api, proxied=False) as direct:
        assert (await direct.get(PANTRY)).status == 403
        assert (await direct.post(CONFIRM, json=receipt)).status == 403
    await configure(panel, recipe_pantry_enabled=False)
    await call(panel, "POST", CONFIRM, status=403, json=receipt)
    await configure(panel, recipe_pantry_enabled=True, recipes_enabled=False)
    await call(panel, "POST", CONFIRM, status=403, json=receipt)
    await configure(panel, recipes_enabled=True)
    assert await call(panel, "GET", PANTRY) == current


async def test_legacy_stock_migrates_in_place_with_exact_cost(recipe_panel, tmp_path):
    old = tmp_path / "migrations-before-lots"
    old.mkdir()
    for migration in sorted(MIGRATIONS.glob("*.sql")):
        if migration.name.endswith("_recipe_pantry_lots.sql"):
            break
        copyfile(migration, old / migration.name)
    api, panel, _ = await recipe_panel(ReplayTransport({}), migrations=old)
    await configure(panel, recipe_pantry_enabled=True)
    known, unknown = uuid4(), uuid4()
    async with api.app[DATABASE].acquire() as connection, connection.transaction():
        await connection.execute("""
            INSERT INTO recipe_pantry_stock VALUES ($1, 'часник', 'часник', 'clove', 8, 1, 8, 9),
                                                   ($2, 'сіль', 'сіль', 'g', 2, 1, NULL, NULL);
            """, known, unknown)
        await connection.execute("UPDATE recipe_pantry_revision SET revision = 1")
    await panel.close()
    await api.close()

    api, panel, _ = await recipe_panel(ReplayTransport({}))
    await configure(panel, recipe_pantry_lots_enabled=True)
    current = await call(panel, "GET", PANTRY)
    assert current["revision"] == 1
    assert [(row["id"], row["quantity"], row["cost_cents"], row["opened"], row["label_date"])
            for row in current["entries"]] == [
        (str(item), quantity, cost, "unknown", None) for item, quantity, cost in
        sorted([(known, "8", 1), (unknown, "2", None)])
    ]
    await panel.close()
    await api.close()
    _, panel, _ = await recipe_panel(ReplayTransport({}))
    assert await call(panel, "GET", PANTRY) == current
    # 8/9 коп. for 8 cloves leaves 4/9 коп. (rounds to 0), not 1/2 (rounds to 1).
    result = await call(panel, "POST", CONFIRM, json=lot_change(current, lot(lot_id=str(known), used="4", opened="opened")))
    assert (result["lines"][0]["after"], result["lines"][0]["cost_cents"]) == ("4", 0)


async def test_lot_movements_validate_and_replay_without_losing_other_lots(recipe_panel, clock):
    _, panel, _ = await recipe_panel(ReplayTransport({}))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True)
    initial = await call(panel, "GET", PANTRY)
    today = clock.today().isoformat()
    receipt = lot_change(initial, lot(acquired="9", cost=90),
                         lot(acquired="2", cost=40, label_date=today, date_kind="use_by", opened="closed"))
    preview = await call(panel, "POST", PREVIEW, json=receipt)
    assert await call(panel, "GET", PANTRY) == initial
    saved = await call(panel, "POST", CONFIRM, json=receipt)
    assert saved["lines"] == preview["lines"]
    dated, undated = (await call(panel, "GET", PANTRY))["entries"]
    assert (dated["quantity"], undated["quantity"]) == ("2", "9")
    current = await call(panel, "GET", PANTRY)
    consume = lot_change(current, lot(lot_id=undated["id"], used="3", opened="opened"))
    checked = await call(panel, "POST", PREVIEW, json=consume)
    assert checked["lines"][0]["label_date"] is None
    wins = await asyncio.gather(*(call(panel, "POST", CONFIRM, json=consume) for _ in range(2)))
    assert wins[0] == wins[1]
    assert (wins[0]["lines"][0]["after"], wins[0]["lines"][0]["cost_cents"]) == ("6", 60)
    conflict = await call(panel, "POST", CONFIRM, status=409, json=lot_change(current, lot(lot_id=dated["id"], used="1",
                                                                                         label_date=today, date_kind="use_by")))
    state = await call(panel, "GET", PANTRY)
    assert conflict["current"] == state
    for invalid in (lot(lot_id=undated["id"], used="7"), lot(lot_id=undated["id"], unit="g", used="1"),
                    lot(lot_id=undated["id"], label_date=today), lot(lot_id=undated["id"], date_kind="use_by"),
                    lot(lot_id=undated["id"], label_date="2026-02-30", date_kind="use_by")):
        await call(panel, "POST", CONFIRM, status=400, json=lot_change(state, lot(acquired="5"), invalid))
    assert await call(panel, "GET", PANTRY) == state
    await configure(panel, recipe_pantry_lots_enabled=False)
    total, = (await call(panel, "GET", PANTRY))["entries"]
    assert (total["quantity"], total["cost_cents"]) == ("8", 100)
    await configure(panel, recipe_pantry_lots_enabled=True)
    restored = await call(panel, "GET", PANTRY)
    assert restored["entries"] == state["entries"]
    assert [total["quantity"] for total in restored["totals"]] == ["8"]
    assert await call(panel, "POST", CONFIRM, json=receipt) == saved
    removed = await call(panel, "POST", CONFIRM, json=lot_change(restored, lot(lot_id=dated["id"], remove_lot=True)))
    assert (removed["lines"][0]["used"], removed["lines"][0]["after"]) == ("2", "0")
    await configure(panel, recipe_pantry_lots_enabled=False)
    total, = (await call(panel, "GET", PANTRY))["entries"]
    assert (total["id"], total["quantity"], total["cost_cents"]) == (undated["id"], "6", 60)
    assert "label_date" not in total


async def test_forecast_uses_lots_in_fefo_order_and_expires_at_local_midnight(recipe_panel, clock):
    transport = ReplayTransport({})
    _, panel, _ = await recipe_panel(transport)
    midnight = datetime.combine(clock.today() + timedelta(days=1), time(), KYIV)
    clock.advance(midnight - clock.now() - timedelta(seconds=2))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True)
    initial = await call(panel, "GET", PANTRY)
    day = clock.today()

    def flour(*, days=None, unit="g", date_kind="use_by", **movement):
        return lot(product="борошно", query="борошно", unit=unit, **movement,
                   label_date=None if days is None else (day + timedelta(days=days)).isoformat(),
                   date_kind=None if days is None else date_kind)

    async def receive(state, *lines):
        result = await call(panel, "POST", CONFIRM, json=lot_change(state, *lines))
        return [item["lot_id"] for item in result["lines"]]

    later, = await receive(initial, flour(acquired="600", days=1, cost=600))
    current = await call(panel, "GET", PANTRY)
    closed, opened, past, undated = await receive(
        current, flour(acquired="5", days=0, opened="closed", cost=10),
        flour(unit="kg", acquired="0.2", days=0, date_kind="best_before", opened="opened"),
        flour(acquired="100", days=-1, date_kind="best_before", cost=100),
        flour(acquired="10", opened="opened", cost=10))
    current = await call(panel, "GET", PANTRY)
    await cart(panel, mutation(0, "add", kind="need", query="борошно", quantity="150", unit="g"))
    request = {"include_cart": True}
    calculated = await call(panel, "POST", CALCULATE, json=request)
    group, = calculated["combined"]["groups"]
    allocated, = group["pantry_lots"]
    assert (allocated["id"], allocated["unit"], allocated["used"], allocated["leftover"], allocated["recommended"]) == (
        opened, "g", "150", "50", True)
    assert "unknown_home_cost" in calculated["combined"]["reasons"]
    assert datetime.fromisoformat(calculated["valid_until"]) == midnight
    assert await call(panel, "GET", PANTRY) == current
    await cart(panel, mutation(1, "add", kind="need", query="борошно", quantity="665", unit="g"))
    extended = await call(panel, "POST", CALCULATE, json=request)
    allocated = extended["combined"]["groups"][0]["pantry_lots"]
    assert [item["id"] for item in allocated] == [opened, closed, later, undated]
    assert (allocated[-1]["id"], allocated[-1]["recommended"], allocated[-1]["used"]) == (undated, False, "10")
    clock.advance(timedelta(seconds=3))
    await call(panel, "POST", CALCULATE, status=409, json=request | {"version": extended["version"]})
    refreshed = await call(panel, "POST", CALCULATE, json=request)
    assert [item["id"] for item in refreshed["combined"]["groups"][0]["pantry_lots"]] == [later, undated]
    assert past in {item["id"] for item in current["entries"] if item["date_status"] == "past"}
    assert current["revision"] == (await call(panel, "GET", PANTRY))["revision"]
    assert not transport.requests


async def test_lot_reminders_and_policy_changes_do_not_confirm_old_forms(recipe_panel, clock):
    api, panel, _ = await recipe_panel(ReplayTransport({}))
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True,
                    recipe_pantry_reminders_enabled=True, recipe_pantry_reminder_days=0)
    state = await call(panel, "GET", PANTRY)
    request = lot_change(state, *(lot(acquired="1", date_kind="use_by",
                                       label_date=(clock.today() + timedelta(days=days)).isoformat())
                                 for days in (0, 30, 31, -1)))
    await call(panel, "POST", CONFIRM, json=request)
    state = await call(panel, "GET", PANTRY, headers={"X-Ingress-Path": "/ha/ingress/radar"})
    assert [row["days_to_label"] for row in state["entries"] if row["reminder"]] == [0]
    draft = lot_change(state, lot(acquired="2"))
    await call(panel, "POST", PREVIEW, json=draft)
    await configure(panel, recipe_pantry_reminder_days=30)
    wide = await call(panel, "GET", PANTRY)
    assert [row["days_to_label"] for row in wide["entries"] if row["reminder"]] == [0, 30]
    defaults = await configure(panel, recipe_pantry_reminders_enabled=False)
    assert not any(row["reminder"] for row in (await call(panel, "GET", PANTRY))["entries"])
    for invalid in (-1, 31, True, 1.5):
        await call(panel, "POST", PREFERENCES, status=400,
                   json=patch(defaults["revision"], {"recipe_pantry_reminder_days": invalid}))
    disabled = await configure(panel, recipe_pantry_lots_enabled=False)
    await call(panel, "POST", CONFIRM, status=403, json=draft)
    reset = await call(panel, "POST", PREFERENCES, json=patch(disabled["revision"], {}, reset=True))
    for key, value in {"recipe_pantry_lots_enabled": False, "recipe_pantry_reminders_enabled": False,
                       "recipe_pantry_reminder_days": 3}.items():
        assert reset["effective"][key]["value"] == value
    await configure(panel, recipe_pantry_enabled=True, recipe_pantry_lots_enabled=True)
    await call(panel, "POST", CONFIRM, status=409, json=draft)
    current = await call(panel, "GET", PANTRY)
    assert current["revision"] == state["revision"]
    assert [(row["id"], row["quantity"]) for row in current["entries"]] == [(row["id"], "1") for row in state["entries"]]
    assert (await api.get(PANTRY)).status == 404
    for route in (PREVIEW, CONFIRM):
        assert (await api.post(route, json=draft)).status == 404
