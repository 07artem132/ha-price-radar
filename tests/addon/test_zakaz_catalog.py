import json
from dataclasses import replace
from decimal import Decimal

import pytest

from price_radar.app.http import HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import ProviderError, Store
from price_radar.app.providers.catalog import CatalogSkip
from price_radar.app.providers.zakaz import ZAKAZ_CHAINS, ZakazProvider
from test_providers import FIXTURES, ROOT, replay_json, run_with_clock

METRO = Store("metro", "48215610", "МЕТРО", "", 0, 0)
BIOTUS = Store("biotus", "482918001", "Біотус", "", 0, 0)
SPECIAL = "special-offers-metro"
NEW_YEAR = "new-year-metro"
CHILD = "gift-certificates-metro"


@pytest.fixture
def recorded():
    return json.loads((FIXTURES / "catalog-pages.json").read_text(encoding="utf-8"))


def tree_url(store):
    return f"{ROOT}{store.store_id}/categories/"


def products_url(store, root, page=1, size=2):
    return f"{tree_url(store)}{root}/products/?page={page}&per_page={size}"


def category(root, parent=None, children=()):
    return {"id": root, "parent_id": parent, "children": list(children)}


def envelope(root, count, *rows, available=0):
    return {"count": count, "count_available": available,
            "categories": [{"id": root, "count": count}], "results": list(rows)}


def provider_at(clock, responses):
    transport = ReplayTransport({("GET", url): replay_json(*response) for url, response in responses.items()})
    http = HttpClient(transport, clock, MemoryPauseStore())
    return ZakazProvider(http, clock), transport


@pytest.mark.parametrize("chain", ZAKAZ_CHAINS)
async def test_catalog_supports_every_zakaz_chain(chain, clock, recorded):
    catalog = json.loads((FIXTURES / "catalog.json").read_text(encoding="utf-8"))
    store_id = next(row["id"] for row in catalog if row["retail_chain"] == chain)
    store = replace(METRO, chain=chain, store_id=store_id)
    root = f"special-offers-{chain}"
    sample = recorded["metro"]["first"]["results"][0]
    row = dict(sample, category_id=root, parent_category_id=root,
               web_url=sample["web_url"].replace("metro.zakaz.ua", f"{chain}.zakaz.ua"))
    provider, _ = provider_at(clock, {
        tree_url(store): (200, [category(root)]),
        products_url(store, root): (200, envelope(root, 1, row, available=1)),
    })
    page = await run_with_clock(provider.catalog_page(store, None, 2), clock)
    assert page.next_cursor is None
    assert (page.root, page.root_total, page.root_done, page.total) == (root, 1, True, None)
    assert [(offer.product_key, offer.scope_id) for offer in page.offers] == [(f"{chain}:{row['ean']}", store.store_id)]


@pytest.fixture
def sections():
    return json.loads((FIXTURES / "selected-pages.json").read_text(encoding="utf-8"))


async def test_direct_group_only_reads_verified_sections_and_resumes_with_the_same_selection(clock, sections):
    store = replace(METRO, chain="auchan", store_id="48246415")
    first, last = sections["milk"]["results"]
    root, leaf = first["parent_category_id"], first["category_id"]
    plant = "vegetable-milk-auchan"
    milk = category("milk-auchan", root, [category(leaf, "milk-auchan"), category(plant, "milk-auchan")])
    tree = [category(root, children=[milk]), category("for-animals-auchan"), category("new-mixed-auchan")]
    # Першу й останню картки з 33 зведено у дві однорядкові сторінки.
    chosen = frozenset({leaf, "uht-milk-auchan"})
    provider, transport = provider_at(clock, {
        tree_url(store): (200, tree),
        products_url(store, leaf, size=1): (200, envelope(leaf, 2, first, available=1)),
    })
    start = await run_with_clock(provider.catalog_page(store, None, 1, selected_categories=chosen), clock)
    assert (start.root, start.root_done, start.offers[0].price) == (leaf, False, Decimal("59.90"))
    assert transport.requests == [("GET", tree_url(store)), ("GET", products_url(store, leaf, size=1))]
    second = products_url(store, leaf, 2, 1)
    resumed, transport = provider_at(clock, {second: (200, envelope(leaf, 2, last, available=1))})
    for changed in (None, frozenset({leaf}), frozenset({leaf, plant})):
        with pytest.raises(ProviderError, match="format_changed"):
            await resumed.catalog_page(store, start.next_cursor, 1, selected_categories=changed)
    final = await run_with_clock(resumed.catalog_page(store, start.next_cursor, 1, selected_categories=chosen), clock)
    assert final.next_cursor is None and final.root_done
    assert (final.offers[0].category, final.offers[0].stock, final.offers[0].price) == (
        leaf, "out_of_stock", Decimal("65.50"),
    )
    assert transport.requests == [("GET", second)]


