from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from price_radar.app.clock import ManualClock
from price_radar.app.http import HttpClient, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.registry import create_registry
from price_radar.app.providers.base import ProviderError
from price_radar.app.providers.catalog import CatalogSource
from test_providers import replay_json, run_with_clock
from test_varus import STORE, catalog_route, document

SHOP = "sqpp_data_130723"


def page_route(size, after=None, *, group=None):
    query = f"_exists_:{SHOP}"
    if group is not None:
        query += f" AND category.category_id:{group}"
    if after is not None:
        query += f" AND id:>{after}"
    return catalog_route(
        "product_v2", q=query, sort="id:asc", size=size, track_total_hits="true",
        _source_include="id,sku,name,url_path,brand_data.name,barCode,fv_image_timestamp,"
                        f"category.category_id,category.level,category.is_product_category,{SHOP}",
    )


def catalog_for(responses):
    # 26 грудня в Києві, ще 25 грудня за UTC.
    clock = ManualClock(datetime(2026, 12, 25, 22, 10, tzinfo=UTC))
    transport = ReplayTransport(responses)
    provider = create_registry(HttpClient(transport, clock, MemoryPauseStore()), clock)[STORE.chain].provider
    assert isinstance(provider, CatalogSource)
    return provider, clock, transport


def page_response(rows, remaining):
    return replay_json(200, {"hits": {"total": {"value": remaining, "relation": "eq"}, "hits": rows}})


def unpriced_hit(product_id):
    return {"_source": {"id": product_id, SHOP: {}}}


async def test_varus_catalog_reads_through_ten_thousand_rows_by_id():
    first = document("catalog-first")["hits"]
    total = first["total"]["value"]
    before = document("catalog-before-10k")["hits"]["hits"]
    responses = {}
    # Середину представляють мінімальні ReplayTransport-рядки, не повний дамп каталогу.
    for seen in range(0, 10000, 500):
        rows = [unpriced_hit(product_id) for product_id in range(seen + 1, seen + 501)]
        if seen == 0:
            rows[:2] = first["hits"]
        if seen == 9500:
            rows[-2:] = before
        responses[page_route(500, seen or None)] = page_response(rows, total - seen)
    responses[page_route(2, 10826)] = replay_json(200, document("catalog-after-10k"))
    provider, clock, transport = catalog_for(responses)

    cursor = None
    seen = 0
    for _ in range(20):
        page = await run_with_clock(provider.catalog_page(STORE, cursor, 500), clock)
        assert page.total == 76604
        seen += page.row_count
        cursor = page.next_cursor
    assert seen == 10000
    assert [(offer.product_id, offer.price, offer.old_price) for offer in page.offers] == [
        ("10825", Decimal("14.2"), None), ("10826", Decimal("119.9"), Decimal("134.9")),
    ]

    assert cursor is not None
    next_page = await run_with_clock(provider.catalog_page(STORE, cursor, 2), clock)
    assert (next_page.total, next_page.row_count) == (76604, 2)
    offer, = next_page.offers
    assert (offer.product_key, offer.scope_id, offer.price, offer.old_price, offer.stock) == (
        "varus:10827", "130723", Decimal("219.9"), Decimal("252.9"), "out_of_stock",
    )
    assert (offer.promo_from, offer.promo_until) == (date(2026, 12, 25), date(2026, 12, 27))
    skipped, = next_page.skipped
    assert (skipped.product_id, skipped.reason) == ("10828", "no_price")
    assert transport.requests == list(responses)


async def test_varus_catalog_last_page_finishes_without_extra_request():
    responses = {
        page_route(2): page_response([unpriced_hit(107764), unpriced_hit(107765)], 3),
        page_route(2, 107765): replay_json(200, document("catalog-last")),
    }
    provider, clock, transport = catalog_for(responses)
    first = await run_with_clock(provider.catalog_page(STORE, None, 2), clock)
    assert first.next_cursor is not None
    final = await run_with_clock(provider.catalog_page(STORE, first.next_cursor, 2), clock)
    assert (final.chain, final.store_id, final.total, final.next_cursor) == ("varus", "130723", 3, None)
    offer, = final.offers
    assert (offer.product_id, offer.price, offer.stock) == ("107766", Decimal("465"), "out_of_stock")
    assert transport.requests == list(responses)


