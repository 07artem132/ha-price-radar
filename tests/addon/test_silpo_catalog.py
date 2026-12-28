from decimal import Decimal

import pytest

from price_radar.app.catalog.scope import CollectionScope
from price_radar.app.catalog.taxonomy import CATEGORIES
from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import ProviderError, Store
from price_radar.app.providers.silpo import SilpoProvider

from test_providers import replay_json, run_with_clock
from test_silpo import BRANCHES, LOCAL, OTHER, fixture

STORE = Store("silpo", LOCAL, "Сільпо", "", 50.44111, 30.52082, "Київ")
MILK = "moloko-253"
HONEY = "med-4922"
SELECTED = frozenset({MILK, HONEY})


def route(offset, limit):
    return "GET", f"{BRANCHES}/{LOCAL}/products?mustHavePromotion=false&limit={limit}&offset={offset}"


def selected_route(code, offset, limit, *, children=False):
    method, url = route(offset, limit)
    descendants = "true" if children else "false"
    return method, f"{url}&category={code}&includeChildCategories={descendants}&sortBy=popularity&sortDirection=desc"


def compact(offset, limit, total, *rows):
    # Для S3 стискаємо записані рядки в короткий маршрут, не змінюючи самі картки.
    return {"offset": offset, "limit": limit, "total": total, "items": list(rows)}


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
@pytest.mark.parametrize("categories", [None, SELECTED])
async def test_catalog_pauses_blocked_host_without_switching_transport(clock, status, headers, categories):
    request = selected_route(HONEY, 0, 10) if categories else route(0, 10)
    direct = ReplayTransport({request: HttpResponse(status, b"", headers)})
    browser = ReplayTransport({request: replay_json(200, fixture("catalog-first"))})
    provider = SilpoProvider(HttpClient(direct, clock, MemoryPauseStore(), browser=browser), clock)

    for _ in range(2):
        with pytest.raises(ProviderError, match="paused"):
            await provider.catalog_page(STORE, None, 10, selected_categories=categories)
    assert direct.requests == [request]
    assert browser.requests == []


async def test_catalog_refuses_to_continue_with_a_cursor_from_another_branch(clock):
    provider, transport = replay(clock, {})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, f"{OTHER}:15710:15711", 2)
    assert transport.requests == []


@pytest.mark.parametrize(("group", "code", "children"), [
    ("sausage", "kovbasy-4735", True), ("frankfurters", "sosysky-i-sardelky-4732", True),
    ("eggs", "yaitsia-528", True), ("cat_food", "korm-dlia-kotiv-4711", False),
    ("dog_food", "korm-dlia-sobak-4715", False), ("cream_cheese", "krem-syry-5005", False),
    ("hard_cheese", "vytrymani-parmezan-gauda-chedder-inshi-5011", False),
    ("processed_cheese", "syry-plavleni-5007", False), ("cottage_cheese", "syr-kyslomolochnyi-4988", False),
    ("butter", "maslo-4980", False), ("cream", "vershky-257", False),
    ("sour_cream", "smetana-4376", False), ("yogurt", "yogurty-245", False),
    ("fermented_dairy", "kefir-riazhanka-airan-4984", False),
    ("buckwheat", "grechka-4872", False), ("rice", "rys-4873", False),
    ("toilet_paper", "tualetnyi-papir-4612", False),
])
async def test_selected_staples_use_verified_store_route_and_original_group(clock, group, code, children):
    rows = fixture("catalog-staples")[code]
    request = selected_route(code, 0, 100, children=children)
    provider, transport = replay(clock, {request: compact(0, 100, len(rows), *rows)})
    scope = CollectionScope(CATEGORIES, mode="selected", included=[group], excluded=[])
    page = await provider.catalog_page(STORE, None, 100, selected_categories=scope.selected_codes("silpo"))
    assert (page.root, page.root_total, page.root_done, page.next_cursor) == (code, len(rows), True, None)
    assert transport.requests == [request]
    assert [(offer.product_id, offer.category, offer.stock) for offer in page.offers] == [
        (str(row["externalProductId"]), row["sectionSlug"], "in_stock" if row["stock"] else "out_of_stock")
        for row in rows
    ]
    accepted = scope.select(page.offers, lambda offer: (scope.provider_category("silpo", offer.category),))
    assert {offer.product_id for offer in accepted.items} == {
        str(row["externalProductId"]) for row in rows
        if row["sectionSlug"] not in {"bezlaktozna-molochna-produktsiia-5000", "proteinova-molochna-produktsiia-5656"}
    }