@pytest.mark.parametrize("unverified", [False, True])
async def test_selected_parent_is_read_once_only_if_all_children_are_selected(clock, unverified):
    root, child, next_root = "cheese-metro", "pickled-cheese-metro", "rice-metro"
    children = [category(child, root)]
    if unverified:
        children.append(category("new-unverified", root))
    tree = [category(root, children=children), category(next_root), category("bakery-metro")]
    chosen = frozenset({root, child, next_root})
    first = child if unverified else root
    empty = (200, {"count": 0, "categories": [], "results": []})
    provider, transport = provider_at(clock, {
        tree_url(METRO): (200, tree), products_url(METRO, first): empty, products_url(METRO, next_root): empty,
    })
    page = await run_with_clock(provider.catalog_page(METRO, None, 2, selected_categories=chosen), clock)
    final = await run_with_clock(provider.catalog_page(METRO, page.next_cursor, 2, selected_categories=chosen), clock)
    assert (page.root, final.root, final.next_cursor) == (first, next_root, None)
    assert transport.requests == [("GET", tree_url(METRO)), ("GET", products_url(METRO, first)),
                                  ("GET", products_url(METRO, next_root))]


@pytest.mark.parametrize("issue", ["empty", "absent", "duplicate", "bad_parent", "excluded"])
async def test_unknown_or_empty_selection_never_falls_back_to_store(clock, issue):
    root, key = "for-animals-metro", "food-cat-metro"
    tree = [category(root, children=[category(key, "moved" if issue == "bad_parent" else root)])]
    if issue == "duplicate":
        tree.append(category("other", children=[category(key, "other")]))
    chosen = frozenset() if issue == "empty" else frozenset({"other" if issue == "absent" else key})
    excluded = frozenset({root}) if issue == "excluded" else frozenset()
    provider, transport = provider_at(clock, {tree_url(METRO): (200, tree)})
    reason = "format_changed" if issue in ("duplicate", "bad_parent") else "empty_scope"
    with pytest.raises(ProviderError, match=reason):
        await provider.catalog_page(METRO, None, 2, excluded_roots=excluded, selected_categories=chosen)
    assert transport.requests == ([] if issue == "empty" else [("GET", tree_url(METRO))])


@pytest.mark.parametrize("mismatch", [None, "category_id", "parent_category_id"])
async def test_direct_feed_keeps_sold_out_and_invalid_rows_and_rejects_mixed_codes(clock, sections, mismatch):
    store = replace(METRO, chain="masterzoo", store_id="482917587")
    first = sections["feed_first"]["results"][0]
    root, leaf = first["parent_category_id"], first["category_id"]
    chosen = frozenset({leaf})
    if mismatch:
        first[mismatch] = "dogs-masterzoo"
    tree = [category(root, children=[category(leaf, root)])]
    provider, transport = provider_at(clock, {
        tree_url(store): (200, tree),
        products_url(store, leaf, size=3): (200, envelope(leaf, 3, first, *sections["feed_last"]["results"],
                                                        available=1)),
    })
    query = provider.catalog_page(store, None, 3, selected_categories=chosen)
    if mismatch:
        with pytest.raises(ProviderError, match="format_changed"):
            await run_with_clock(query, clock)
    else:
        page = await run_with_clock(query, clock)
        assert [offer.stock for offer in page.offers] == ["in_stock", "out_of_stock"]
        assert page.skipped == (CatalogSkip("masterzoo02700000072400", leaf, "invalid_row"),)
        assert (page.row_count, page.root_total, page.next_cursor) == (3, 3, None)
    assert transport.requests == [("GET", tree_url(store)), ("GET", products_url(store, leaf, size=3))]