async def test_varus_catalog_uses_structured_categories_not_titles_or_promotions():
    rows = document("catalog-category-samples")
    route = page_route(len(rows))
    provider, clock, transport = catalog_for({route: page_response(rows, len(rows))})

    page = await run_with_clock(provider.catalog_page(STORE, None, len(rows)), clock)

    assert [(offer.product_id, offer.category) for offer in page.offers] == [
        ("6", "53047"), ("162", "53246"), ("353", "53034"), ("102342", "52902"),
        ("102848", None), ("104023", "59283"), ("104679", "52913"),
    ]
    skipped, = page.skipped
    assert (skipped.product_id, skipped.category, skipped.reason) == ("100306", "59505", "no_price")
    assert transport.requests == [route]


@pytest.mark.parametrize(("price", "reason"), [(None, "no_price"), ("NaN", "invalid_price")])
async def test_varus_catalog_retains_category_when_price_cannot_be_recorded(price, reason):
    milk = document("catalog-category-samples")[0]
    local = milk["_source"][SHOP]
    if price is None:
        del local["price"]
    else:
        local["price"] = price
    provider, clock, _ = catalog_for({page_route(1): page_response([milk], 1)})

    page = await run_with_clock(provider.catalog_page(STORE, None, 1), clock)

    assert not page.offers
    skipped, = page.skipped
    assert (skipped.product_id, skipped.category, skipped.reason) == ("6", "53047", reason)


@pytest.mark.parametrize("bad_price", [-1, "NaN", "невідомо"])
async def test_varus_catalog_skips_invalid_price_and_uses_only_branch_special(bad_price):
    data = document("catalog-first")
    bad, valid = (hit["_source"] for hit in data["hits"]["hits"])
    bad[SHOP]["price"] = bad_price
    for row in (bad, valid):
        row["sqpp_data_region_default"] = {"price": 1, "in_stock": True}
        row["sqpp_data_130724"] = {"price": 2, "in_stock": True}
    response = page_route(2)
    provider, clock, transport = catalog_for({response: replay_json(200, data)})

    page = await run_with_clock(provider.catalog_page(STORE, None, 2), clock)
    skipped, = page.skipped
    assert (skipped.product_id, skipped.reason) == ("1", "invalid_price")
    offer, = page.offers
    assert (offer.product_id, offer.price, offer.old_price, offer.stock) == (
        "2", Decimal("369.7"), Decimal("469"), "out_of_stock",
    )
    assert (offer.promo_from, offer.promo_until) == (date(2026, 12, 17), date(2027, 1, 1))
    clock.advance(timedelta(days=7))
    expired = await run_with_clock(provider.catalog_page(STORE, None, 2), clock)
    offer, = expired.offers
    assert (offer.price, offer.old_price) == (Decimal("469"), None)
    assert offer.promo_from is offer.promo_until is None
    assert transport.requests == [response, response]


@pytest.mark.parametrize("change", [
    "missing_total", "inexact", "dropped_total", "grown_total", "short", "empty",
    "repeat_boundary", "reversed_ids", "wrong_branch", "timeout", "failed_shard",
])
async def test_varus_catalog_refuses_unproven_continuation(change):
    data = document("catalog-after-10k")
    hits = data["hits"]
    hits["total"]["value"] = 76602
    if change == "missing_total":
        del hits["total"]
    elif change == "inexact":
        hits["total"]["relation"] = "gte"
    elif change == "dropped_total":
        hits["total"]["value"] -= 1
    elif change == "grown_total":
        hits["total"]["value"] += 1
    elif change == "short":
        hits["hits"].pop()
    elif change == "empty":
        hits["hits"].clear()
    elif change == "repeat_boundary":
        hits["hits"][0]["_source"]["id"] = 2
    elif change == "reversed_ids":
        hits["hits"].reverse()
    elif change == "wrong_branch":
        row = hits["hits"][1]["_source"]
        row["sqpp_data_130724"] = row.pop(SHOP)
    elif change == "timeout":
        data["timed_out"] = True
    elif change == "failed_shard":
        data["_shards"]["failed"] = 1
    responses = {
        page_route(2): replay_json(200, document("catalog-first")),
        page_route(2, 2): replay_json(200, data),
    }
    provider, clock, transport = catalog_for(responses)
    first = await run_with_clock(provider.catalog_page(STORE, None, 2), clock)
    assert first.next_cursor is not None
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.catalog_page(STORE, first.next_cursor, 2), clock)
    assert transport.requests == list(responses)


