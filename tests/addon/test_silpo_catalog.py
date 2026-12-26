from decimal import Decimal

import pytest

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import ProviderError, Store
from price_radar.app.providers.silpo import SilpoProvider

from test_providers import replay_json, run_with_clock
from test_silpo import BRANCHES, LOCAL, OTHER, fixture

STORE = Store("silpo", LOCAL, "Сільпо", "", 50.44111, 30.52082, "Київ")


def route(offset, limit):
    return "GET", f"{BRANCHES}/{LOCAL}/products?mustHavePromotion=false&limit={limit}&offset={offset}"


def replay(clock, pages):
    transport = ReplayTransport({request: replay_json(200, page) for request, page in pages.items()})
    return SilpoProvider(HttpClient(transport, clock, MemoryPauseStore()), clock), transport


async def test_catalog_starts_at_zero_and_keeps_public_promotions(clock):
    data = fixture("catalog-first")
    first, next_page = route(0, 10), route(10, 10)
    provider, transport = replay(clock, {first: data, next_page: {**data, "offset": 10, "items": []}})

    page = await provider.catalog_page(STORE, None, 10)

    assert (page.chain, page.store_id, page.total, page.row_count) == ("silpo", LOCAL, 15711, 10)
    assert isinstance(page.offers, tuple)
    assert page.skipped == ()
    lemon, *other = page.offers
    assert (lemon.product_id, lemon.price, lemon.old_price) == ("32550", Decimal("77.82"), Decimal("94.9"))
    assert (lemon.store_id, lemon.price_scope, lemon.unit_price_unit) == (LOCAL, "store", "kg")
    assert lemon.seen_at == clock.now()
    assert other[1].regular_price
    assert page.next_cursor is not None
    assert transport.requests == [first]
    # Виконавець передає отриманий курсор без змін; зміщенням володіє провайдер.
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.catalog_page(STORE, page.next_cursor, 10), clock)
    assert transport.requests == [first, next_page]


async def test_catalog_recognizes_recorded_last_page_without_extra_requests(clock):
    request = route(15710, 2)
    provider, transport = replay(clock, {request: fixture("catalog-last")})
    # Збережений курсор останньої сторінки; не відтворюємо проміжні запити.
    page = await provider.catalog_page(STORE, f"{LOCAL}:15710:15711", 2)

    assert page.next_cursor is None
    assert (page.store_id, page.total, page.row_count) == (LOCAL, 15711, 1)
    offer, = page.offers
    assert (offer.product_id, offer.stock, offer.price) == ("1019589", "out_of_stock", 199)
    assert transport.requests == [request]


async def test_catalog_preserves_unpriced_skus_and_counts_raw_rows(clock):
    data = fixture("catalog-first")
    missing, null, zero, bad, *rest = data["items"]
    del missing["price"]
    null["price"] = None
    zero["price"] = 0
    del bad["title"]
    rest[0].pop("stock")
    provider, transport = replay(clock, {route(0, 10): data})

    page = await provider.catalog_page(STORE, None, 10)

    assert page.row_count == 10 and page.total == 15711
    assert page.next_cursor is not None
    assert [(skip.product_id, skip.category, skip.reason) for skip in page.skipped] == [
        ("32550", "tsytrusovi-4804", "no_price"),
        ("549775", "slabosolena-ryba-4441", "no_price"),
        ("389385", "krem-syry-5005", "invalid_price"),
        ("874616", "maslo-4980", "invalid_row"),
    ]
    assert [offer.product_id for offer in page.offers] == [str(row["externalProductId"]) for row in rest]
    assert page.offers[0].stock == "unknown"
    assert transport.requests == [route(0, 10)]


@pytest.mark.parametrize("branch", [OTHER, "00000000-0000-0000-0000-000000000000", None])
async def test_catalog_refuses_wrong_branch_even_on_unpriced_row(clock, branch):
    data = fixture("catalog-first")
    data["items"][-1].update(branchId=branch, price=None)
    provider, transport = replay(clock, {route(0, 10): data})

    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, None, 10)
    assert transport.requests == [route(0, 10)]


@pytest.mark.parametrize("override", [{"offset": 1}, {"limit": 9}, {"total": None}, {"total": 0, "items": []}])
async def test_catalog_requires_proof_of_position_and_scope(clock, override):
    provider, _ = replay(clock, {route(0, 10): {**fixture("catalog-first"), **override}})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, None, 10)


async def test_catalog_refuses_trimmed_middle_page(clock):
    data = fixture("catalog-first")
    data["items"].pop()
    provider, _ = replay(clock, {route(0, 10): data})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, None, 10)


async def test_catalog_refuses_trimmed_last_page(clock):
    data = fixture("catalog-last")
    data["items"].clear()
    provider, _ = replay(clock, {route(15710, 2): data})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, f"{LOCAL}:15710:15711", 2)


@pytest.mark.parametrize("sku", [None, 32550])
async def test_catalog_refuses_missing_or_repeated_sku(clock, sku):
    data = fixture("catalog-first")
    data["items"][-1]["externalProductId"] = sku
    provider, _ = replay(clock, {route(0, 10): data})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, None, 10)


async def test_catalog_refuses_changed_total_at_the_end(clock):
    request = route(15710, 2)
    provider, _ = replay(clock, {request: fixture("catalog-last")})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, f"{LOCAL}:15710:15712", 2)


async def test_catalog_caps_limit_and_retains_unpriced_final_row(clock):
    data = fixture("catalog-first")
    data.update(limit=100, total=1, items=data["items"][:1])
    data["items"][0]["price"] = None
    provider, transport = replay(clock, {route(0, 100): data})

    page = await provider.catalog_page(STORE, None, 101)

    assert page.offers == () and page.row_count == 1 and page.next_cursor is None
    assert [(skip.product_id, skip.reason) for skip in page.skipped] == [("32550", "no_price")]
    assert transport.requests == [route(0, 100)]


@pytest.mark.parametrize("status,headers", [(403, {"cf-mitigated": "challenge"}), (429, {})])
async def test_catalog_pauses_blocked_host_without_switching_transport(clock, status, headers):
    request = route(0, 10)
    direct = ReplayTransport({request: HttpResponse(status, b"", headers)})
    browser = ReplayTransport({request: replay_json(200, fixture("catalog-first"))})
    provider = SilpoProvider(HttpClient(direct, clock, MemoryPauseStore(), browser=browser), clock)

    for _ in range(2):
        with pytest.raises(ProviderError, match="paused"):
            await provider.catalog_page(STORE, None, 10)
    assert direct.requests == [request]
    assert browser.requests == []


async def test_catalog_refuses_to_continue_with_a_cursor_from_another_branch(clock):
    provider, transport = replay(clock, {})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, f"{OTHER}:15710:15711", 2)
    assert transport.requests == []
