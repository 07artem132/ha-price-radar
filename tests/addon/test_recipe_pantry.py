import asyncio
from datetime import timedelta
from uuid import uuid4

from price_radar.app.http import ReplayTransport
from price_radar.app.recipe_pantry import RecipePantry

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
