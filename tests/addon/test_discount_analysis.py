from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pytest

from price_radar.app.analysis import best_offer, evaluate
from price_radar.app.messages import deal_id, messages
from price_radar.app.personal_offers import PersonalOffer
from price_radar.app.providers.base import Offer, Store
from price_radar.app.settings import MIN_REAL_DISCOUNT, PolicyRegistry

TODAY = date(2025, 7, 1)
OFFER = Offer("metro", "42", "store", "123", "Сир 3*200г", Decimal(80),
              "https://metro.zakaz.ua/uk/products/123/", "in_stock", datetime(2025, 7, 1, tzinfo=UTC))


def history(*runs, end=1):
    result = []
    for count, price, old_price in reversed(runs):
        for offset in range(end, end + count):
            result.append({"day": TODAY - timedelta(days=offset), "price": Decimal(price),
                           "old_price": Decimal(old_price) if old_price is not None else None})
        end += count
    return result[::-1]


@pytest.mark.parametrize("runs,price,old,threshold,verdict,ref,real,claimed,required,score", [
    ([(60, 100, None)], 85, 140, 15, "great", 100, 15, 39.2857,
     {"lowest_90d", "inflated_old_price", "overstated_discount"}, .30),
    ([(60, 100, None)], 80, None, 15, "great", 100, 20, None, {"lowest_90d"}, .40),
    ([(60, 100, None)], 100, None, 0, "great", 100, 0, None, {"lowest_90d"}, 0),
    ([(60, 100, None)], 80, None, 100, "normal", 100, 20, None, {"lowest_90d"}, .40),
    ([(60, 100, None)], 95, 150, 0, "fake", 100, 5, 36.6667,
     {"inflated_old_price", "overstated_discount"}, .10),
    ([(60, 100, None)], 95, 150, 100, "fake", 100, 5, 36.6667,
     {"inflated_old_price", "overstated_discount"}, .10),
    ([(30, 120, None), (15, 129, None)], 109, 199, 10, "fake", 120, 9.1667, 45.2261,
     {"inflated_old_price", "overstated_discount"}, .183333),
    ([(60, 80, None), (14, 110, None)], 88, 110, 15, "fake", 80, -10, 20,
     {"price_hike_before_promo", "overstated_discount"}, 0),
    ([(10, 99, None), (50, 99, 150)], 99, 150, 15, "fake", 99, 0, 34,
     {"always_on_sale", "overstated_discount"}, 0),
    ([(13, 100, None)], 40, 160, 15, "normal", 100, 60, 75, {"short_history"}, 1),
    ([(14, 100, None)], 40, 160, 15, "great", 100, 60, 75, {"lowest_90d"}, 1),
    ([(1, 65, None), (45, 100, None)], 80, None, 15, "good", 100, 20, None, set(), .32),
])
def test_evaluate_own_history(runs, price, old, threshold, verdict, ref, real, claimed, required, score):
    points = history(*runs)
    offer = replace(OFFER, price=Decimal(price), old_price=Decimal(old) if old is not None else None)
    result = evaluate(offer, points, min_real_discount=threshold, today=TODAY)
    assert (result.verdict, result.ref_price, result.history_days) == (verdict, ref, len(points))
    assert float(result.real_pct) == pytest.approx(real, abs=.0001)
    if claimed is None:
        assert result.claimed_pct is None
        assert result.pre_promo_min is None
        assert ("падіння ціни без акції" in " ".join(result.reasons)) == (real > 0)
    else:
        assert float(result.claimed_pct) == pytest.approx(claimed, abs=.0001)
    assert required <= set(result.flags)
    assert ("short_history" in result.flags) == (len(points) < 14)
    if len(points) < 14:
        assert not {"inflated_old_price", "overstated_discount"} & set(result.flags)
        assert "мало історії" in " ".join(result.reasons)
    assert float(result.score) == pytest.approx(score, abs=.000001)


@pytest.mark.parametrize(("price", "verdict"), [(80, "great"), (95, "fake")])
def test_promo_until_is_explained_without_changing_the_evaluation(price, verdict):
    public = replace(OFFER, price=Decimal(price), old_price=Decimal(150))
    with_end = replace(public, promo_until=date(2025, 7, 23))
    points = history((60, 100, None))
    baseline = evaluate(public, points, today=TODAY)
    result = evaluate(with_end, points, today=TODAY)
    assert result.verdict == verdict
    assert replace(result, reasons=baseline.reasons) == baseline
    assert result.reasons == (*baseline.reasons, "акція до 23.07")

    store = Store("metro", "42", "METRO", "Київ", 50.4501, 30.5234)
    text, parts = messages(with_end, result, store, chain_name="METRO", distance_km=1)
    assert text.count("акція до 23.07") == 1
    assert "".join(part["text"] for part in parts).count("акція до 23.07") == 1