async def test_varus_catalog_cursor_cannot_move_to_another_branch():
    route = page_route(2)
    provider, clock, transport = catalog_for({route: replay_json(200, document("catalog-first"))})
    first = await run_with_clock(provider.catalog_page(STORE, None, 2), clock)
    assert first.next_cursor is not None
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(replace(STORE, store_id="130724"), first.next_cursor, 2)
    assert transport.requests == [route]


@pytest.mark.parametrize("status", [403, 429])
@pytest.mark.parametrize("group", [None, "53047"])
async def test_varus_catalog_obeys_host_pause(status, group):
    route = page_route(2, group=group)
    provider, clock, transport = catalog_for({route: replay_json(status, {})})
    categories = frozenset({group}) if group is not None else None
    for _ in range(2):
        with pytest.raises(ProviderError, match="paused"):
            await run_with_clock(provider.catalog_page(STORE, None, 2, selected_categories=categories), clock)
    assert transport.requests == [route]


async def test_varus_selected_union_resumes_from_persisted_boundary():
    data = document("catalog-selected-pages")
    categories = frozenset({"53047", "52902"})
    first_route = page_route(2, group="(52902 OR 53047)")
    provider, clock, transport = catalog_for({first_route: replay_json(200, data["first"])})
    first = await run_with_clock(provider.catalog_page(STORE, None, 2, selected_categories=categories), clock)

    assert (first.total, first.row_count) == (467, 2)
    assert [(o.product_id, o.category, o.scope_id, o.price, o.old_price, o.stock_qty) for o in first.offers] == [
        ("6", "53047", "130723", Decimal("41.9"), Decimal("53.4"), 55),
        ("7", "53047", "130723", Decimal("85.4"), None, 3),
    ]
    assert first.next_cursor is not None
    assert transport.requests == [first_route]

    next_route = page_route(2, 7, group="(52902 OR 53047)")
    restarted, clock, transport = catalog_for({next_route: replay_json(200, data["after_first"])})
    second = await run_with_clock(
        restarted.catalog_page(STORE, first.next_cursor, 2, selected_categories=categories), clock,
    )

    assert (second.total, second.row_count) == (467, 2)
    assert not second.offers
    assert [(s.product_id, s.category, s.reason) for s in second.skipped] == [
        ("266", "52902", "no_price"), ("332", "53047", "no_price"),
    ]
    assert second.next_cursor is not None
    assert transport.requests == [next_route]


@pytest.mark.parametrize("include_rice", [False, True])
async def test_varus_selected_candidates_use_exact_leaf_and_keep_paging(include_rice):
    rice, flour, unknown = document("catalog-selected-pages")["pantry_hits"]
    group = "(52876 OR 52902 OR 52913)" if include_rice else "(52876 OR 52913)"
    responses = {
        page_route(1, group=group): page_response([rice], 3),
        page_route(2, 102342, group=group): page_response([flour, unknown], 2),
    }
    provider, clock, transport = catalog_for(responses)
    categories = frozenset({"52876", "52902", "52913"} if include_rice else {"52876", "52913"})
    first = await run_with_clock(provider.catalog_page(STORE, None, 1, selected_categories=categories), clock)

    if include_rice:
        assert [(o.product_id, o.category, o.price, o.stock) for o in first.offers] == [
            ("102342", "52902", Decimal("64.9"), "out_of_stock"),
        ]
        assert not first.skipped
    else:
        assert not first.offers
        assert [(s.product_id, s.category) for s in first.skipped] == [("102342", "52902")]
    assert (first.total, first.row_count) == (3, 1)
    assert first.next_cursor is not None
    final = await run_with_clock(
        provider.catalog_page(STORE, first.next_cursor, 2, selected_categories=categories), clock,
    )
    assert [(o.product_id, o.category) for o in final.offers] == [("104679", "52913")]
    assert [(s.product_id, s.category) for s in final.skipped] == [("104687", None)]
    assert (final.total, final.row_count, final.next_cursor) == (3, 2, None)
    assert transport.requests == list(responses)


