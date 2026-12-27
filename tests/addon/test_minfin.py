from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import aiohttp
import pytest
from aiohttp import web
from yarl import URL

from price_radar.app.http import AiohttpTransport, HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.providers.base import ProviderError
from price_radar.app.reference.minfin import MinfinSource, ROOT

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/providers/minfin"
HOST = "https://index.minfin.com.ua"
DAIRY = ROOT + "dairy/"
GROUP = DAIRY + "milk/milk/"
YAGOTYN = DAIRY + (
    "milk/?k=%D0%BC%D0%BE%D0%BB%D0%BE%D0%BA%D0%BE%3D%D1%8F%D0%B3%D0%BE%D1%82%D0%B8%D0%BD%D1%81%D0%BA%D0%BE%D0%B5"
    "%3D%3D26+900%D0%BC%D0%BB"
)
PROSTONASHE = DAIRY + (
    "milk/?k=%D0%BC%D0%BE%D0%BB%D0%BE%D0%BA%D0%BE%3D%D0%BF%D1%80%D0%BE%D1%81%D1%82%D0%BE%D0%BD%D0%B0%D1%88%D0%B5"
    "%3D%3D1+900%D0%BC%D0%BB"
)
GRAPH = HOST + "/markets/wares/prods/svg.new.php?"
GRAPH_QUERY = (
    "c=%D0%BC%D0%BE%D0%BB%D0%BE%D1%87%D0%BD%D1%8B%D0%B5&g=%D0%BC%D0%BE%D0%BB%D0%BE%D0%BA%D0%BE&w=&k="
)
DAILY_FLAGS = "&daily=1&shop=1&average=1"
YAGOTYN_SVG = GRAPH + GRAPH_QUERY + "%EC%EE%EB%EE%EA%EE%3D%FF%E3%EE%F2%E8%ED%F1%EA%EE%E5%3D%3D26+900%EC%EB" + DAILY_FLAGS
PROSTONASHE_JAN = (
    GRAPH + "month=2025-01&" + GRAPH_QUERY
    + "%EC%EE%EB%EE%EA%EE%3D%EF%F0%EE%F1%F2%EE%ED%E0%F8%E5%3D%3D1+900%EC%EB" + DAILY_FLAGS
)


def recorded(name, old=b"", new=b""):
    body = (FIXTURES / name).read_bytes()
    return HttpResponse(200, body.replace(old, new) if old else body, {})


def source(clock, responses):
    transport = ReplayTransport({("GET", url): reply for url, reply in responses.items()})
    return MinfinSource(HttpClient(transport, clock, MemoryPauseStore()), clock)


async def test_category_without_direct_products_fails_closed(clock):
    minfin = source(clock, {ROOT: recorded("root.html"), DAIRY: recorded("category.html")})
    assert await minfin.categories() == [DAIRY]
    clock.advance(timedelta(seconds=1))
    with pytest.raises(ProviderError, match="format_changed"):
        await minfin.products(DAIRY)
    with pytest.raises(ValueError, match="URL"):
        await minfin.products(GROUP)


async def test_category_with_direct_links_ignores_group_and_foreign_products(clock):
    # Test variation, not a recorded category response: the actual direct links
    # are currently found on a subgroup, not on the category expected by D2.
    group = (FIXTURES / "group.html").read_bytes()
    group += b'''\n<a href="/ua/markets/wares/prods/dairy/milk/milk/">Group</a>
<a href="https://example.test/ua/markets/wares/prods/dairy/milk/?k=foreign">Foreign</a>
<a href="/ua/markets/wares/prods/grocery/milk/?k=foreign-category">Another category</a>'''
    minfin = source(clock, {DAIRY: HttpResponse(200, group, {})})
    assert await minfin.products(DAIRY) == [PROSTONASHE, YAGOTYN]


async def test_product_claims_and_svg_keep_same_chain_and_exact_query(clock):
    minfin = source(clock, {YAGOTYN: recorded("yagotyn.html"), YAGOTYN_SVG: recorded("yagotyn.svg")})
    product = await minfin.product(YAGOTYN)
    assert product.gtins == {
        "auchan": "4823005209379", "megamarket": "4823005209379",
        "metro": "4823005203865", "novus": "4823005203865",
    }
    assert product.gtins["auchan"] != product.gtins["metro"]
    clock.advance(timedelta(seconds=1))
    rows = await minfin.daily(product)
    assert {row.day for row in rows} == {date(2026, 11, 5), date(2026, 12, 13)}
    assert {row.chain: row.price for row in rows if row.day == date(2026, 12, 13)} == {
        "megamarket": Decimal("63.00"), "metro": Decimal("71.24"), "novus": Decimal("69.99"),
    }
    assert rows[-1].source_url == YAGOTYN
    assert (rows[-1].promo, rows[-1].old_price, rows[-1].region) == ("unknown", None, None)
    assert rows[-1].fetched_at == clock.now()


