from datetime import timedelta
from io import BytesIO
from os import utime

import pytest
from PIL import Image

from price_radar.app.http import HttpResponse, ReplayTransport
from test_providers import replay_json
from test_silpo import LOCAL, catalog, catalog_ready, control, fixture, search_route
from test_store_discovery import CENTER, body, drive, open_ready

PRODUCT = "silpo:961183"
IMAGE = "https://images.silpo.ua/products/300x300/fffea958-ffcf-450f-bbca-1a143b084c31.png"
PATH = f"/api/image/{PRODUCT}"
NO_PHOTO = {"error": "Фото немає"}


def png(color):
    with BytesIO() as output:
        with Image.new("RGB", (900, 300), color) as image:
            image.save(output, "PNG")
        return HttpResponse(200, output.getvalue(), {"Content-Type": "image/png"})


@pytest.fixture
async def image_catalog(open_client, postgres_dsn, clock, tmp_path):
    row = {**fixture("product-other"), "branchId": LOCAL}
    no_photo = {**row, "externalProductId": 961184, "icon": None}
    other = {**row, "externalProductId": 961185, "icon": "other.png"}
    route = search_route(LOCAL, "гречка", 20)
    routes = {**catalog(), control(LOCAL): catalog_ready(LOCAL),
              route: replay_json(200, {"items": [row, no_photo, other]}), ("GET", IMAGE): png("red"),
              ("GET", "https://images.silpo.ua/products/300x300/other.png"): png("blue")}
    transport = ReplayTransport(routes)

    async def start(replay=transport):
        return await open_ready(open_client, postgres_dsn, replay, data_dir=tmp_path)

    client = await start()
    await drive(clock, body(client, "POST", "/api/settings", json={**CENTER, "chains": ["silpo"]}))
    await drive(clock, body(client, "GET", "/api/search?q=гречка&chain=silpo&limit=20"))
    return client, start, transport, routes


async def photo(client, path=PATH):
    async with client.get(path) as response:
        assert response.status == 200, await response.text()
        assert response.content_type == "image/jpeg"
        return await response.read()


async def test_photo_cache_only_for_relevant_products_and_reloads_after_30_days(image_catalog, clock):
    client, start, transport, routes = image_catalog
    assert await body(client, "GET", PATH, status=404) == NO_PHOTO
    assert ("GET", IMAGE) not in transport.requests  # Пошук не завантажує фото.
    watch = await body(client, "POST", "/api/watchlist", json={"product_key": PRODUCT})
    initial = await photo(client)
    with Image.open(BytesIO(initial)) as image:
        assert (image.format, image.size) == ("JPEG", (600, 200))
    clock.advance(timedelta(days=29))
    assert await photo(client) == initial
    await client.close()
    client = await start()
    assert await photo(client) == initial
    assert transport.requests.count(("GET", IMAGE)) == 1

    routes["GET", IMAGE] = png("blue")
    clock.advance(timedelta(days=1))
    assert await photo(client) != initial  # Нещодавній доступ не продовжує свіжість фото.
    assert transport.requests.count(("GET", IMAGE)) == 2

    async with client.delete(f"/api/watchlist/{watch['id']}") as response:
        assert response.status == 204
    assert await body(client, "GET", PATH, status=404) == NO_PHOTO
    assert transport.requests.count(("GET", IMAGE)) == 2


async def test_photo_cache_evicts_the_least_recently_accessed_file(image_catalog, clock, tmp_path):
    client, _, transport, _ = image_catalog
    for product in (PRODUCT, "silpo:961185"):
        await body(client, "POST", "/api/watchlist", json={"product_key": product})

    first = await photo(client)
    last_access = clock.now().timestamp() - 60
    cache = tmp_path / "images"
    older = cache / ("0" * 64 + ".jpg")
    with older.open("wb") as stream:
        stream.truncate(100 * 1024**2 - len(first))
    utime(older, (last_access, last_access))

    assert await drive(clock, photo(client, "/api/image/silpo:961185")) != first
    assert not older.exists()
    assert await photo(client) == first
    assert transport.requests.count(("GET", IMAGE)) == 1


async def test_missing_or_unavailable_photo_returns_not_found(image_catalog, clock):
    client, _, transport, routes = image_catalog
    await body(client, "POST", "/api/watchlist", json={"product_key": "silpo:961184"})
    assert await body(client, "GET", "/api/image/silpo:961184", status=404) == NO_PHOTO
    await body(client, "POST", "/api/watchlist", json={"product_key": PRODUCT})
    routes["GET", IMAGE] = HttpResponse(404, b"", {})
    assert await body(client, "GET", PATH, status=404) == NO_PHOTO
    routes["GET", IMAGE] = HttpResponse(200, b"not a photo", {"Content-Type": "image/png"})
    assert await drive(clock, body(client, "GET", PATH, status=404)) == NO_PHOTO
    assert transport.requests.count(("GET", IMAGE)) == 2
