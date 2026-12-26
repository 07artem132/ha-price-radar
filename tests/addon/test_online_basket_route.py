from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

from aiohttp.test_utils import TestClient, TestServer

from price_radar.app.accounts.browser_login import LoginManager
from price_radar.app.browser import BrowserEngine
from price_radar.app.online.checkout import BASKET_PATH
from price_radar.app.panel import create_panel
from price_radar.app.providers.base import Offer
from price_radar.app.server import ACCOUNTS, DATABASE, DISCOVERY, MATCHING

from test_local_cart import cart, mutation
from test_online_service import PROM, _budget, _online, _response, _target
from test_price_collection import Catalogue, METRO, OTHER, wait_for_scan
from test_product_panel import PREFIX, ready
from test_store_discovery import drive


def _panel(api, clock, tmp_path, service):
    accounts = api.app[ACCOUNTS]
    return TestClient(TestServer(create_panel(LoginManager(BrowserEngine(tmp_path, api.session), accounts, clock, tmp_path),
                    accounts, api.app[DATABASE], allowed_peer="127.0.0.1", discovery=api.app[DISCOVERY], clock=clock,
                    matching=api.app[MATCHING], online_service=service)))


async def _basket(panel, *, status=200, **request):
    async with panel.post(BASKET_PATH, headers=PREFIX, json={"checkout": None, "receive_by": None, **request}) as response:
        assert response.status == status, await response.text()
        assert response.headers["Cache-Control"] == "no-store"
        return await response.json()


def _mode(data, mode):
    return next(row for row in data["comparison"]["modes"] if row["mode"] == mode)