@pytest.mark.parametrize("categories, reason", [
    (frozenset(), "empty_scope"),
    (frozenset({"53047", "59856"}), "format_changed"),  # «Ціна тижня» не є товарною групою.
    (frozenset({"52944"}), "format_changed"),  # Непідтверджений кінцевий код.
])
async def test_varus_selected_scope_refuses_empty_or_unverified_categories(categories, reason):
    provider, _, transport = catalog_for({})
    with pytest.raises(ProviderError, match=reason):
        await provider.catalog_page(STORE, None, 2, selected_categories=categories)
    assert not transport.requests


async def test_varus_selected_scope_allows_exact_zero_for_single_group():
    route = page_route(2, group="53047")
    provider, clock, transport = catalog_for({route: page_response([], 0)})
    page = await run_with_clock(provider.catalog_page(STORE, None, 2, selected_categories=frozenset({"53047"})), clock)

    assert (page.total, page.row_count, page.next_cursor) == (0, 0, None)
    assert transport.requests == [route]


async def test_varus_selected_cursor_rejects_branch_scope_or_mode_changes():
    categories = frozenset({"52902", "53047"})
    responses = {
        page_route(2, group="(52902 OR 53047)"): replay_json(200, document("catalog-selected-pages")["first"]),
        page_route(2): replay_json(200, document("catalog-first")),
    }
    provider, clock, transport = catalog_for(responses)
    first = await run_with_clock(provider.catalog_page(STORE, None, 2, selected_categories=categories), clock)
    full = await run_with_clock(provider.catalog_page(STORE, None, 2), clock)
    assert first.next_cursor is not None
    assert full.next_cursor is not None
    for store, cursor, changed in (
        (replace(STORE, store_id="130724"), first.next_cursor, categories),
        (STORE, first.next_cursor, frozenset({"53047"})),
        (STORE, first.next_cursor, frozenset({"52902", "53047", "52913"})),
        (STORE, first.next_cursor, None),
        (STORE, full.next_cursor, categories),
    ):
        with pytest.raises(ProviderError, match="format_changed"):
            await provider.catalog_page(store, cursor, 2, selected_categories=changed)
    assert transport.requests == list(responses)


@pytest.mark.parametrize("change", ["changed_total", "duplicate", "empty", "wrong_branch"])
async def test_varus_selected_continuation_rejects_inconsistent_hits(change):
    data = document("catalog-selected-pages")
    continuation = data["after_first"]
    hits = continuation["hits"]
    if change == "changed_total":
        hits["total"]["value"] -= 1
    elif change == "duplicate":
        hits["hits"][1]["_source"]["id"] = hits["hits"][0]["_source"]["id"]
    elif change == "empty":
        hits["hits"].clear()
        hits["total"]["value"] = 0
    elif change == "wrong_branch":
        row = hits["hits"][0]["_source"]
        row["sqpp_data_130724"] = row.pop(SHOP)
    responses = {
        page_route(2, group="(52902 OR 53047)"): replay_json(200, data["first"]),
        page_route(2, 7, group="(52902 OR 53047)"): replay_json(200, continuation),
    }
    provider, clock, transport = catalog_for(responses)
    categories = frozenset({"52902", "53047"})
    first = await run_with_clock(provider.catalog_page(STORE, None, 2, selected_categories=categories), clock)
    assert first.next_cursor is not None
    with pytest.raises(ProviderError, match="format_changed"):
        await run_with_clock(provider.catalog_page(STORE, first.next_cursor, 2, selected_categories=categories), clock)
    assert transport.requests == list(responses)
