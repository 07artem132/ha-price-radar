import asyncio
from datetime import timedelta

from price_radar.app.http import HttpResponse, ReplayTransport

from test_store_discovery import body, open_ready

UUID = "01234567-89ab-cdef-0123-456789abcdef"
PUBLIC = f"https://check.checkbox.ua/{UUID}"
REMOTE = "GET", f"https://api.checkbox.ua/api/v1/receipts/{UUID}/text"


def receipt(day, number, *lines):
    return "\n".join(("Тестовий магазин", f"ФН ПРРО 1234567890", f"ЧЕК №{number}",
                      day.strftime("%d.%m.%Y"), *lines, "СУМА"))


async def test_receipts_learn_once_and_never_reopen_dismissed_need(open_client, postgres_dsn, clock):
    today = clock.today()
    first = receipt(today - timedelta(days=14), 1, "Кефір Яготинський 900г 72.00 А",
                    "Кефір Яготинський 900г 72.00 А", "Сир 200г 68.00 А", "Груша 40.00 А")
    second = receipt(today, 2, "Кефір Яготинський 950г 84.00 А", "Сир 250г 80.00 А")
    transport = ReplayTransport({REMOTE: HttpResponse(200, second.encode(), {"Content-Type": "text/plain"})})
    client = await open_ready(open_client, postgres_dsn, transport)
    removed = await body(client, "POST", "/api/watchlist", json={"kind": "need", "query": "сир"})
    assert (await client.delete(f"/api/watchlist/{removed['id']}")).status == 204

    imported, duplicate = sorted(await asyncio.gather(*(
        body(client, "POST", "/api/receipts", json={"text": first}) for _ in range(2)
    )), key=lambda result: result["duplicate"])
    assert [imported["duplicate"], duplicate["duplicate"]] == [False, True]
    assert imported["id"] == duplicate["id"] == "fiscal:1234567890:1"
    assert await body(client, "GET", "/api/watchlist") == []
    same_number = first.replace("72.00", "73.00")
    assert (await body(client, "POST", "/api/receipts", json={"text": same_number}))["duplicate"]

    remote = await body(client, "POST", "/api/receipts", json={"url": PUBLIC})
    assert remote["items"][0] == {"title": "Кефір Яготинський 950г", "qty": 1, "price": 84, "total": 84}
    assert transport.requests == [REMOTE]
    learned, = await body(client, "GET", "/api/watchlist")
    assert (learned["title"], learned["sources"]) == ("Кефір Яготинський", ["receipt"])
    assert learned["purchase"] == {"count": 3, "average_interval_days": 14, "days_since_last": 0,
                                    "average_price": 76}

    restored = await body(client, "POST", "/api/watchlist", json={"kind": "need", "query": "сир"})
    assert restored["id"] == removed["id"]
    watch = {row["id"]: row for row in await body(client, "GET", "/api/watchlist")}[restored["id"]]
    assert watch["sources"] == ["manual"]
    assert watch["purchase"] == {"count": 2, "average_interval_days": 14, "days_since_last": 0,
                                 "average_price": 74}


async def test_receipt_hash_and_invalid_urls_do_not_lose_purchases(open_client, postgres_dsn, clock):
    transport = ReplayTransport({REMOTE: HttpResponse(404, b"", {})})
    client = await open_ready(open_client, postgres_dsn, transport)
    today = clock.today()
    text = "Сир 200г 68.00 А\nСУМА"
    first = await body(client, "POST", "/api/receipts", json={"text": text})
    same = await body(client, "POST", "/api/receipts", json={"text": f"\n  {text.replace(' ', '  ')}  \n"})
    assert first["id"].startswith("sha256:") and same["id"] == first["id"] and same["duplicate"]
    old = receipt(today - timedelta(days=91), 3, "Сир 200г 68.00 А")
    await body(client, "POST", "/api/receipts", json={"text": old})
    assert await body(client, "GET", "/api/watchlist") == []
    for invalid in ({"text": "СУМА"}, {"url": "https://cabinet.tax.gov.ua/ws/api_public/rro/chkAllWeb"},
                    {"text": text, "url": PUBLIC}, {"url": PUBLIC.replace(".ua", ".ua.example.org")}):
        assert (await client.post("/api/receipts", json=invalid)).status == 400
    assert (await client.post("/api/receipts", json={"url": PUBLIC})).status == 502
    assert transport.requests == [REMOTE]