async def test_selected_branch_cart_revision_and_explicit_packaging(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    service, replay = _online(api, clock, {})
    now = clock.now()
    expires = now + timedelta(minutes=20)
    db = api.app[DATABASE]
    local = Offer("metro", METRO, "store", "basket-route", "пшеничне борошно 500 г", Decimal("20.50"),
                  "https://example.invalid/product", "in_stock", now, stock_qty=Decimal(4), sale_kind="packaged",
                  size_value=500, size_unit="g", promotion_ends_at=expires)
    await db.record_observation(local, now)
    await db.record_observation(replace(local, store_id=OTHER, price=Decimal("1.00")), now)
    ref = {"chain": local.chain, "store_id": METRO, "product_key": local.product_key}
    async with _panel(api, clock, tmp_path, service) as panel:
        assert not _mode(await _basket(panel, cart_revision=0), "local")["best"]
        draft = await cart(panel, mutation(0, "add", kind="need", query="пшеничне борошно", quantity="750", unit="g"))
        item = draft["lines"][0]["id"]
        assert await _basket(panel, status=409, cart_revision=0) == {"error": "stale_cart_revision"}
        unresolved = await _basket(panel, cart_revision=1)
        assert _mode(unresolved, "local")["missing"] == [{"item_id": item, "quantity": "0.75", "unit": "kg"}]
        body = {"cart_revision": 1, "matches": [{"item_id": item, "product": ref}]}
        explicit = await _basket(panel, **body, receive_by=(now + timedelta(minutes=1)).isoformat())
        assert explicit["valid_until"] == expires.isoformat()
        result = _mode(explicit, "local")
        assert result["best"] is None
        alternative, = result["alternatives"]
        assert alternative["total_cents"] == 4100
        assert Decimal(alternative["excess"][0]["quantity"]) == Decimal("0.250")
        assert alternative["orders"][0]["key"]["order_id"] == METRO
        card = await _basket(panel, product=ref, quantity="2")
        assert card["items"] == {"product": local.title}
        assert _mode(card, "local")["best"]["total_cents"] == 4100
        await drive(clock, catalog.settings(api, store_overrides={"metro": OTHER}))
        assert await _basket(panel, status=409, product=ref, quantity="2") == {"error": "selection_changed"}
        assert await cart(panel) == draft
    assert not replay.requests


async def test_online_quote_and_manual_delivery_bind_real_prom_observation(open_client, postgres_dsn, clock, tmp_path):
    catalog = Catalogue()
    api = await open_client(postgres_dsn, transport=catalog.transport, scan_times=("01:00",), data_dir=tmp_path)
    await ready(api)
    await drive(clock, catalog.settings(api, store_overrides={"metro": METRO}))
    await wait_for_scan(api, timeout=15)
    service, replay = _online(api, clock, {("GET", PROM): _response("prom/retail-and-wholesale.html")})
    await service.save_selection({"revision": 0, "targets": [_target("prom", PROM, kind="listing", zone="ukraine")]})
    job, = await service.jobs(clock.today() - timedelta(days=1))
    assert (await service.run(job, budget=_budget))["status"] == "observed"
    listing, = (await service.read(source="prom"))["offers"]
    now = clock.now()
    ends = (now + timedelta(hours=1)).isoformat()
    arrives = (now + timedelta(hours=2)).isoformat()
    from_db = Offer("metro", METRO, "store", "basket-tea", listing["title"], Decimal("400.00"),
                    "https://example.invalid/tea", "in_stock", now, stock_qty=Decimal(14), sale_kind="packaged")
    await api.app[DATABASE].record_observation(from_db, now)
    ref = {"chain": from_db.chain, "store_id": METRO, "product_key": from_db.product_key}
    context = {"destination": "Київ", "method": "branch", "payment": "cod"}
    body = {"product": ref, "quantity": "14", "checkout": context, "receive_by": arrives}
    decision = {"item_id": "product", "product_key": listing["product_key"], "observed_at": listing["observed_at"]}
    async with _panel(api, clock, tmp_path, service) as panel:
        # Однакова назва між продавцями не доводить тотожність; однієї прив'язки без залишку теж мало.
        assert not (await _basket(panel, **body))["checkout_quotes"]
        assert not (await _basket(panel, **body, online_matches=[decision]))["checkout_quotes"]
        body["online_matches"] = [{**decision, "stock_qty": "14", "new": True, "complete": True, "valid_until": ends}]
        preview = await _basket(panel, **body)
        assert _mode(preview, "local")["best"]["total_cents"] == 560000
        assert _mode(preview, "online")["best"] is None
        quote = preview["checkout_quotes"][0]
        assert quote["quantity"] == "14"
        assert quote["item_cents"] == 487200  # Публічний оптовий поріг, не ціна однієї штуки.
        fields = {"binding": quote["binding"], "fee_cents": 1200, "delivery_cents": None,
                  "receives_at": arrives, "valid_until": ends}
        unpriced = await _basket(panel, **body, checkout_quotes=[fields])
        option = _mode(unpriced, "online")["unpriced"]
        assert option["break_even_delivery_cents"] == 71600
        assert unpriced["manual_valid_until"] == ends
        manual = {"binding": option["manual_binding"], "cents": 71600, "valid_until": ends}
        clock.advance(timedelta(seconds=1))
        equal = await _basket(panel, **body, checkout_quotes=[fields], manual_delivery=manual)
        assert equal["comparison"]["manual_applied"]
        tied = _mode(equal, "online")["best"]
        assert tied["total_cents"] == 560000 and tied["savings_vs_local_cents"] == 0 and tied["estimated"]
        zero = await _basket(panel, **body, checkout_quotes=[{**fields, "delivery_cents": 0}])
        online = _mode(zero, "online")["best"]
        assert online["total_cents"] == 488400 and online["orders"][0]["receives_at"] == arrives
        assert "Київ" not in str(zero)
        private = {**body, "checkout": {**context, "destination": "Київ, вул. Прикладна 1"}}
        assert await _basket(panel, **private, status=400) == {"error": "invalid_online_basket"}
        changed = {**body, "checkout": {**context, "payment": "prepaid"}}
        assert await _basket(panel, **changed, checkout_quotes=[fields], status=409) == {"error": "stale_checkout_quote"}
        clock.advance(timedelta(hours=1))
        assert await _basket(panel, **body, checkout_quotes=[fields], status=409) == {"error": "stale_online_match"}
    assert replay.requests == [("GET", PROM)]
