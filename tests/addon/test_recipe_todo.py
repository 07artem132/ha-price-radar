from uuid import uuid4

from price_radar.app.http import ReplayTransport
from price_radar.app.needs import NeedQuery

import test_atb as atb
from test_providers import replay_json
from test_recipe_calculation import CALCULATE
from test_recipe_import import PAGE, ROBOTS, page, settings
from test_recipe_inputs import card, listing
from test_recipe_plans import basket_setup, import_recipe, recipe_panel, save
from test_recipe_search import NOT_FOUND
from test_store_discovery import CENTER, body, drive

COMMANDS = "/recipes/commands"
CLAIM = "/api/recipes/commands/claim"


async def advertise(api, clock, *, status="ready"):
    request = {"session": str(uuid4()), "targets": {
        kind: {"revision": str(uuid4()), "name": "Мій список", "status": status}
        for kind in ("shopping", "pickup")}}
    assert await drive(clock, body(api, "POST", CLAIM, json=request)) == {"command": None}
    return request


async def test_pickup_previews_exact_eight_and_never_queues_without_confirmation(recipe_panel, clock):
    api, panel, replay, _, _, data = await basket_setup(recipe_panel, clock, connected=False)
    saved = await save(panel, data)
    preview_request = {"kind": "pickup", "plan_id": saved["plan_id"]}
    assert (await api.post(COMMANDS + "/preview", json=preview_request)).status == 404
    assert (await panel.post(COMMANDS + "/preview", json=preview_request,
                             headers={"Sec-Fetch-Site": "cross-site"})).status == 403
    assert (await panel.post(COMMANDS + "/preview", json={**preview_request, "entity_id": "todo.other"})).status == 400
    unavailable = await body(panel, "POST", COMMANDS + "/preview", status=503, json=preview_request)
    assert unavailable["error"] == "recipient_unavailable"
    target = await advertise(api, clock)
    preview = await body(panel, "POST", COMMANDS + "/preview", json=preview_request)
    assert preview["destination"]["name"] == "Мій список"
    row, = preview["rows"]
    assert row["summary"].startswith("Яйце куряче × 8 шт. — ") and row["summary"].endswith(", 56.00 ₴")
    assert row["description"] == f"price_radar:plan:{saved['plan_id']}"
    assert await drive(clock, body(api, "POST", CLAIM, json=target)) == {"command": None}
    target["targets"]["pickup"]["revision"] = str(uuid4())
    assert await drive(clock, body(api, "POST", CLAIM, json=target)) == {"command": None}
    rejected = await body(panel, "POST", COMMANDS + "/confirm", status=409, json={
        "preview_id": preview["preview_id"], "selected": [row["id"]]})
    assert rejected["error"] == "target_changed"
    preview = await body(panel, "POST", COMMANDS + "/preview", json=preview_request)
    confirmation = await body(panel, "POST", COMMANDS + "/confirm", status=201, json={
        "preview_id": preview["preview_id"], "selected": [row["id"]]})
    result = await body(api, "POST", CLAIM, json=target)
    assert result["command"]["rows"] == [row]
    assert result["command"]["id"] == confirmation["id"]
    assert not replay.calls


async def test_todo_preview_never_accepts_incompatible_destination(recipe_panel, clock):
    api, panel, _, _, _, data = await basket_setup(recipe_panel, clock, connected=False)
    await advertise(api, clock, status="unsupported_platform")
    destinations = await body(panel, "GET", COMMANDS)
    assert destinations["shopping"]["status"] == destinations["pickup"]["status"] == "unsupported_platform"
    preview_request = {"kind": "shopping", **data}
    rejected = await body(panel, "POST", COMMANDS + "/preview", status=409, json=preview_request)
    assert rejected["destination"]["status"] == "unsupported_platform"
    assert "preview_id" not in rejected


async def test_shopping_selects_unpriced_text_without_package_size_or_home_ingredients(recipe_panel, clock):
    _, _, routes, stock = atb.replay(clock)
    routes.update({ROBOTS: NOT_FOUND, PAGE: page(["2 ст. л. борошна", "перець", "50 г цукру"]),
                   ("GET", atb.search_url("борошно")): listing(card("97606", "Борошно 500 г", 50)),
                   ("GET", atb.search_url("перець")): listing(),
                   ("GET", atb.search_url("цукру")): listing(),
                   ("GET", stock): replay_json(200, [{"id": 1262}])})
    api, panel, _ = await recipe_panel(ReplayTransport(routes), settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    dish = await import_recipe(panel, clock)
    sugar = next(row["id"] for row in dish["ingredients"] if "цукру" in row["raw"])
    calculation = await drive(clock, body(panel, "POST", CALCULATE, json={
        "recipes": [{"id": dish["id"], "servings": 4, "have": [sugar]}]}))
    target = await advertise(api, clock)
    preview = await body(panel, "POST", COMMANDS + "/preview", json={
        "kind": "shopping", "version": calculation["version"]})
    flour, pepper = sorted(preview["rows"], key=lambda row: row["summary"])
    assert flour["summary"] == "борошно 18 г" and "2 ст. л. борошна" in flour["description"]
    query = NeedQuery.from_todo(flour["summary"])
    assert query.title == "борошно" and query.matches("Борошно 500 г")
    assert pepper["summary"] == "перець" and preview["optional"] == [pepper["id"]]
    await body(panel, "POST", COMMANDS + "/confirm", status=201, json={
        "preview_id": preview["preview_id"], "selected": [flour["id"], pepper["id"]]})
    claimed = await body(api, "POST", CLAIM, json=target)
    assert claimed["command"]["rows"] == preview["rows"]
