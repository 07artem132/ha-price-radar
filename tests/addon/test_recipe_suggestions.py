from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import asyncpg

from price_radar.app.http import ReplayTransport
from price_radar.app.payloads import offer_payload
from price_radar.app.providers.base import Offer
from price_radar.app.recipe_suggestions import SeasonalSnapshot
from price_radar.app.server import DATABASE

import test_atb as atb
from test_recipe_import import CONFIRM, IMPORT, ROBOTS, URL, page, selection, settings
from test_recipe_pantry import configure
from test_recipe_search import NOT_FOUND, finish, recipe_panel
from test_store_discovery import CENTER, body, drive

PUBLIC = "/api/recipes/suggestions"
PANEL = "/recipes/suggestions"


def product(clock, product_id, title, *, expiry=None, price=50):
    return Offer("atb", "1262", "store", product_id, title, Decimal(price),
                 f"https://www.atbmarket.com/product/{product_id}", "in_stock", clock.now(),
                 size_value=Decimal(title.split()[-2]), size_unit="g",
                 sale_kind="packaged", promotion_ends_at=expiry)


async def publish(db, clock, rows):
    deals = []
    for offer, verdict in rows:
        await db.record_observation(offer, clock.now())
        watch = await db.add_product_watch(offer.product_key, clock.now())
        deals.append({"id": offer.product_key, "watch_id": watch["id"], "offer": offer_payload(offer),
                      "evaluation": {"verdict": verdict, "score": 80}})
    await db.finish_scan(clock.now(), deals, {}, {}, scanned=["atb"], enabled=["atb"])


async def save(panel, clock, url):
    preview = await finish(clock, panel.post(IMPORT, json={"url": url}))
    assert preview.status == 200, await preview.text()
    return await body(panel, "POST", CONFIRM, status=201, json=selection(await preview.json()))


async def test_local_suggestions_rank_only_complete_selected_deals(recipe_panel, clock):
    _, _, routes, _ = atb.replay(clock)
    dishes = ["300 г борошна", "300 г борошна", "300 г борошна", "500 г цукру",
              ("300 г борошна", "1 кг картоплі"), ("150 г борошна", "300 г рис")]
    urls = [URL.replace("id=42", f"id={42 + index}") for index in range(len(dishes))]
    routes.update({ROBOTS: NOT_FOUND, **{("GET", url): page(dish, canonical=url) for url, dish in zip(urls, dishes)}})
    replay = ReplayTransport(routes)
    seasonal = []
    api, panel, browser = await recipe_panel(replay, settings=settings, seasonal=lambda: seasonal[0] if seasonal else None)
    empty = await body(api, "GET", PUBLIC)
    assert empty["suggestions"] == [] and "Збережіть рецепт" in empty["reason"]
    for query in ("servings=0", "servings=25", "servings=1.0", "servings=+1", "limit=11", "limit=1&limit=2",
                  "summary=true&limit=1", "seasonal=true"):
        assert (await api.get(f"{PUBLIC}?{query}")).status == 400
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    saved = [await save(panel, clock, url) for url in urls]
    await configure(panel, recipe_suggestion_count=10)
    expiry = clock.now() + timedelta(minutes=3)
    flour = product(clock, "97606", "Борошно 500 г", expiry=expiry)
    fake = product(clock, "97607", "Цукор 500 г", price=1)
    rice = product(clock, "97608", "Рис 500 г", expiry=expiry, price=25)
    mixed_flour = product(clock, "97609", "Борошно 200 г", price=25)
    db = api.app[DATABASE]
    await publish(db, clock, [(flour, "great"), (fake, "fake"), (rice, "good")])
    # The more expensive alternative isn't selected, regardless of its seasonal result.
    alternative = product(clock, "97610", "Борошно 500 г", price=60)
    await db.record_observation(alternative, clock.now())
    seasonal.append(SeasonalSnapshot(expiry, frozenset({(alternative.product_key, "store", "1262"),
                                                        (flour.product_key, "chain", "*")})))
    requests = replay.requests[:]
    response = await body(api, "GET", f"{PUBLIC}?servings=4&limit=2")
    ordered = [row["source_url"] for row in sorted(saved[:3], key=lambda row: row["id"])]
    assert [row["source"]["url"] for row in response["suggestions"]] == ordered[:2], response
    assert response["truncated"] and response["reason"] is None
    row = response["suggestions"][0]
    assert row["title"] == saved[0]["title"]
    assert (row["checkout_uah"], row["used_uah"], row["checkout_per_serving_uah"], row["used_per_serving_uah"]) == (50, 30, 12.5, 7.5)
    assert row["deals"] == [{"ingredient": "борошно", "verdict": "great"}]
    result = await body(panel, "GET", f"{PANEL}?servings=4&seasonal=true")
    assert result["seasonal_available"] and result["suggestions"] == []
    assert set(result["badges"]) == {row["id"] for row in (*saved[:3], saved[-1])}
    seasonal[0] = SeasonalSnapshot(expiry, frozenset({(rice.product_key, "store", "1262")}))
    result = await body(panel, "GET", f"{PANEL}?servings=4&seasonal=true")
    assert [(row["source"]["url"], row["seasonal"]) for row in result["suggestions"]] == [(urls[-1], ["рис"])]
    summary = await body(api, "GET", f"{PUBLIC}?summary=true")
    assert summary == {"minimum_uah": 12.5, "expires_at": expiry.isoformat()}

    await publish(db, clock, [(flour, "great"), (fake, "fake"), (rice, "good"), (mixed_flour, "great")])
    result = await body(api, "GET", f"{PUBLIC}?servings=4&limit=10")
    assert result["suggestions"][0]["checkout_uah"] == 50
    assert result["suggestions"][0]["source"]["url"] == urls[-1]
    assert [row["source"]["url"] for row in result["suggestions"][1:]] == ordered
    await configure(panel, recipe_pantry_enabled=True, recipe_have_by_default=["борошно", "рис"])
    result = await body(api, "GET", PUBLIC)
    assert result["suggestions"] == [] and "підтвердженою вигодою" in result["reason"]
    await configure(panel, recipe_have_by_default=[])
    clock.advance(timedelta(minutes=3))
    await db.record_observation(replace(mixed_flour, stock="out_of_stock", seen_at=clock.now()), clock.now())
    assert await body(api, "GET", f"{PUBLIC}?summary=true") == {"minimum_uah": None, "expires_at": None}
    assert replay.requests == requests and not browser.requests