async def test_metro_reads_all_root_rows_and_resumes_without_redownloading_tree(clock, recorded):
    first = recorded["metro"]["first"]["results"][0]
    last = recorded["metro"]["last"]["results"][0]
    unpriced = dict(first, ean="raw-unpriced", price=None)
    invalid = dict(first, ean="raw-invalid", price=0)
    unknown_stock = {k: v for k, v in first.items() if k not in ("in_stock", "available_for_cart", "verbose_stock")}
    duplicate = dict(unknown_stock, category_id=CHILD, parent_category_id=NEW_YEAR)
    source_tree = [category(SPECIAL), category(NEW_YEAR, children=[category(CHILD, NEW_YEAR)])]
    # Компактний відтворюваний маршрут: реальні крайні картки, змінені лічильники й рядки для сценаріїв.
    provider, first_transport = provider_at(clock, {
        tree_url(METRO): (200, source_tree),
        products_url(METRO, SPECIAL, size=3): (200, envelope(SPECIAL, 4, last, unpriced, invalid)),
    })
    page = await run_with_clock(provider.catalog_page(METRO, None, 3), clock)
    assert (page.root, page.root_total, page.root_done, page.total, page.row_count) == (SPECIAL, 4, False, None, 3)
    assert [(o.product_id, o.stock, o.price) for o in page.offers] == [(last["ean"], "out_of_stock", Decimal("699.00"))]
    assert page.skipped == (CatalogSkip("raw-unpriced", SPECIAL, "no_price"),
                            CatalogSkip("raw-invalid", SPECIAL, "invalid_price"))
    assert first_transport.requests == [("GET", tree_url(METRO)), ("GET", products_url(METRO, SPECIAL, size=3))]

    restarted, transport = provider_at(clock, {
        products_url(METRO, SPECIAL, 2, 3): (200, envelope(SPECIAL, 4, first, available=4)),
        products_url(METRO, NEW_YEAR, size=3): (200, envelope(NEW_YEAR, 1, duplicate)),
    })
    terminal_root = await run_with_clock(restarted.catalog_page(METRO, page.next_cursor, 3), clock)
    assert (terminal_root.root, terminal_root.root_total, terminal_root.root_done) == (SPECIAL, 4, True)
    assert terminal_root.offers[0].price == Decimal("199.00")
    assert terminal_root.offers[0].old_price == Decimal("229.00")
    final = await run_with_clock(restarted.catalog_page(METRO, terminal_root.next_cursor, 3), clock)
    assert (final.root, final.root_total, final.root_done, final.total, final.next_cursor) == (NEW_YEAR, 1, True, None, None)
    reused, = final.offers
    assert (reused.product_key, reused.stock, reused.category) == (terminal_root.offers[0].product_key, "unknown", CHILD)
    assert transport.requests == [("GET", products_url(METRO, SPECIAL, 2, 3)), ("GET", products_url(METRO, NEW_YEAR, size=3))]


async def test_d13_does_not_request_excluded_root_and_binds_cursor_to_policy(clock, recorded):
    sample = recorded["biotus"]["first_and_last"]["results"][0]
    root = "face-and-body-cosmetics-biotus"
    excluded = frozenset({"vitamins-biotus"})
    provider, transport = provider_at(clock, {
        tree_url(BIOTUS): (200, [category("vitamins-biotus"), category(root)]),
        products_url(BIOTUS, root, size=1): (200, envelope(root, 2, sample)),
        products_url(BIOTUS, root, 2, 1): (200, {"count": 2, "count_available": 0, "categories": [],
                                               "results": [dict(sample, ean="other", category_id=root)]}),
    })
    first = await run_with_clock(provider.catalog_page(BIOTUS, None, 1, excluded_roots=excluded), clock)
    for store, limit, policy in [(BIOTUS, 1, frozenset()), (replace(BIOTUS, store_id="other"), 1, excluded),
                                 (replace(BIOTUS, chain="metro"), 1, excluded), (BIOTUS, 2, excluded)]:
        with pytest.raises(ProviderError, match="format_changed"):
            await provider.catalog_page(store, first.next_cursor, limit, excluded_roots=policy)
    last = await run_with_clock(provider.catalog_page(BIOTUS, first.next_cursor, 1, excluded_roots=excluded), clock)
    assert (last.root, last.root_total, last.root_done, last.next_cursor) == (root, 2, True, None)
    assert transport.requests == [("GET", tree_url(BIOTUS)), ("GET", products_url(BIOTUS, root, size=1)),
                                  ("GET", products_url(BIOTUS, root, 2, 1))]


async def test_excluded_branch_can_be_absent_from_one_store_without_hiding_unknown_roots(clock, recorded):
    store_row = recorded["metro"]["first"]["results"][0]
    provider, transport = provider_at(clock, {
        tree_url(METRO): (200, [category(SPECIAL), category(NEW_YEAR)]),
        products_url(METRO, NEW_YEAR): (200, envelope(NEW_YEAR, 1, store_row)),
    })
    excluded = frozenset({SPECIAL, "for-animals-metro"})
    page = await run_with_clock(provider.catalog_page(METRO, None, 2, excluded_roots=excluded), clock)
    assert page.root == NEW_YEAR and page.next_cursor is None and page.row_count == 1
    assert transport.requests == [("GET", tree_url(METRO)), ("GET", products_url(METRO, NEW_YEAR))]


async def test_all_present_roots_excluded_is_not_a_broken_format_or_a_successful_empty_store(clock):
    provider, transport = provider_at(clock, {tree_url(METRO): (200, [category(SPECIAL)])})
    with pytest.raises(ProviderError, match="empty_scope"):
        await provider.catalog_page(METRO, None, 2, excluded_roots=frozenset({SPECIAL}))
    assert transport.requests == [("GET", tree_url(METRO))]