def test_personal_card_price_is_shown_without_changing_the_evaluation():
    public = replace(OFFER, price=Decimal("49.90"))
    with_card = replace(public, personal=(PersonalOffer("card", Decimal("45.90"), True, "з карткою"),))
    points = history((60, 60, None))
    baseline = evaluate(public, points, min_real_discount=15, today=TODAY)
    assert evaluate(with_card, points, min_real_discount=15, today=TODAY) == baseline
    store = Store("metro", "42", "METRO", "Київ", 50.4501, 30.5234)
    text, parts = messages(with_card, baseline, store, chain_name="METRO", distance_km=1)
    assert "онлайн-ціна 49.90 ₴\nДля вас: 45.90 ₴ з карткою" in text
    assert any(part["text"] == "\nДля вас: 45.90 ₴ з карткою" for part in parts)


def test_90_day_baseline_excludes_today_and_uses_earlier_promo_windows():
    points = history((1, 1, None), (69, 100, None), (30, 130, None), (60, 80, 130), (1, 2, 130), end=0)
    offer = replace(OFFER, old_price=Decimal(130))
    result = evaluate(offer, points, today=TODAY)
    assert (result.history_days, result.ref_price, result.min_price_90d) == (90, 80, 80)
    assert result.pre_promo_min == 130
    assert result.real_pct == 0
    assert "price_hike_before_promo" in result.flags
    assert result.verdict == "fake"


def test_sparse_window_edges_and_exact_even_median():
    points = (
        history((1, 1, 200), end=0)
        + history((1, 101, 200), end=1)
        + history((1, 101, 200), end=5)
        + history((3, 103, None), (3, 99, None), (1, 100, None), end=6)
        + history((1, "100.01", None), (1, "80.01", None), (1, 120, None), end=34)
        + history((1, 300, None), (1, 90, None), (1, "100.02", None), end=89)
        + history((1, 900, None), (1, 60, None), end=95)
    )
    offer = replace(OFFER, price=Decimal(99), old_price=Decimal(200))
    result = evaluate(offer, points, today=TODAY, show_promotion_evidence=True)
    assert (result.history_days, result.ref_price, result.min_price_90d, result.pre_promo_min) == (
        14, Decimal("100.015"), Decimal("80.01"), Decimal("80.01"),
    )
    assert result.real_pct == Decimal("101.5") / Decimal("100.015")
    assert result.verdict == "fake"
    evidence = result.promotion_evidence
    assert evidence["reference"]["maximum"] == 120
    assert evidence["promotion"]["start"] == "2025-06-26"
    assert (evidence["before"]["observed"], evidence["before"]["maximum"]) == (9, 120)
    assert (evidence["earlier"]["observed"], evidence["earlier"]["median"]) == (5, 100.01)


@pytest.mark.parametrize("days,price,old,past_old,threshold,verdict,flags", [
    pytest.param(14, "85.01", 160, None, 10, "fake", {"inflated_old_price", "overstated_discount"},
                 id="all-conditions"),
    pytest.param(13, "85.01", 160, None, 10, "normal", {"short_history"}, id="short-history"),
    pytest.param(14, "85", 160, None, 30, "normal", {"inflated_old_price", "overstated_discount"},
                 id="exactly-15-percent"),
    pytest.param(14, "85.01", 130, None, 10, "great", {"overstated_discount"}, id="no-manipulation"),
    pytest.param(14, "85.01", 110, 110, 10, "great", {"always_on_sale"}, id="not-overstated"),
])
def test_fake_requires_every_condition(days, price, old, past_old, threshold, verdict, flags):
    points = history((1, 130, None), (days - 1, 100, past_old))
    offer = replace(OFFER, price=Decimal(price), old_price=Decimal(old))
    result = evaluate(offer, points, today=TODAY, min_real_discount=threshold)
    assert (result.history_days, result.real_pct, result.verdict) == (days, 100 - Decimal(price), verdict)
    assert set(result.flags) == flags | {"lowest_90d"}