async def test_parent_requires_all_children_and_refuses_new_categories_mid_page(clock):
    root = "kovbasy-4735"
    rows = fixture("catalog-staples")[root]
    codes = CollectionScope(CATEGORIES, mode="selected", included=["sausage"], excluded=[]).selected_codes("silpo")
    request = selected_route(root, 0, 2, children=True)
    provider, _ = replay(clock, {request: compact(0, 2, 3, *rows[:2])})
    first = await provider.catalog_page(STORE, None, 2, selected_categories=codes)
    assert not first.root_done and first.root_total == 3
    last = selected_route(root, 2, 2, children=True)
    changed = {**rows[2], "sectionSlug": "m-iasni-delikatesy-4742", "price": None}
    resumed, transport = replay(clock, {last: compact(2, 2, 3, changed)})
    with pytest.raises(ProviderError, match="format_changed"):
        await resumed.catalog_page(STORE, first.next_cursor, 2, selected_categories=codes - {"varena-kovbasa-4736"})
    assert not transport.requests
    with pytest.raises(ProviderError, match="format_changed"):
        await resumed.catalog_page(STORE, first.next_cursor, 2, selected_categories=codes)
    assert transport.requests == [last]
    mixed = route(0, 2)
    partial, transport = replay(clock, {mixed: compact(0, 2, 1, rows[0])})
    await partial.catalog_page(STORE, None, 2, selected_categories=codes - {"varena-kovbasa-4736"})
    assert transport.requests == [mixed]


async def test_selected_sections_resume_and_preserve_source_categories_and_prices(clock):
    data = fixture("catalog-selected")
    honey, = data["honeyLast"]["items"]
    milk, lactose_free, protein = data["milkFirst"]["items"]
    milk_out, _ = data["milkLast"]["items"]
    first, second, last = selected_route(HONEY, 0, 2), selected_route(MILK, 0, 2), selected_route(MILK, 2, 2)
    provider, transport = replay(clock, {first: compact(0, 2, 1, honey)})

    page = await provider.catalog_page(STORE, None, 2, selected_categories=SELECTED)
    assert (page.total, page.root, page.root_total, page.root_done) == (None, HONEY, 1, True)
    assert [(offer.product_id, offer.stock, offer.price) for offer in page.offers] == [
        ("1019589", "out_of_stock", Decimal("199")),
    ]
    assert transport.requests == [first]

    # Новий екземпляр дізнається групу й зміщення лише з курсора.
    resumed, resumed_transport = replay(clock, {
        second: compact(0, 2, 4, lactose_free, protein),
        last: compact(2, 2, 4, milk, milk_out),
    })
    middle = await resumed.catalog_page(STORE, page.next_cursor, 2, selected_categories=SELECTED)
    assert (middle.root, middle.root_total, middle.root_done) == (MILK, 4, False)
    assert [o.category for o in middle.offers] == [
        "bezlaktozna-molochna-produktsiia-5000", "proteinova-molochna-produktsiia-5656",
    ]

    end = await run_with_clock(resumed.catalog_page(STORE, middle.next_cursor, 2, selected_categories=SELECTED), clock)
    assert (end.root, end.root_total, end.root_done, end.next_cursor) == (MILK, 4, True, None)
    assert [(o.category, o.price, o.old_price, o.stock) for o in end.offers] == [
        (MILK, Decimal("56.9"), Decimal("74.99"), "in_stock"),
        (MILK, Decimal("41.49"), None, "out_of_stock"),
    ]
    assert resumed_transport.requests == [second, last]


