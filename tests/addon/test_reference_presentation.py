from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from io import BytesIO

from PIL import Image

from price_radar.app.analysis import Evaluation, describe_reference
from price_radar.app.reference.presentation import chart_reference
from price_radar.app.render import render_chart

from test_render import TODAY, assert_png, point


def series(source, scope, kind, price, ages=range(1, 15), *, chain="metro", region="Київ"):
    return {"source": source, "chain": chain, "source_scope": scope, "price_kind": kind, "region": region,
            "points": [{"day": TODAY - timedelta(days=age), "price": Decimal(price)} for age in ages]}


def test_reference_median_uses_one_branch_kind_and_previous_90_days_only():
    own = Evaluation("fake", ("short_history",), ("Власне пояснення",), Decimal(-10),
                     Decimal(100), Decimal(90), Decimal(100), Decimal(-20), Decimal(15), 3)
    retail = series("minfin", "branch:001", "retail", "81.50", [*range(1, 14), 90])
    retail["points"] += [{"day": TODAY, "price": Decimal("1000")},
                         {"day": TODAY - timedelta(days=91), "price": Decimal("1000")}]
    wholesale = series("minfin", "branch:002", "wholesale", "60.12", range(1, 17))
    other_chain = series("pereplata", "city:kyiv", "regular", "15.00", range(1, 30), chain="silpo")
    for candidates, chosen, amount, days, label in (
        ([retail, other_chain], retail, Decimal("81.50"), 14, "філія 001; роздріб"),
        ([retail, wholesale, other_chain], wholesale, Decimal("60.12"), 16, "філія 002; гурт"),
    ):
        result = describe_reference(own, candidates, chain="metro", today=TODAY)
        assert result.reference == {
            **{key: chosen[key] for key in ("source", "chain", "region", "source_scope", "price_kind")},
            "median_90d": amount, "days": days,
        }
        assert result.reasons[-1] == f"Довідково: за даними Minfin звична ціна в METRO — {amount} ₴ (Київ, {label})"
        assert replace(result, reference=None, reasons=result.reasons[:-1]) == own
    mature = replace(own, history_days=14)
    sparse = series("minfin", "branch:001", "retail", "81.50", range(1, 14))
    assert describe_reference(mature, [wholesale], chain="metro", today=TODAY) is mature
    assert describe_reference(own, [sparse, other_chain], chain="metro", today=TODAY) is own
    unknown = series("minfin", "unknown", "unknown", "60.12", region=None)
    assert describe_reference(own, [unknown], chain="metro", today=TODAY).reasons[-1].endswith(
        "(магазин джерела невідомий; вид ціни невідомий)"
    )


def test_chart_uses_at_most_two_separate_series_with_distinct_legends_and_no_data_keeps_png():
    dated = series("minfin", "branch:001", "retail", "75", [8, 7, 3])
    second = series("minfin", "branch:002", "retail", "85", [8, 7, 3])
    pereplata = series("pereplata", "city:kyiv", "unknown", "65", [8, 7, 3])
    other = series("minfin", "branch:001", "retail", "79", [8, 7, 3], chain="silpo")
    window = {"start": TODAY - timedelta(days=13), "end": TODAY, "chain": "metro"}
    chosen = chart_reference([other, pereplata, dated], **window)
    assert [row.label for row in chosen] == ["Minfin · METRO (довідково)", "Pereplata · METRO (довідково)"]
    branches = chart_reference([other, pereplata, dated, second], **window)
    assert [row.label for row in branches] == [
        "Minfin · METRO (довідково) — Київ, філія 001; роздріб",
        "Minfin · METRO (довідково) — Київ, філія 002; роздріб",
    ]
    assert [day for day, _ in branches[0].points] == [TODAY - timedelta(days=age) for age in (8, 7, 3)]
    own = [point(10, "99.99"), point(0, "60")]
    options = {"today": TODAY, "days": 14, "ref_price": None, "pre_promo_min": None, "chain": "metro"}
    default = render_chart(own, **options)
    assert default == render_chart(own, reference=[], **options)
    assert default == render_chart(own, reference=[series("minfin", "unknown", "unknown", "100", [15])], **options)
    mixed = render_chart(own, reference=[dated, pereplata], **options)
    assert mixed == render_chart(own, reference=[dated, pereplata, other], **options)
    assert mixed != default
    assert_png(mixed, (800, 400))
    only_reference = render_chart([], reference=[dated], **options)
    assert_png(only_reference, (800, 400))
    with Image.open(BytesIO(only_reference)) as png:
        # A connected pair is dashed; an interval with no known observations stays unconnected.
        shade = png.getpixel((345, 204))
        assert shade != (255, 255, 255)
        adjacent = [png.getpixel((x, 204)) for x in range(350, 385)]
        assert shade in adjacent and any(pixel != shade for pixel in adjacent)
        assert all(png.getpixel((x, 204)) != shade for x in range(407, 560))