@pytest.mark.parametrize("override", [False, True], ids=["global", "chain"])
def test_configured_threshold_changes_profitability_but_not_fake(override):
    policy = PolicyRegistry({OFFER.chain}, {})
    key = MIN_REAL_DISCOUNT.key
    initial = {key: 15}
    changed = ({key: 15, MIN_REAL_DISCOUNT.overrides: {OFFER.chain: 30}} if override else {key: 30})
    for price, old, points, verdicts in (
        (80, 160, history((60, 100, None)), ("great", "normal")),
        (109, 199, history((30, 120, None)), ("fake", "fake")),
    ):
        offer = replace(OFFER, price=Decimal(price), old_price=Decimal(old))
        before, after = (
            evaluate(offer, points, today=TODAY,
                     min_real_discount=policy.resolve(key, values, {}, offer.chain)["value"])
            for values in (initial, changed)
        )
        assert (before.verdict, after.verdict) == verdicts
        assert before.flags == after.flags == ("inflated_old_price", "overstated_discount", "lowest_90d")
        assert before.history_days == after.history_days == len(points)
        if verdicts[0] == "great":
            assert "заявлено −50%, реально −20%" in before.reasons


@pytest.mark.parametrize("days,other_price,stock,unit,expected,flag", [
    (14, "75", "in_stock", "kg", "normal", "cheaper_elsewhere"),
    (14, "79.20", "in_stock", "kg", "great", "cheapest_nearby"),
    (14, "70", "out_of_stock", "kg", "great", None),
    (14, "70", "in_stock", "l", "great", None),
    (0, "100", "in_stock", "kg", "good", "cheapest_nearby"),
    (0, "90", "in_stock", "kg", "normal", "cheapest_nearby"),
    (0, "75", "in_stock", "kg", "normal", "cheaper_elsewhere"),
])
def test_evaluate_current_comparable_unit_prices(days, other_price, stock, unit, expected, flag):
    offer = replace(OFFER, unit_price=Decimal(80), unit_price_unit="kg")
    peer = replace(OFFER, chain="novus", store_id="43", unit_price=Decimal(other_price),
                   stock=stock, unit_price_unit=unit)
    result = evaluate(offer, history((days, 100, None)), today=TODAY, peers=[peer])
    assert result.verdict == expected
    assert set(result.flags) & {"cheapest_nearby", "cheaper_elsewhere"} == ({flag} if flag else set())
    if flag == "cheaper_elsewhere":
        assert any("novus" in reason and "₴/кг" in reason for reason in result.reasons)


def test_short_history_compares_to_median_without_discounting_an_available_cheaper_peer():
    offer = replace(OFFER, chain="silpo", unit_price=Decimal(60), unit_price_unit="kg", price=Decimal(60))
    peers = [replace(offer, chain=chain, unit_price=Decimal(price))
             for chain, price in (("novus", 80), ("metro", 82), ("auchan", 85))]
    result = evaluate(offer, history((3, 65, None)), today=TODAY, peers=peers)
    assert result.verdict == "good"
    assert "short_history" in result.flags
    assert any("82.00 ₴/кг" in reason for reason in result.reasons)
    more = replace(peers[0], chain="megamarket", unit_price=Decimal(55))
    assert evaluate(offer, history((3, 65, None)), today=TODAY, peers=[*peers, more]).verdict == "normal"


def test_best_offer_prioritizes_verdict_then_unit_and_pack_price():
    out = replace(OFFER, price=Decimal(50), unit_price=Decimal(50), stock="out_of_stock")
    good = replace(OFFER, price=Decimal(65), unit_price=Decimal(65))
    cheap_pack = replace(OFFER, price=Decimal(60), unit_price=Decimal(120))
    cheap_unit = replace(OFFER, price=Decimal(79), unit_price=Decimal(79))
    winner = replace(OFFER, price=Decimal(78), unit_price=Decimal(79))
    history_100 = history((14, 100, None))
    candidates = [(offer, evaluate(offer, history_100, today=TODAY))
                  for offer in (out, cheap_pack, cheap_unit, winner)]
    candidates.append((good, evaluate(good, history((1, 50, None), (14, 100, None)), today=TODAY)))
    assert best_offer(candidates)[0] == winner


@pytest.mark.parametrize("points,frequency", [
    pytest.param(history((1, 110, None), (6, 99, None), end=15) + history((7, 99, 110)),
                 (7, 7, 14), id="sparse-14-calendar-days"),
    pytest.param(history((1, 110, None), (1, 99, 110), (24, 99, None), (35, 99, 110)),
                 (36, 60, 60), id="day-60-included-day-61-excluded"),
    pytest.param(history((1, 110, None), (25, 99, None), (35, 99, 110)),
                 None, id="below-60-percent"),
    pytest.param(history((1, 110, None), (13, 99, 110), end=15),
                 None, id="no-observations-in-window"),
])
def test_always_on_sale_uses_only_observed_days_in_its_calendar_window(points, frequency):
    offer = replace(OFFER, price=Decimal(99), old_price=Decimal(110))
    result = evaluate(offer, points, today=TODAY, show_promotion_evidence=True)
    assert result.history_days == len(points)
    if frequency is None:
        assert result.verdict == "normal"
        assert set(result.flags) == {"overstated_discount", "lowest_90d"}
    else:
        assert result.verdict == "fake"
        assert set(result.flags) == {"always_on_sale", "overstated_discount", "lowest_90d"}
        evidence = result.promotion_evidence["frequency"]
        assert (evidence["promo_days"], evidence["observed"], evidence["days"]) == frequency