async def test_local_suggestions_utf8_budget_keeps_complete_prefix(recipe_panel, clock):
    _, _, routes, _ = atb.replay(clock)
    names = [prefix + ("умовний" * 11) for prefix in "абвгдеєжз"]
    ingredients = tuple(f"100 г {name}" for name in names)
    urls = [URL.replace("id=42", f"id={100 + index}") for index in range(10)]
    routes.update({ROBOTS: NOT_FOUND, **{("GET", url): page(ingredients, canonical=url) for url in urls}})
    replay = ReplayTransport(routes)
    api, panel, _ = await recipe_panel(replay, settings=settings)
    await drive(clock, body(api, "POST", "/api/settings", json={**CENTER, "chains": ["atb"],
                                                               "store_overrides": {"atb": "1262"}}))
    await configure(panel, recipe_suggestion_count=10)
    for url in urls:
        await save(panel, clock, url)
    await publish(api.app[DATABASE], clock, [(replace(product(clock, str(87000 + i), f"{name} 500 г"),
                                                     stock_qty=Decimal(1)), "good")
                                             for i, name in enumerate(names)])
    requests = replay.requests[:]
    async with api.get(f"{PUBLIC}?servings=4&limit=10") as response:
        assert response.status == 200
        content = await response.read()
        payload = await response.json()
    assert len(content) <= 16 * 1024
    rows = payload["suggestions"]
    assert payload["truncated"] and 1 <= len(rows) < 10, payload
    panel_rows = (await body(panel, "GET", f"{PANEL}?servings=4&limit=10"))["suggestions"]
    assert len(panel_rows) == 10
    assert rows == panel_rows[:len(rows)] and all(len(row["deals"]) == len(names) for row in rows)
    assert all(row["source"]["url"] in urls for row in rows)
    assert b"not-delivered" not in content and replay.requests == requests


async def test_local_suggestions_two_second_budget_and_disabled_policy(open_client, postgres_dsn, schema, tmp_path):
    replay = ReplayTransport({})
    current = settings()
    api = await open_client(postgres_dsn, transport=replay, data_dir=tmp_path, scan_times=("01:00",),
                            recipe_settings=lambda: current)
    await api.app[DATABASE].wait_ready()
    pending = await asyncpg.connect(postgres_dsn, server_settings={"search_path": schema})
    try:
        async with pending.transaction():
            await pending.execute("LOCK TABLE recipes IN ACCESS EXCLUSIVE MODE")
            result = await body(api, "GET", PUBLIC)
            assert result["suggestions"] == [] and "підбір не завершено" in result["reason"]
    finally:
        await pending.close()
    assert not replay.requests
    assert (await body(api, "GET", "/health"))["recipes_enabled"] is True
    current = settings(enabled=False)
    assert (await body(api, "GET", "/health"))["recipes_enabled"] is False
    assert (await api.get(PUBLIC)).status == 403
    assert await body(api, "GET", f"{PUBLIC}?summary=true") == {"minimum_uah": None, "expires_at": None}
