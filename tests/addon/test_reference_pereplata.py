from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from price_radar.app.clock import ManualClock
from price_radar.app.http import HostPaused, HttpClient, HttpResponse, MemoryPauseStore, ReplayTransport
from price_radar.app.reference.pereplata import fetch_pereplata, parse_pereplata, pereplata_query

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/reference/pereplata"
ROOT = "https://pereplata.com.ua/ai/ean/4823005209379"
GTIN = "4823005209379"
KYIV_TEXT = (FIXTURES / "kyiv.txt").read_text(encoding="utf-8")
LVIV_TEXT = (FIXTURES / "lviv.txt").read_text(encoding="utf-8")
CAPTURED = datetime(2026, 12, 26, 11, 54, 7, tzinfo=UTC)


def test_pereplata_query_normalizes_upca_but_rejects_zero_placeholder():
    assert pereplata_query("036000291452", None).gtin == "0036000291452"
    with pytest.raises(ValueError, match="GTIN-13"):
        pereplata_query("0000000000000", None)


async def replay(url, gtin, city, body, received=CAPTURED):
    clock = ManualClock(received)
    transport = ReplayTransport({("GET", url): HttpResponse(200, body.encode(), {"Content-Type": "text/plain"})})
    http = HttpClient(transport, clock, MemoryPauseStore())
    return await fetch_pereplata(http, clock, pereplata_query(gtin, city))


@pytest.mark.parametrize(("status", "headers"), [(403, {"cf-mitigated": "challenge"}), (429, {})])
async def test_blocked_pereplata_does_not_repeat_or_open_browser(status, headers):
    query = pereplata_query(GTIN, "Київ")
    request = ("GET", query.url)
    clock = ManualClock(CAPTURED)
    direct = ReplayTransport({request: HttpResponse(status, b"", headers)})
    browser = ReplayTransport({request: HttpResponse(200, KYIV_TEXT.encode(), {})})
    http = HttpClient(direct, clock, MemoryPauseStore(), browser=browser)

    for _ in range(2):
        with pytest.raises(HostPaused):
            await fetch_pereplata(http, clock, query)

    assert direct.requests == [request]
    assert not browser.requests


async def test_two_live_cities_preserve_geography_and_ignore_fallback_and_bulk_prices():
    kyiv = await replay(ROOT + "?city=kyiv", "0" + GTIN, "Київ", KYIV_TEXT)
    lviv = await replay(ROOT + "?city=lviv", GTIN, "Львів", LVIV_TEXT)
    kyiv_rows = {point.chain: point for point in kyiv.points}
    lviv_rows = {point.chain: point for point in lviv.points}
    assert set(kyiv_rows) == {"ekomarket", "fozzy", "epicentr", "silpo"}
    assert set(lviv_rows) == {"auchan", "silpo"}
    assert [(diag.reason, diag.chain) for diag in kyiv.diagnostics] == [("foreign_price", "VARUS")]
    assert [(diag.reason, diag.chain) for diag in lviv.diagnostics] == [("foreign_price", "Епіцентр")]
    a, b = kyiv_rows["silpo"], lviv_rows["silpo"]
    assert (a.source, a.gtin, a.price, a.promo, a.old_price, a.promo_until) == (
        "pereplata", GTIN, Decimal("71.49"), "no", None, None,
    )
    assert (a.region, b.region) == ("Київ", "Львів")
    assert a.key != b.key
    assert (a.source_url, b.source_url) == (ROOT + "?city=kyiv", ROOT + "?city=lviv")
    assert kyiv_rows["fozzy"].price == Decimal("68.49")
    promo = lviv_rows["auchan"]
    assert (promo.price, promo.old_price, promo.promo, promo.promo_until) == (
        Decimal("59.90"), Decimal("68.50"), "yes", date(2027, 1, 5),
    )


async def test_direct_and_archive_agree_on_day_of_repeated_update():
    url = ROOT + "?city=kyiv"
    body = KYIV_TEXT.split("- VARUS:", 1)[0].replace("26 грудня о 08:59", "16 грудня о 04:57") + (
        "- VARUS: 33,90 ₴ (акція до 7 січня, без акції 46,90 ₴)\n"
        "- Сільпо: 25,99 ₴ (акція, без акції 39,99 ₴)\n"
        "- Невідома мережа: 12,00 ₴\n"
        "Найнижча ціна за 30 днів: 23,70 ₴.\n"
    )
    normalized_query = pereplata_query(GTIN, "Київ")
    captures = []
    for capture_day in (16, 17):
        received = datetime(2026, 12, capture_day, 10, tzinfo=UTC)
        direct = await replay(url, GTIN, "Київ", body, received)
        archive = parse_pereplata(body, normalized_query, received)
        assert direct == archive
        varus, silpo = archive.points
        assert (varus.chain, varus.day, varus.fetched_at, varus.source_updated_at) == (
            "varus", date(2026, 12, 16), received, datetime(2026, 12, 16, 2, 57, tzinfo=UTC),
        )
        assert (varus.price, varus.old_price, varus.promo, varus.promo_until) == (
            Decimal("33.90"), Decimal("46.90"), "yes", date(2027, 1, 7),
        )
        assert (silpo.promo, silpo.old_price, silpo.promo_until) == ("yes", Decimal("39.99"), None)
        assert [(diag.reason, diag.chain) for diag in archive.diagnostics] == [("unknown_chain", "Невідома мережа")]
        captures.append({point.key for point in archive.points})
    # Два звернення не додають точку за 17.12 і не перетворюють мінімум або стару ціну на історію.
    assert captures[0] == captures[1]


