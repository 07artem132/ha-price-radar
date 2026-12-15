from price_radar.app.http import ReplayTransport
from test_price_collection import request
from test_store_discovery import open_ready


async def test_shopping_merges_sources_and_keeps_dismissal_until_todo_cycles(open_client, postgres_dsn):
    client = await open_ready(open_client, postgres_dsn, ReplayTransport({}))

    async def sync(*items):
        await request(client, "POST", "/api/shopping", json={"items": list(items)}, status=204)

    async def watches():
        return {watch["title"]: watch for watch in await request(client, "GET", "/api/watchlist")}

    async def manual(query):
        return await request(client, "POST", "/api/watchlist", json={"kind": "need", "query": query})

    buckwheat = {"summary": "  ГРЕЧКА   2 ШТ "}
    milk = {"summary": "Молоко 2,5% 1,5 л", "description": None}
    pickup = {"summary": "Гречка Ситий двір 1 кг × 2 — Сільпо, 109.80 ₴",
              "description": "Замовлення\nprice_radar:plan:abc123"}
    await sync(buckwheat, {"summary": "гречка x3"}, milk, pickup, {"summary": "2 кг"})
    found = await watches()
    assert set(found) == {"гречка", "молоко 2,5%"}
    watch = found["гречка"]
    assert (watch["kind"], watch["sources"]) == ("need", ["todo"])
    watch_id = watch["id"]
    merged = await manual(" гречка ")
    assert (merged["id"], merged["sources"]) == (watch_id, ["manual", "todo"])

    await request(client, "POST", "/api/shopping", json={"items": [milk, {"summary": 2}]}, status=400)
    assert await watches() == {**found, "гречка": {**watch, "sources": ["manual", "todo"]}}

    await sync(pickup)
    assert {title: row["sources"] for title, row in (await watches()).items()} == {"гречка": ["manual"]}
    await sync(buckwheat)
    path = f"/api/watchlist/{watch_id}"
    await request(client, "DELETE", path, status=204)
    await sync({"summary": "гречка x4"})
    assert await watches() == {}

    await sync()
    assert await watches() == {}
    await sync(buckwheat)
    returned = (await watches())["гречка"]
    assert (returned["id"], returned["sources"]) == (watch_id, ["todo"])

    await request(client, "DELETE", path, status=204)
    await sync(buckwheat)
    returned = await manual("ГРЕЧКА")
    assert (returned["id"], returned["sources"]) == (watch_id, ["manual"])
    await sync(buckwheat)
    assert (await watches())["гречка"]["sources"] == ["manual", "todo"]

    other = await manual("Сир")
    await request(client, "DELETE", f"/api/watchlist/{other['id']}", status=204)
    await sync(buckwheat, {"summary": "сир"})
    assert set(await watches()) == {"гречка"}