@pytest.mark.parametrize("roots,excluded", [
    ([], frozenset()),
    ([category(SPECIAL), category(SPECIAL)], frozenset()),
    ([category(SPECIAL, children=[category(SPECIAL, SPECIAL)])], frozenset()),
    ([category(SPECIAL, children=[category(CHILD, SPECIAL)])], frozenset({CHILD})),
])
async def test_malformed_tree_does_not_request_products(clock, roots, excluded):
    provider, transport = provider_at(clock, {tree_url(METRO): (200, roots)})
    with pytest.raises(ProviderError, match="format_changed"):
        await provider.catalog_page(METRO, None, 2, excluded_roots=excluded)
    assert transport.requests == [("GET", tree_url(METRO))]


@pytest.mark.parametrize("failure,kind", [
    ("cycle", "format_changed"), ("short", "format_changed"), ("changed_count", "format_changed"),
    ("wrong_root", "format_changed"), ("wrong_chain", "format_changed"), ("wrong_store", "format_changed"),
    ("missing_sku", "format_changed"), ("duplicate_sku", "format_changed"),
    ("blocked", "paused"), ("server", "unavailable"),
])
async def test_bad_pages_stop_without_advancing_or_falling_back(clock, recorded, failure, kind):
    first = recorded["metro"]["first"]["results"][0]
    last = recorded["metro"]["last"]["results"][0]
    a, b = dict(first, ean="a"), dict(first, ean="b")
    c, d = dict(last, ean="c"), dict(last, ean="d")
    good = envelope(SPECIAL, 6, dict(last, ean="e"), dict(last, ean="f"))
    status, bad = {
        "cycle": (200, envelope(SPECIAL, 6, dict(b, price=1), dict(a, in_stock=False))),
        "short": (200, envelope(SPECIAL, 6)),
        "changed_count": (200, envelope(SPECIAL, 5, c)),
        "wrong_root": (200, envelope(NEW_YEAR, 6, c, d)),
        "wrong_chain": (200, dict(good, retail_chain="novus")),
        "wrong_store": (200, dict(good, store_id="987654321")),
        "missing_sku": (200, envelope(SPECIAL, 6, c, dict(d, ean=None))),
        "duplicate_sku": (200, envelope(SPECIAL, 6, c, c)),
        "blocked": (403, {}),
        "server": (503, {}),
    }[failure]
    provider, transport = provider_at(clock, {
        tree_url(METRO): (200, [category(SPECIAL), category(NEW_YEAR)]),
        products_url(METRO, SPECIAL): (200, envelope(SPECIAL, 6, a, b)),
        products_url(METRO, SPECIAL, 2): (200, envelope(SPECIAL, 6, c, d)),
        products_url(METRO, SPECIAL, 3): (status, bad),
    })
    first = await run_with_clock(provider.catalog_page(METRO, None, 2), clock)
    second = await run_with_clock(provider.catalog_page(METRO, first.next_cursor, 2), clock)
    with pytest.raises(ProviderError, match=kind):
        await run_with_clock(provider.catalog_page(METRO, second.next_cursor, 2), clock)
    assert transport.requests[2:] == [("GET", products_url(METRO, SPECIAL, 2)), ("GET", products_url(METRO, SPECIAL, 3))]


async def test_catalog_challenge_pauses_without_using_ordinary_search_browser(clock):
    key = "GET", tree_url(METRO)
    transport = ReplayTransport({key: HttpResponse(403, b"", {"cf-mitigated": "challenge"})})
    browser = ReplayTransport({})
    http = HttpClient(transport, clock, MemoryPauseStore(), browser=browser)
    provider = ZakazProvider(http, clock)

    with pytest.raises(ProviderError, match="paused") as error:
        await provider.catalog_page(METRO, None, 2)
    assert error.value.until > clock.now()
    assert transport.requests == [key]
    assert browser.requests == []


async def test_zero_count_root_does_not_signal_route_end(clock, recorded):
    row = recorded["metro"]["first"]["results"][0]
    provider, _ = provider_at(clock, {
        tree_url(METRO): (200, [category(NEW_YEAR), category(SPECIAL)]),
        products_url(METRO, NEW_YEAR, size=100): (200, {"count": 0, "categories": [], "results": []}),
        products_url(METRO, SPECIAL, size=100): (200, envelope(SPECIAL, 1, row, available=1)),
    })
    empty = await run_with_clock(provider.catalog_page(METRO, None, 101), clock)
    assert (empty.root, empty.root_total, empty.root_done, empty.row_count) == (NEW_YEAR, 0, True, 0)
    final = await run_with_clock(provider.catalog_page(METRO, empty.next_cursor, 100), clock)
    assert (final.root, final.root_done, final.next_cursor) == (SPECIAL, True, None)