def test_suspicious_promotion_shows_prices_gaps_and_observed_days():
    offer = replace(OFFER, price=Decimal(88), old_price=Decimal(110))
    points = history((60, 80, None), end=34) + history((4, 110, None), end=4) + history((1, 88, 110), end=2)
    plain = evaluate(offer, points, today=TODAY)
    detailed = evaluate(offer, points, today=TODAY, show_promotion_evidence=True)
    assert replace(detailed, promotion_evidence=None) == plain
    assert detailed.verdict == "fake"
    evidence = detailed.promotion_evidence
    assert evidence["earlier"]["median"] == 80
    assert (evidence["before"]["maximum"], evidence["before"]["maximum_days"]) == (110, 4)
    assert (evidence["before"]["observed"], evidence["before"]["days"]) == (4, 30)
    assert evidence["promotion"] == {
        "start": "2025-06-29", "end": "2025-07-01", "observed": 2, "days": 3,
        "gaps": [["2025-06-30", "2025-06-30"]], "price": 88, "old_price": 110,
    }


def test_evidence_does_not_fill_a_sparse_early_window_or_extend_a_maximum():
    offer = replace(OFFER, price=Decimal(109), old_price=Decimal(199))
    points = history((13, 120, None), (1, 129, None))
    result = evaluate(offer, points, today=TODAY, show_promotion_evidence=True)
    evidence = result.promotion_evidence
    assert evidence["earlier"]["median"] is None
    assert (evidence["earlier"]["observed"], evidence["earlier"]["days"]) == (0, 60)
    assert (evidence["before"]["maximum"], evidence["before"]["maximum_days"]) == (129, 1)
    assert (evidence["reference"]["observed"], evidence["reference"]["days"]) == (14, 90)


def test_messages_explain_amounts_and_keep_structured_and_plain_content_equal():
    offer = replace(OFFER, price=Decimal(109), old_price=Decimal(199))
    evaluation = evaluate(offer, history((30, 120, None), (15, 129, None)), today=TODAY)
    store = Store("metro", "42", "METRO Почайна", "просп. Степана Бандери, 26", 50.49, 30.50)
    message, parts = messages(offer, evaluation, store, chain_name="METRO", distance_km=4.25)
    assert message == "".join(part["text"] for part in parts)
    assert "Сир 3*200г — онлайн-ціна 109.00 ₴" in message
    assert "METRO Почайна" in message and store.address in message and "4.25 км" in message
    assert "реально −9.2% від звичної 120.00 ₴" in message
    assert "199.00 ₴ не спостерігали (макс. 129.00 ₴; 45 з 90 днів) за 02.04.2025–30.06.2025" in evaluation.reasons
    assert any(part["style"] == "bold" and "109.00 ₴" in part["text"] for part in parts)
    assert parts[-1] == {"style": "link", "text": offer.url, "href": offer.url}
    assert message.splitlines()[-1] == offer.url


@pytest.mark.parametrize("price,score", [(80, ".48"), (40, "1")])
def test_regular_purchase_raises_score_without_exceeding_one(price, score):
    offer = replace(OFFER, price=Decimal(price))
    purchase = {"count": 2, "average_interval_days": Decimal(14), "days_since_last": 7,
                "average_price": Decimal(100)}
    evaluation = evaluate(offer, history((14, 100, None)), today=TODAY, purchase=purchase)
    assert (evaluation.verdict, evaluation.score) == ("great", Decimal(score))
    message, parts = messages(offer, evaluation, Store("metro", "42", "METRO", "Київ", 50.4501, 30.5234),
                              chain_name="METRO", distance_km=1, purchase=purchase)
    assert "купуєш раз на ~14 днів" in message and "варто взяти про запас" in message
    assert message == "".join(part["text"] for part in parts)


@pytest.mark.parametrize("scope,price,expected", [
    ("store", "79.9", "metro:123@42@79.90"),
    ("store", "74.90", "metro:123@42@74.90"),
    ("chain", "79.90", "metro:123@*@79.90"),
])
def test_deal_identity_depends_on_price_scope_and_price(scope, price, expected):
    offer = replace(OFFER, price_scope=scope, price=Decimal(price))
    assert deal_id(offer) == expected
