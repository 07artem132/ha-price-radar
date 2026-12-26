import asyncio
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import ProviderError
from price_radar.app.providers.zakaz import ZAKAZ_CHAINS, ZakazProvider

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/zakaz"
ROOT = "https://stores-api.zakaz.ua/stores/"


def replay_json(status, document):
    return HttpResponse(status, json.dumps(document).encode(), {})


@pytest.mark.parametrize("chain", ZAKAZ_CHAINS)
async def test_zakaz_provider_contract_for_each_chain(chain, clock):
    catalog = json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))
    row = next(row for row in catalog if row["retail_chain"] == chain)
    store_id = row["id"]
    product = json.loads((FIXTURES / "search-first.json").read_text(encoding="utf-8"))
    product.pop("img")
    product.update(price=5990, discount={"status": True, "old_price": 6990},
                   conditional_offer="від 2 шт — 49.90 ₴", verbose_stock="running_out")
    products = f"{ROOT}{store_id}/products/"
    responses = {
        ("GET", ROOT): replay_json(200, catalog),
        ("GET", products + "search/?q=missing"): replay_json(200, {"results": []}),
        ("GET", products + "search/?q=offer"): replay_json(200, {"results": [{"unknown": True}, product]}),
        ("GET", products + "search/?q=changed"): replay_json(200, {"results": [{"unknown": True}]}),
        ("GET", products + "missing/"): replay_json(404, {}),
        ("GET", products + "failure/"): TimeoutError(),
    }
    provider = ZakazProvider(HttpClient(ReplayTransport(responses), clock, MemoryPauseStore()), clock)
    stores = await provider.stores((50.4501, 30.5234), "Київ")
    store = next(store for store in stores if store.store_id == store_id)
    assert store.chain == chain
    assert (store.lat, store.lon) == (row["address"]["coords"]["lat"], row["address"]["coords"]["lng"])

    clock.advance(timedelta(seconds=1))
    assert await provider.search(store, "missing", 1) == []
    clock.advance(timedelta(seconds=1))
    offer, = await provider.search(store, "offer", 1)
    assert (offer.chain, offer.store_id, offer.price_scope) == (chain, store_id, "store")
    assert (offer.url, offer.image) == (product["web_url"], None)
    assert (offer.price, offer.old_price) == (Decimal("59.90"), Decimal("69.90"))
    assert offer.conditional_offer == "від 2 шт — 49.90 ₴"
    assert offer.stock == "running_out"
    assert await provider.availability(store, [offer]) == {offer.product_key: "running_out"}

    clock.advance(timedelta(seconds=1))
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.search(store, "changed", 1)
    clock.advance(timedelta(seconds=1))
    assert await provider.fetch_offer(store, "missing") is None

    with pytest.raises(ProviderError, match="unavailable"):
        await run_with_clock(provider.fetch_offer(store, "failure"), clock)


async def run_with_clock(operation, clock):
    pending = asyncio.create_task(operation)
    try:
        async with asyncio.timeout(3):
            while not pending.done():
                await asyncio.sleep(0)
                clock.advance(timedelta(seconds=1))
            return await pending
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


async def test_zakaz_only_exposes_due_date_with_a_promotional_price(clock):
    catalog = json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))
    row = json.loads((FIXTURES / "product-promotion.json").read_text(encoding="utf-8"))
    route = ("GET", f"{ROOT}48246415/products/{row['ean']}/")
    responses = {("GET", ROOT): replay_json(200, catalog), route: replay_json(200, {"product": row})}
    provider = ZakazProvider(HttpClient(ReplayTransport(responses), clock, MemoryPauseStore()), clock)
    stores = await provider.stores((50.4501, 30.5234), "Київ")
    store = next(store for store in stores if store.store_id == "48246415")
    offer = await run_with_clock(provider.fetch_offer(store, row["ean"]), clock)
    assert offer.old_price == Decimal("49.80")
    assert offer.promo_from is None
    assert offer.promo_until.isoformat() == "2026-12-29"

    row["discount"]["old_price"] = None
    responses[route] = replay_json(200, {"product": row})
    offer = await run_with_clock(provider.fetch_offer(store, row["ean"]), clock)
    assert offer.old_price is offer.promo_from is offer.promo_until is None


async def test_fetch_offer_uses_recorded_product_envelope(clock):
    catalog = json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))
    detail = json.loads((FIXTURES / "product.json").read_text(encoding="utf-8"))
    responses = {
        ("GET", ROOT): replay_json(200, catalog),
        ("GET", f"{ROOT}48215610/products/{detail['ean']}/"): replay_json(200, {"product": detail}),
    }
    provider = ZakazProvider(HttpClient(ReplayTransport(responses), clock, MemoryPauseStore()), clock)
    stores = await provider.stores((50.4501, 30.5234), "Київ")
    store = next(store for store in stores if store.store_id == "48215610")
    clock.advance(timedelta(seconds=1))
    offer = await provider.fetch_offer(store, detail["ean"])
    assert offer.price == Decimal("109.00")
    assert offer.old_price is None
    assert offer.product_id == "04820086630382"
    assert offer.ean == "4820086630382"
    assert offer.stock == "running_out"
    assert (offer.sale_kind, offer.size_value, offer.size_unit, offer.pack_count) == ("packaged", 1000, "g", None)
    assert offer.url == detail["web_url"]
    assert offer.image == detail["img"]["s350x350"]

    detail.update(weight=None, title="Гречка 2х500 г", available_for_cart=False)
    detail["img"]["s350x350"] = "https://img2.zakaz.ua.example.invalid/photo.jpg"
    responses[("GET", f"{ROOT}48215610/products/{detail['ean']}/")] = replay_json(200, {"product": detail})
    clock.advance(timedelta(seconds=1))
    offer = await provider.fetch_offer(store, detail["ean"])
    assert (offer.size_value, offer.size_unit, offer.unit_price) == (1000, "g", Decimal("109.00"))
    assert offer.stock == "out_of_stock"
    assert (offer.sale_kind, offer.pack_count) == ("packaged", 2)
    assert offer.image == detail["img"]["s200x200"]

    detail.update(title="Яйця 10 шт", weight=640)
    responses[("GET", f"{ROOT}48215610/products/{detail['ean']}/")] = replay_json(200, {"product": detail})
    clock.advance(timedelta(seconds=1))
    offer = await provider.fetch_offer(store, detail["ean"])
    assert (offer.sale_kind, offer.size_value, offer.size_unit, offer.pack_count) == ("packaged", 640, "g", 10)