@pytest.mark.parametrize(("header", "reason"), [
    ("", "missing_update"),
    ("Ціни оновлено 31 листопада о 08:59", "invalid_update"),
    ("Ціни оновлено 26 грудня о 99:59", "invalid_update"),
    ("Ціни оновлено 26 грудня о 15:59", "future_update"),
    ("Ціни оновлено 27 грудня 2026 року о 04:57", "future_update"),
    ("Ціни оновлено 24 грудня о 08:59", "stale_update"),
    ("Ціни оновлено 26 грудня о 08:59. Ціни оновлено 25 грудня о 08:59", "ambiguous_update"),
])
async def test_unreliable_update_never_becomes_a_price_day(header, reason):
    body = LVIV_TEXT.replace("Ціни оновлено 26 грудня о 08:59 за Києвом", header)
    body += "\nНайнижча ціна за 30 днів — 49,90 ₴.\n"
    direct = await replay(ROOT + "?city=lviv", GTIN, "Львів", body)
    assert direct == parse_pereplata(body, pereplata_query(GTIN, "Львів"), CAPTURED)
    assert direct.points == ()
    assert [diag.reason for diag in direct.diagnostics] == [reason]


async def test_new_year_uses_kyiv_day_and_unknown_city_uses_country_scope():
    received = datetime(2026, 12, 31, 22, 5, tzinfo=UTC)  # 1 січня за Києвом.
    body = LVIV_TEXT.replace("26 грудня о 08:59", "31 грудня о 23:59").replace("Мережі: місто Львів.", "")
    output = await replay(ROOT, GTIN, "Невідоме місто", body, received)
    auchan, silpo = output.points
    assert auchan.source_url == ROOT
    assert (auchan.region, silpo.region) == ("Україна", "Україна")
    assert (auchan.day, auchan.source_updated_at, auchan.promo_until) == (
        date(2026, 12, 31), datetime(2026, 12, 31, 21, 59, tzinfo=UTC), date(2027, 1, 5),
    )


async def test_date_only_update_and_promo_end_yesterday_do_not_shift_price_day():
    body = LVIV_TEXT.replace("26 грудня о 08:59 за Києвом", "26 грудня 2026 року")
    body = body.replace("до 5 січня", "до 25 грудня")
    result = await replay(ROOT + "?city=lviv", GTIN, "Львів", body)
    auchan, silpo = result.points
    assert (auchan.day, auchan.source_updated_at, auchan.promo_until) == (
        date(2026, 12, 26), None, date(2026, 12, 25),
    )
    assert silpo.day == auchan.day


async def test_unknown_price_condition_is_not_treated_as_unconditional_price():
    body = LVIV_TEXT.replace("- Сільпо: 71,49 ₴", "- Сільпо: 71,49 ₴ (ціна з карткою)")
    result = await replay(ROOT + "?city=lviv", GTIN, "Львів", body)
    assert [point.chain for point in result.points] == ["auchan"]
    assert [(diag.reason, diag.chain) for diag in result.diagnostics] == [
        ("foreign_price", "Епіцентр"), ("unknown_price_conditions", "Сільпо"),
    ]


@pytest.mark.parametrize(("body", "reason"), [
    (LVIV_TEXT.replace("штрихкод 4823005209379", "штрихкод 4820000195461"), "gtin_mismatch"),
    (LVIV_TEXT.replace("Мережі: місто Львів.", "Мережі: місто Київ."), "region_mismatch"),
    (LVIV_TEXT.replace("штрихкод 4823005209379", ""), "missing_gtin"),
    (LVIV_TEXT.replace("Мережі: місто Львів.", ""), "missing_region"),
])
async def test_unconfirmed_product_or_city_produces_no_facts(body, reason):
    result = await replay(ROOT + "?city=lviv", GTIN, "Львів", body)
    assert result.points == ()
    assert [diag.reason for diag in result.diagnostics] == [reason]


async def test_conflicting_chain_prices_do_not_pick_a_winner():
    body = LVIV_TEXT + "\n- Сільпо: 10,00 ₴\n- Сільпо: 71,49 ₴\n"
    result = await replay(ROOT + "?city=lviv", GTIN, "Львів", body)
    assert [point.chain for point in result.points] == ["auchan"]
    assert [(diag.reason, diag.chain) for diag in result.diagnostics] == [
        ("foreign_price", "Епіцентр"), ("conflicting_chain_prices", "silpo"),
    ]
