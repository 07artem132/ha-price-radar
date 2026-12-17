from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

import pytest
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.http import HostPaused, HttpResponse, ReplayResponse
from price_radar.app.panel import create_panel
from price_radar.app.providers.base import Offer
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, HTTP, IMAGES, MATCHING
from test_media import png
from test_price_collection import Catalogue, METRO, OTHER, request, wait_for_scan
from test_product_panel import PREFIX, products, ready
from test_providers import replay_json
from test_store_discovery import drive

CDN = "https://img1.zakaz.ua"
SOURCE = CDN + "/test-product.png"
ROUTE = "GET", SOURCE
PHOTO = "/products/photo/"


@pytest.fixture
async def photo_panel(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    catalog.responses[ROUTE] = png("red")
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, city_override="Київ", store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    database = api.app[DATABASE]
    base = Offer("metro", METRO, "store", "local", "Тестовий товар", Decimal("12.34"),
                 "https://example.invalid/synthetic", "in_stock", clock.now(), image=SOURCE)
    for offer in (base, replace(base, product_id="no-photo", image=None),
                  replace(base, product_id="untrusted", image="https://img1.zakaz.ua.example.invalid/photo.jpg"),
                  replace(base, product_id="other-store", store_id=OTHER)):
        await database.record_observation(offer, clock.now())
    accounts = api.app[ACCOUNTS]
    app = create_panel(LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path),
                       accounts, database, allowed_peer="127.0.0.1", discovery=api.app[DISCOVERY],
                       matching=api.app[MATCHING], clock=clock, images=api.app[IMAGES])
    async with TestClient(TestServer(app)) as panel:
        yield api, panel, catalog


async def photo(panel, path, *, method="GET", status=404, headers=PREFIX, **kwargs):
    if method == "POST" and not kwargs:
        kwargs["json"] = {}
    async with panel.request(method, path, headers=headers, allow_redirects=False, **kwargs) as response:
        body = await response.read()
        assert response.status == status, body
        assert response.headers["Cache-Control"] == "no-store"
        if status == 200:
            assert response.content_type == "image/jpeg"
        return body


async def photo_path(panel):
    offer = next(row for row in (await products(panel))["offers"] if row["product_key"] == "metro:local")
    return PHOTO + offer["photo_token"]


async def test_product_thumbnails_are_cache_only_and_grants_follow_live_scope(photo_panel, clock):
    api, panel, catalog = photo_panel
    baseline = list(catalog.transport.requests)
    data = await products(panel)
    rows = {row["product_key"]: row for row in data["offers"]}
    assert set(rows) == {"metro:local", "metro:no-photo", "metro:untrusted"}
    assert all("_has_photo" not in row and "image" not in row for row in rows.values())
    assert all("photo_token" not in rows[key] for key in ("metro:no-photo", "metro:untrusted"))
    path = PHOTO + rows["metro:local"]["photo_token"]
    await photo(panel, path)
    await photo(panel, PHOTO + "metro:other-store", method="POST")
    await photo(panel, path[:-1] + ("a" if path[-1] != "a" else "b"), method="POST")
    await photo(panel, path, method="POST", status=403, headers={**PREFIX, "Sec-Fetch-Site": "cross-site"})
    await photo(panel, path, method="POST", status=415, data="{}")
    await photo(panel, path, method="POST", status=400, json={"url": SOURCE})
    async with api.get(path) as response:
        assert response.status == 404
    assert catalog.transport.requests == baseline

    jpeg = await photo(panel, path, method="POST", status=200)
    with Image.open(BytesIO(jpeg)) as image:
        image.load()
        assert image.format == "JPEG"
        assert image.size == (600, 200)
        red, green, blue = image.getpixel((0, 0))
        assert red >= 250 and green <= 5 and blue <= 5
    assert await photo(panel, path, status=200) == jpeg
    assert await photo(panel, path, method="POST", status=200) == jpeg
    assert catalog.transport.requests == [*baseline, ROUTE]
    assert "Cookie" not in catalog.transport.request_headers[-1]

    async def toggle(value):
        policy = (await request(api, "GET", "/api/settings"))["policy"]
        await request(api, "POST", "/api/settings", json={"policy": {
            "schema_version": policy["schema_version"], "revision": policy["revision"],
            "values": {"products_enabled": value},
        }})

    await toggle(False)
    await photo(panel, path)
    await photo(panel, path, method="POST")
    await toggle(True)
    await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
    await photo(panel, path)
    await photo(panel, path, method="POST")
    assert catalog.transport.requests.count(ROUTE) == 1