async def test_minfin_svg_wire_request_preserves_original_encoded_query(clock, socket_enabled):
    async def request_path(request):
        return web.Response(text=request.raw_path)

    app = web.Application()
    app.router.add_get("/graph", request_path)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        # Query escapes such as %3D must survive AiohttpTransport's URL handling.
        raw = "/graph?" + PROSTONASHE_JAN.split("?", 1)[1] + "&escaped=%2F"
        async with aiohttp.ClientSession() as session:
            http = HttpClient(AiohttpTransport(session), clock, MemoryPauseStore())
            result = await http.request("GET", URL(f"http://127.0.0.1:{port}{raw}", encoded=True))
        assert result.body.decode() == raw
    finally:
        await runner.cleanup()


async def test_month_query_and_trailing_blank_dont_assign_current_gtin_to_old_prices(clock):
    minfin = source(clock, {PROSTONASHE: recorded("prostonashe.html"), PROSTONASHE_JAN: recorded("prostonashe.svg")})
    product = await minfin.product(PROSTONASHE)
    assert product.gtins == {"megamarket": "4820226167730"}
    clock.advance(timedelta(seconds=1))
    rows = await minfin.daily(product, month=date(2025, 1, 1))
    assert [(row.chain, row.day, row.price) for row in rows] == [
        ("megamarket", date(2025, 1, 1), Decimal("48.00")),
        ("metro", date(2025, 1, 1), Decimal("46.38")),
    ]
    assert not hasattr(rows[0], "gtin")  # current retailer link is not evidence of the historical GTIN


async def test_specified_missing_price_and_unknown_column_keep_positions(clock):
    fixture = recorded("yagotyn.svg", b"68,87 62,40 78,50 67,60 66,99", b"87,16  99,00 81,00 81,49")
    fixture = HttpResponse(200, fixture.body.replace("средняя".encode(), b"Unknown retail label"), {})
    minfin = source(clock, {YAGOTYN: recorded("yagotyn.html"), YAGOTYN_SVG: fixture})
    product = await minfin.product(YAGOTYN)
    clock.advance(timedelta(seconds=1))
    rows = await minfin.daily(product)
    assert {row.chain: row.price for row in rows if row.day == date(2026, 11, 5)} == {
        "megamarket": Decimal("99.00"), "metro": Decimal("81.00"), "novus": Decimal("81.49"),
    }


async def test_invalid_checksum_and_conflicting_duplicate_cannot_enter_index(clock):
    fixture = recorded("yagotyn.html", b"04823005209379", b"04823005209378")
    # A separate METRO GTIN claim for the same card is ambiguous; ignore both.
    extra = (b"<tr><td class='wp-inner'><a href='https://metro.zakaz.ua/uk/products/item--04820226167730/'>"
             b"Metro</a></td></tr></table>")
    fixture = HttpResponse(200, fixture.body.replace(b"</table>", extra), {})
    product = await source(clock, {YAGOTYN: fixture}).product(YAGOTYN)
    assert product.gtins == {"novus": "4823005203865"}


async def test_changed_card_does_not_treat_monthly_graph_as_daily(clock):
    minfin = source(clock, {YAGOTYN: recorded("yagotyn.html", b"daily=1", b"daily=0")})
    with pytest.raises(ProviderError, match="format_changed"):
        await minfin.product(YAGOTYN)


@pytest.mark.parametrize("status", [403, 429])
async def test_source_honors_http_pause_without_browser_fallback(clock, status):
    response = HttpResponse(status, b"", {})
    plain = ReplayTransport({("GET", ROOT): response})
    browser = ReplayTransport({("GET", ROOT): recorded("root.html")})
    minfin = MinfinSource(HttpClient(plain, clock, MemoryPauseStore(), browser=browser), clock)
    for _ in range(2):
        with pytest.raises(ProviderError, match="paused"):
            await minfin.categories()
    assert plain.requests == [("GET", ROOT)]
    assert not browser.requests


@pytest.mark.parametrize(("old", "new"), [(b'id="hintbox"', b'id="other"'), (b"71,24 69,99", b"71,24"),
                                             (b"71,24 69,99", b"bad 69,99")])
async def test_changed_graph_markup_is_explicit(clock, old, new):
    minfin = source(clock, {YAGOTYN: recorded("yagotyn.html"), YAGOTYN_SVG: recorded("yagotyn.svg", old, new)})
    product = await minfin.product(YAGOTYN)
    clock.advance(timedelta(seconds=1))
    with pytest.raises(ProviderError, match="format_changed"):
        await minfin.daily(product)