async def test_empty_selected_section_does_not_discard_another_selected_section(clock):
    data = fixture("catalog-selected")
    milk = data["milkFirst"]["items"][0]
    honey_request, milk_request = selected_route(HONEY, 0, 1), selected_route(MILK, 0, 1)
    provider, transport = replay(clock, {honey_request: compact(0, 1, 0), milk_request: compact(0, 1, 1, milk)})

    first = await provider.catalog_page(STORE, None, 1, selected_categories=SELECTED)
    assert (first.root, first.row_count, first.root_total, first.root_done) == (HONEY, 0, 0, True)
    assert first.next_cursor is not None
    last = await run_with_clock(provider.catalog_page(STORE, first.next_cursor, 1, selected_categories=SELECTED), clock)
    assert [(offer.product_id, offer.category) for offer in last.offers] == [("837449", MILK)]
    assert last.next_cursor is None
    assert transport.requests == [honey_request, milk_request]


async def test_all_empty_selected_sections_do_not_prove_the_branch(clock):
    first_request, last_request = selected_route(HONEY, 0, 1), selected_route(MILK, 0, 1)
    provider, transport = replay(clock, {first_request: compact(0, 1, 0), last_request: compact(0, 1, 0)})

    first = await provider.catalog_page(STORE, None, 1, selected_categories=SELECTED)
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.catalog_page(STORE, first.next_cursor, 1, selected_categories=SELECTED), clock)
    assert transport.requests == [first_request, last_request]


async def test_empty_selection_refuses_network(clock):
    provider, transport = replay(clock, {})
    with pytest.raises(ProviderError, match="empty_scope"):
        await provider.catalog_page(STORE, None, 10, selected_categories=frozenset())
    assert transport.requests == []


async def test_selected_cursor_cannot_change_selection_or_branch(clock):
    row = fixture("catalog-selected")["honeyLast"]["items"][0]
    request = selected_route(HONEY, 0, 1)
    provider, transport = replay(clock, {request: compact(0, 1, 2, row)})
    page = await provider.catalog_page(STORE, None, 1, selected_categories=SELECTED)

    other_store = Store("silpo", OTHER, "Сільпо", "", 50.44111, 30.52082, "Київ")
    for store, categories in (
        (STORE, frozenset({HONEY})), (STORE, None),
        (STORE, SELECTED | {"moloko-vershky-237"}), (other_store, SELECTED),
    ):
        with pytest.raises(ProviderError, match="format_changed"):
            await provider.catalog_page(store, page.next_cursor, 1, selected_categories=categories)
    assert transport.requests == [request]


async def test_unproved_selection_uses_mixed_catalog_from_start_but_not_another_selection_cursor(clock):
    categories = SELECTED | {"moloko-vershky-237"}
    first, second = route(0, 10), route(10, 10)
    data = fixture("catalog-first")
    provider, transport = replay(clock, {first: data, second: {**data, "offset": 10}})

    page = await provider.catalog_page(STORE, None, 10, selected_categories=categories)
    assert page.root is None and page.total == 15711
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, page.next_cursor, 10, selected_categories=None)
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(STORE, f"{LOCAL}:10:15711", 10, selected_categories=categories)
    next_page = await run_with_clock(
        provider.catalog_page(STORE, page.next_cursor, 10, selected_categories=categories), clock,
    )
    assert (next_page.root, next_page.row_count) == (None, 10)
    assert transport.requests == [first, second]


@pytest.mark.parametrize("corrupt", ["branch", "category", "empty", "total"])
async def test_bad_selected_page_does_not_fall_back_to_the_full_catalog(clock, corrupt):
    data = fixture("catalog-selected")
    row, = data["honeyLast"]["items"]
    first, second = selected_route(HONEY, 0, 1), selected_route(HONEY, 1, 1)
    # Навіть картка без ціни мусить підтверджувати філію та нативний розділ.
    wrong_rows = {
        "branch": compact(1, 1, 2, {**row, "branchId": OTHER, "price": None}),
        "category": compact(1, 1, 2, {**row, "sectionSlug": MILK, "price": None}),
        "empty": compact(1, 1, 2, *data["honeyPastEnd"]["items"]),
        "total": compact(1, 1, 3, row),
    }
    provider, transport = replay(clock, {first: compact(0, 1, 2, row), second: wrong_rows[corrupt]})

    page = await provider.catalog_page(STORE, None, 1, selected_categories=SELECTED)
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.catalog_page(STORE, page.next_cursor, 1, selected_categories=SELECTED), clock)
    assert transport.requests == [first, second]