async def test_public_search_only_sku_photo_and_expiry(photo_panel, clock):
    _, panel, catalog = photo_panel
    key = "metro:" + catalog.ean
    catalog.responses[catalog.search_route(METRO)] = replay_json(200, {"results": [
        {**catalog.product, "price": 1234, "img": {"s350x350": SOURCE}, "in_stock": False},
    ]})
    async with await drive(clock, panel.post("/products/search", headers=PREFIX, json={"query": "гречка"})) as result:
        assert result.status == 200, await result.text()
        offer, = (await result.json())["offers"]
    assert offer["product_key"] == key and offer["stock"] == "out_of_stock"
    assert SOURCE not in str(offer) and "_has_photo" not in offer
    assert all(row["product_key"] != key for row in (await products(panel))["offers"])
    path = PHOTO + offer["photo_token"]
    await photo(panel, path)
    assert ROUTE not in catalog.transport.requests
    await photo(panel, path, method="POST", status=200)
    clock.advance(timedelta(hours=1))
    await photo(panel, path)
    await photo(panel, path, method="POST")
    assert catalog.transport.requests.count(ROUTE) == 1


def huge_image():
    with Image.new("1", (8192, 2049)) as image, BytesIO() as output:
        image.save(output, "PNG")
        return HttpResponse(200, output.getvalue(), {"Content-Type": "image/png"})


@pytest.mark.parametrize("response", (
    HttpResponse(302, b"", {"Location": CDN + "/redirect.png"}),
    HttpResponse(200, b"<html>test</html>", {"Content-Type": "text/html"}),
    HttpResponse(200, b"<svg xmlns='http://www.w3.org/2000/svg'/>", {"Content-Type": "image/svg+xml"}),
    HttpResponse(200, b"<html>test</html>", {"Content-Type": "image/png"}),
    HttpResponse(503, b"", {}),
    TimeoutError(),
), ids=("redirect", "html", "svg", "mislabeled", "upstream-error", "timeout"))
async def test_invalid_product_photo_never_redirects_retries_or_populates_cache(photo_panel, response):
    _, panel, catalog = photo_panel
    catalog.responses[ROUTE] = response
    path = await photo_path(panel)
    await photo(panel, path, method="POST")
    await photo(panel, path)
    assert catalog.transport.requests.count(ROUTE) == 1
    assert (await photo_path(panel)) == path


async def test_product_photo_bounds_network_bytes_and_decoded_pixels(photo_panel, clock):
    _, panel, catalog = photo_panel
    chunk = b"x" * (1024 * 1024)
    catalog.responses[ROUTE] = ReplayResponse(200, {"Content-Type": "image/png"}, (chunk,) * 7)
    path = await photo_path(panel)
    await photo(panel, path, method="POST")
    assert 0 < catalog.transport.response_bytes_read[-1] < 7 * len(chunk)
    catalog.responses[ROUTE] = huge_image()
    clock.advance(timedelta(seconds=1))
    await photo(panel, path, method="POST")
    await photo(panel, path)
    assert catalog.transport.requests.count(ROUTE) == 2


async def test_grant_cannot_fetch_untrusted_replacement_metadata(photo_panel, clock):
    api, panel, catalog = photo_panel
    path = await photo_path(panel)
    await api.app[DATABASE].remember_products([
        Offer("metro", METRO, "store", "local", "Тестовий товар", Decimal("12.34"),
              "https://example.invalid/synthetic", "in_stock", clock.now(),
              image="https://example.invalid/new-photo.png"),
    ])
    baseline = list(catalog.transport.requests)
    await photo(panel, path, method="POST")
    assert catalog.transport.requests == baseline


async def test_product_photo_uses_shared_host_pause(photo_panel):
    api, panel, catalog = photo_panel
    catalog.responses[ROUTE] = HttpResponse(429, b"", {})
    path = await photo_path(panel)
    await photo(panel, path, method="POST")
    with pytest.raises(HostPaused):
        await api.app[HTTP].request("GET", CDN + "/another-route")
    await photo(panel, path, method="POST")
    await photo(panel, path)
    assert catalog.transport.requests.count(ROUTE) == 1
