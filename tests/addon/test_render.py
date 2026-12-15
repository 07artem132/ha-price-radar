from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

from PIL import Image

from price_radar.app.analysis import PricePoint
from price_radar.app.render import render_card, render_chart

TODAY = date(2026, 12, 15)
TITLE = "Ґрунтовий ґатунок: їжак і євро-сир"


def point(age: int, price: str, old_price: str | None = None) -> PricePoint:
    return {"day": TODAY - timedelta(days=age), "price": Decimal(price),
            "old_price": Decimal(old_price) if old_price is not None else None}


def assert_png(data: bytes, size: tuple[int, int]) -> None:
    with Image.open(BytesIO(data)) as image:
        assert image.format == "PNG"
        assert image.size == size
        image.verify()


def deal(title: str = TITLE) -> dict:
    place = "\nСільпо, вул. Хрещатик, 1 (0.85 км)"
    return {
        "id": "silpo:42@7@54.90", "watch_id": 1, "chain_name": "Сільпо",
        "habitual": False, "purchase": None,
        "offer": {"product_key": "silpo:42", "store_id": "7", "title": title, "price": 54.90,
                  "old_price": 69.90, "stock": "running_out"},
        "evaluation": {"verdict": "fake", "real_pct": -10.0, "claimed_pct": 21.5,
                       "ref_price": 49.90, "pre_promo_min": 49.90},
        "message": f"{title} — онлайн-ціна 54.90 ₴{place}",
        "message_parts": [{"style": "bold", "text": f"{title} — онлайн-ціна 54.90 ₴"},
                          {"style": "plain", "text": place}],
    }


def test_price_chart_shows_hike_before_promotion():
    history = ([point(age, "49.90") for age in range(70, 10, -1)]
               + [point(age, "69.90") for age in range(10, 0, -1)]
               + [point(0, "54.90", "69.90")])
    chart = render_chart(history, today=TODAY, days=90,
                         ref_price=Decimal("49.90"), pre_promo_min=Decimal("49.90"))
    assert_png(chart, (800, 400))
    assert chart != render_chart(history[:-1] + [point(0, "54.90")], today=TODAY, days=90,
                                 ref_price=Decimal("49.90"), pre_promo_min=Decimal("49.90"))
    assert chart != render_chart(history, today=TODAY, days=90, ref_price=None, pre_promo_min=None)


def test_price_chart_uses_only_requested_days_with_short_history():
    history = [point(age, "24.50") for age in range(4, -1, -1)]
    chart = render_chart(history, today=TODAY, days=14, ref_price=None, pre_promo_min=None)
    assert_png(chart, (800, 400))
    assert chart == render_chart([point(14, "90.00"), *history, point(-1, "0.99")], today=TODAY,
                                 days=14, ref_price=None, pre_promo_min=None)


def test_fake_card_shows_photo_and_ninety_day_price_history():
    history = [point(89, "49.90"), point(10, "69.90"), point(0, "54.90", "69.90")]
    payload = deal()
    with BytesIO() as output, Image.new("RGB", (300, 100), "blue") as image:
        image.save(output, "JPEG")
        photo = output.getvalue()
    card = render_card(payload, history, photo, today=TODAY)
    assert_png(card, (800, 420))
    assert card != render_card(payload, history, None, today=TODAY)
    assert card != render_card(payload, [history[0], history[-1]], photo, today=TODAY)
    assert card == render_card(payload, [point(90, "99.00"), *history, point(-1, "1.00")], photo, today=TODAY)
    assert card != render_card({**payload, "evaluation": {**payload["evaluation"], "verdict": "good"}},
                               history, photo, today=TODAY)


def test_card_keeps_the_distance_when_truncating_a_long_address():
    payload = {**deal(), "store_address": "вулиця " + "Хрещатик " * 20, "distance_km": 0.85}
    assert render_card(payload, [], None, today=TODAY) != render_card(
        {**payload, "distance_km": 1.15}, [], None, today=TODAY,
    )


def test_card_renders_saved_location_from_legacy_snapshots():
    payload = deal()
    assert render_card(payload, [], None, today=TODAY) == render_card(
        {**payload, "store_address": "вул. Хрещатик, 1", "distance_km": 0.85}, [], None, today=TODAY,
    )


def test_card_renders_distinct_ukrainian_glyphs_not_missing_boxes():
    # Одна літера на тому самому місці: для відсутніх гліфів утворювався б той самий прямокутник.
    glyphs = "ҐґєєїіЄЇІ"
    cards = {render_card(deal(letter), [], None, today=TODAY) for letter in glyphs}
    assert len(cards) == len(set(glyphs))
    assert cards.isdisjoint(render_card(deal(title), [], None, today=TODAY) for title in ("", "\U0010ffff"))
    assert_png(render_card(deal(), [], None, today=TODAY), (800, 420))
